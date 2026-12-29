"""smart_logic_adapter.py — Flask-side wiring for the USL Smart Logic engine
(2026-10-21 integration; USL PDF §16.3 `app_adapter.py` role).

Contract with app.py / processing.py:
  * Accepted telemetry is processed by backend/processing.py in ONE
    coordinated SQLite transaction (reading row + ledger + engine state +
    decision + alerts + command outbox). notify_reading/notify_node_status
    remain as thin compatibility wrappers over that path.
  * Engine state is a CACHE over the committed database: any failure inside a
    transaction invalidates the engine (invalidate_engine()); the next request
    rebuilds it from the last committed snapshot (no phantom state, no double
    energy integration, no double counters).
  * Command issuance: inside an ingestion transaction the callback writes the
    command into the existing control_commands queue on the SAME connection
    (durable outbox); outside a transaction it falls back to the existing
    control service.
  * Decisions + alerts persist durably; alert dedup by (shop, condition_key).
  * Additive query helpers back GET /api/decisions and GET /api/alerts.
  * Persistence errors are LOGGED (never silently swallowed, never hidden from
    the caller where a return path exists).

Default posture: RECOMMENDATION_ONLY (shadow). The legacy Supervisor path
requires WSN_SM_MODE=auto_command AND WSN_SM_FAN_VERIFIED=1. When the newer
Module B path is selected with WSN_FANLOGIC_MODE=auto_command, this legacy
path is forced to shadow to prevent competing policies from issuing commands.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager

import database

from smart_logic import SmartLogicConfig, SmartLogicEngine
from smart_logic.store import SQLiteStore

ALGO_VERSION = "smart_logic-1.0.0"


def _build_config() -> SmartLogicConfig:
    cfg = SmartLogicConfig.integrated_default()
    # engine-side shadow guard: mode comes from env; physical dispatch is
    # additionally gated by the explicit fan-verified flag (owner §6.5).
    # Module B is the selected command authority when its auto mode is active.
    # Keep the older Supervisor dispatch path shadow-only in that case so two
    # independent policies can never enqueue conflicting fan commands.
    fan_logic_mode = os.environ.get(
        "WSN_FANLOGIC_MODE", "recommendation_only").strip().lower()
    if fan_logic_mode == "auto_command":
        cfg.dispatch_mode = "recommendation_only"
    elif os.environ.get("WSN_SM_MODE") == "auto_command":
        cfg.dispatch_mode = "auto_command"
    if os.environ.get("WSN_SM_FAN_VERIFIED", "0") == "1":
        cfg.fan_physically_verified = True
    # documented U_ACS override (PDF-reproduction runs ONLY, e.g. the USL PDF
    # reference default 0.30 W for kappa=185 mV/A; the ACTIVE hardware is the
    # ACS712-20A at 100 mV/A -> formula U_ACS ~ 0.625 W; conflict C-02 was
    # resolved by the 2026-10-22 hardware correction)
    u = os.environ.get("WSN_SM_U_ACS_W")
    if u:
        cfg.u_acs_override_w = float(u)
    cfg.recompute_derived()
    return cfg


class SmartLogicAdapter:
    def __init__(self, db_path: str | None = None):
        self.db_path = db_path or database.DATABASE
        self.lock = threading.Lock()
        self._engine = None
        self._db_path_used = None
        self._tx_scope = threading.local()   # active outbox connection, if any

    # ------------------------------------------------------------------
    @property
    def engine(self) -> SmartLogicEngine:
        with self.lock:
            if self._engine is None or self._db_path_used != self.db_path:
                cfg = _build_config()
                self._engine = SmartLogicEngine(
                    cfg=cfg,
                    store=SQLiteStore(self.db_path),
                    command_callback=self._issue_command,
                )
                self._db_path_used = self.db_path
            return self._engine

    def invalidate_engine(self):
        """Discard the in-memory engine (transaction rolled back or failed).

        The database is authoritative: the next engine access reloads the last
        COMMITTED state, so a failed tick can never leave phantom energy,
        counters, EWMA values, or verification state in memory.
        """
        with self.lock:
            self._engine = None

    @contextmanager
    def transactional_command_scope(self, conn):
        """Expose the caller's transaction connection to the engine command
        callback (durable outbox: commands join the ingestion transaction)."""
        self._tx_scope.conn = conn
        try:
            yield
        finally:
            self._tx_scope.conn = None

    # ------------------------------------------------------------------
    def _issue_command(self, shop_id: int, fan_level: int, reason: str,
                       decision_key: str):
        """Engine callback — creates a command through the EXISTING queue.
        Inside an ingestion transaction: durable outbox insert on the same
        connection (commands commit atomically with their decision). Outside a
        transaction: the existing control service (own transaction). Only
        invoked when cfg.dispatch_mode == 'auto_command' (S4 additionally
        requires fan_physically_verified)."""
        conn = getattr(self._tx_scope, "conn", None)
        if conn is not None:
            from processing import create_fan_command_on_conn
            from faults import FaultInjected, check as fault_check
            fault_check("outbox.command")
            return create_fan_command_on_conn(conn, shop_id, fan_level)["command_id"]
        from control_service import CommandCreationError, create_fan_command
        try:
            cmd = create_fan_command(shop_id, fan_level, source="smart_logic")
        except CommandCreationError:
            return None
        return cmd["command_id"]

    # ------------------------------------------------------------------
    def _repoint(self, db_path: str):
        """Test isolation: re-point the adapter to a fresh database."""
        with self.lock:
            self.db_path = db_path
            self._engine = None

    # ------------------------------------------------------------------
    def notify_reading(self, data: dict, received_at: int) -> dict | None:
        """Compatibility wrapper: full durable/idempotent ingestion path."""
        from processing import ingest_reading
        body, _status = ingest_reading(data, received_at,
                                       db_path=self.db_path)
        return body if body.get("ok") else None

    def notify_node_status(self, shop_id: int, status: str,
                           event_at: int) -> dict | None:
        """Compatibility wrapper: OFFLINE feeds the engine and persists the
        D10 alert; ONLINE resolves it (both atomically with the status row)."""
        from processing import ingest_node_status
        body, _status = ingest_node_status(shop_id, status, event_at,
                                           int(time.time()),
                                           db_path=self.db_path)
        return body if body.get("ok") else None

    def notify_manual_command(self, shop_id: int, fan_level: int):
        try:
            self.engine.notify_manual_command(shop_id, fan_level)
        except Exception:
            # Mirror update failed (advisory state; verification windows bound
            # the impact). Logged — never silent.
            import logging
            logging.getLogger("wsn.smart_logic").exception(
                "notify_manual_command failed (shop=%s fan=%s)",
                shop_id, fan_level)

    def notify_command_result(self, shop_id: int, command_id: str, status: str,
                              applied_level):
        try:
            self.engine.notify_command_result(shop_id, command_id, status,
                                              applied_level)
        except Exception:
            import logging
            logging.getLogger("wsn.smart_logic").exception(
                "notify_command_result failed (shop=%s cmd=%s)",
                shop_id, command_id)

    # ------------------------------------------------------------------
    # Query helpers for the additive APIs (read-only; NEVER mutate state)
    # ------------------------------------------------------------------
    def query_decisions(self, shop_id=None, since=None, until=None,
                        limit=100, offset=0):
        sql = ("SELECT id, shop_id, tick_ts, created_at, payload_json "
               "FROM smart_logic_decisions WHERE 1=1")
        args: list = []
        if shop_id is not None:
            sql += " AND shop_id = ?"
            args.append(shop_id)
        if since is not None:
            sql += " AND tick_ts >= ?"
            args.append(since)
        if until is not None:
            sql += " AND tick_ts <= ?"
            args.append(until)
        sql += " ORDER BY tick_ts DESC, id DESC LIMIT ? OFFSET ?"
        args += [int(limit), int(offset)]
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(sql, args).fetchall()
            out = []
            for r in rows:
                try:
                    payload = json.loads(r["payload_json"])
                except (json.JSONDecodeError, TypeError):
                    payload = {"raw": r["payload_json"]}
                out.append({"id": r["id"], "shop_id": r["shop_id"],
                            "tick_ts": r["tick_ts"],
                            "created_at": r["created_at"],
                            "decision": payload})
            return out
        finally:
            conn.close()

    def query_alerts(self, shop_id=None, severity=None, status=None,
                     since=None, until=None, limit=100, offset=0,
                     with_total=False):
        """Alert query (GET /api/alerts backing store).

        Filters: shop_id, severity, status, since/until on last_seen_ts
        (unix seconds), limit/offset pagination. `since`/`until` semantics are
        unchanged for existing callers (since on last_seen_ts); `until` is
        additive. with_total=True adds a total count for pagination.
        """
        sql = ("SELECT id, shop_id, node_id, rule_id, severity, message, "
               "condition_key, status, first_seen_ts, last_seen_ts, "
               "acknowledged_at, acknowledged_by, resolved_at, resolved_by, "
               "resolved_reason, max_severity, occurrences, clean_streak, "
               "decision_id, updated_at, evidence_json "
               "FROM smart_logic_alerts WHERE 1=1")
        count_sql = ("SELECT COUNT(*) FROM smart_logic_alerts WHERE 1=1")
        args: list = []
        conds = ""
        if shop_id is not None:
            conds += " AND shop_id = ?"
            args.append(shop_id)
        if severity is not None:
            conds += " AND severity = ?"
            args.append(severity)
        if status is not None:
            conds += " AND status = ?"
            args.append(status)
        if since is not None:
            conds += " AND last_seen_ts >= ?"
            args.append(since)
        if until is not None:
            conds += " AND last_seen_ts <= ?"
            args.append(until)
        sql += conds
        count_sql += conds
        sql += " ORDER BY last_seen_ts DESC, id DESC LIMIT ? OFFSET ?"
        args += [int(limit), int(offset)]
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(sql, args).fetchall()
            out = []
            for r in rows:
                item = dict(r)
                try:
                    item["evidence"] = json.loads(item.pop("evidence_json")
                                                  or "{}")
                except (json.JSONDecodeError, TypeError):
                    item["evidence"] = {}
                out.append(item)
            total = None
            if with_total:
                total = conn.execute(count_sql, args[:-2] if args else []).fetchone()[0]
            return (out, total) if with_total else out
        finally:
            conn.close()

    def acknowledge_alert(self, shop_id: int, alert_id: int, operator: str):
        """Persistent acknowledgement (active -> acknowledged).

        Acknowledgement records WHO/WHEN durably; it NEVER means the physical
        condition has recovered — the lifecycle still requires valid recovery
        evidence (or an operator resolve) to reach 'resolved'.
        """
        conn = sqlite3.connect(self.db_path, timeout=10, isolation_level=None)
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute("""
                UPDATE smart_logic_alerts
                SET status = 'acknowledged', acknowledged_at = ?,
                    acknowledged_by = ?, updated_at = ?
                WHERE id = ? AND shop_id = ? AND status = 'active'
            """, (time.time(), operator, time.time(), alert_id, shop_id))
            conn.execute("COMMIT")
            return cur.rowcount == 1
        except sqlite3.Error:
            conn.execute("ROLLBACK")
            return False
        finally:
            conn.close()

    def acknowledge_alarm(self, shop_id: int, operator: str = "operator"):
        return self.engine.acknowledge_alarm(shop_id, operator=operator)

    def state_snapshot(self, shop_id: int):
        return self.engine.state_snapshot(shop_id)


# Module-level singleton (lazy). Tests re-point via adapter_for(path).
_adapter: SmartLogicAdapter | None = None
_adapter_path: str | None = None


def adapter_for(db_path: str) -> SmartLogicAdapter:
    """Return the singleton adapter bound to the given database path.
    Re-binding (tests) resets the engine safely."""
    global _adapter, _adapter_path
    if _adapter is None or _adapter_path != db_path:
        _adapter = SmartLogicAdapter(db_path)
        _adapter_path = db_path
    return _adapter


def get_adapter() -> SmartLogicAdapter:
    return adapter_for(database.DATABASE)
