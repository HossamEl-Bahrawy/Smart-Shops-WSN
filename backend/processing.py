"""processing.py — durable, idempotent Smart Logic ingestion (2026-10-22).

Replaces the old "commit reading first, run Smart Logic after, swallow errors"
path that could silently lose processing (MASTER prompt §5):

  OLD: INSERT reading -> COMMIT -> adapter.notify_reading() (engine + decision
       + alerts in SEPARATE auto-commit connections, all exceptions swallowed)
       -> any failure = reading stored, engine never ran, retry rejected as a
       duplicate forever.

  NEW: ONE coordinated SQLite transaction per accepted message:

       BEGIN IMMEDIATE
         1. INSERT OR IGNORE the reading row (durable dedup key
            (shop_id, sequence_number, timestamp))
         2. INSERT OR IGNORE the processing_ledger row (msg_key mirrors the
            reading identity; PENDING)
         3. Smart Logic compute (engine state writes go to the SAME connection
            via TransactionalStore — never a separate auto-commit connection)
         4. decision record INSERT (ON CONFLICT DO NOTHING)
         5. alert lifecycle: upsert new/continuing/reopened incidents + apply
            the recovery policy to conditions that disappeared with valid
            evidence
         6. command outbox: engine-issued fan commands are INSERTed into the
            existing control_commands table in this same transaction; the
            gateway polls them out later (delivery decoupled — the command
            table IS the durable outbox with PENDING -> DISPATCHED -> ... ack
            states; device-level guarantees end at the gateway HTTP boundary)
         7. ledger row -> PROCESSED
       COMMIT

       Every durable effect of a message therefore commits atomically or not
       at all. Transient failures (SQLite busy, injected transient fault)
       roll the whole transaction back and surface a 500 — the caller's retry
       replays from scratch. Permanent processing failures roll back, then
       commit the reading plus a FAILED ledger row in a dedicated failure
       transaction so the telemetry is never lost and the unfinished work is
       durably visible and recoverable (bounded retries; DEAD at the limit).

  States: PENDING -> PROCESSING -> PROCESSED
                       |----> FAILED -> (bounded retry) -> PROCESSED
                       |                    -> DEAD (terminal, surfaced)
  Stale PROCESSING rows (process crash defence-in-depth) are requeued by
  recover_stale_processing(); startup calls it after create_database().

  Response vocabulary (documented contract, MASTER §6):
    "accepted"            201 reading stored + Smart Logic processed
    "reading stored"      201 reading stored; Smart Logic FAILED (explicit
                          smart_logic="failed" field — never a false success)
    "duplicate"           200 identical message already PROCESSED (or terminal)
    "Database error"      500 nothing committed; caller may retry safely
"""

from __future__ import annotations

import json
import os
import sqlite3
import time

import database
import events  # Phase 2 final integration: SSE push after commit (MASTER §13)
import occupancy_intelligence   # Module A (additive analytics engine, 2026-12-04)
import fan_logic                # Module B (additive rule controller, 2026-12-04)
import ormax_engine             # OrMax Shadow Engine (staged adoption, 2026-12-04)
import power_intelligence       # Module 3 persistence/read-model (no AI, 2026-12-04)
from faults import FaultInjected, check as fault_check

# ---------------------------------------------------------------------------
# Tunables (env-overridable, documented defaults)
# ---------------------------------------------------------------------------
# Resolution hysteresis: a condition that disappeared is resolved only after
# this many CONSECUTIVE fully-valid ticks without it (never on one arbitrary
# message; ~2 x 20 s cadence = 40 s of clean evidence).
RECOVERY_TICKS = int(os.environ.get("WSN_SM_ALERT_RECOVERY_TICKS", "2"))
# Bounded retry budget per message; the 3rd failed attempt marks the row DEAD.
MAX_ATTEMPTS = int(os.environ.get("WSN_MAX_PROCESS_ATTEMPTS", "3"))
# PROCESSING rows older than this are considered abandoned (crash recovery).
STALE_PROCESSING_S = int(os.environ.get("WSN_STALE_PROCESSING_S", "120"))
# Exponential backoff base for FAILED rows (next_retry_at), capped at 10 min.
RETRY_BACKOFF_S = float(os.environ.get("WSN_RETRY_BACKOFF_S", "30"))
RETRY_BACKOFF_CAP_S = 600.0

# ACS712-20A plausibility gate (2026-10-22 hardware correction): the installed
# sensor is the 20 A variant (100 mV/A). A reading beyond nominal range + 5 %
# tolerance cannot originate from this measurement path (misconfiguration or
# saturation) and is rejected as invalid input, never clamped.
ACS712_20A_NOMINAL_RANGE_A = 20.0
ACS712_20A_PLAUSIBLE_MAX_A = ACS712_20A_NOMINAL_RANGE_A * 1.05  # 21.0 A

# Severity ordering must match fusion.top_alert(): CRITICAL > DATA_QUALITY >
# WARN > INFO > none.
SEVERITY_RANK = {"none": 0, "INFO": 1, "WARN": 2, "DATA_QUALITY": 3,
                 "CRITICAL": 4}

# Recovery-evidence domains (USL rule families -> governing sensors). A
# disappeared condition may only count recovery evidence from a tick in which
# every governing sensor reports health "ok" — insufficient evidence keeps the
# incident open (MASTER §3-D).
_RULE_DOMAIN_SENSORS = {
    "D2": ("mq135",), "D3": ("mq135",),
    "D4": ("dht11",), "D5": ("dht11",), "D6": ("dht11",), "D7": ("dht11",),
    "D11": ("acs712",), "D12": ("acs712",), "D13": ("acs712",),
    "D14": ("acs712",), "D17": ("acs712",), "D18": ("acs712",),
    "D19": ("acs712",),
    "D15": ("mq135", "dht11", "acs712"),
    "D16": ("ir_pair",),
}


class ProcessingFailure(Exception):
    """A permanent (non-infrastructure) processing error. The message payload
    is preserved and the failure is recorded durably (ledger FAILED/DEAD)."""


# ---------------------------------------------------------------------------
# Transaction-borrowing engine store
# ---------------------------------------------------------------------------
class TransactionalStore:
    """Duck-typed drop-in for SQLiteStore that borrows the CALLER's open
    connection so engine-state writes join the ingestion transaction.

    Deliberately does NOT use `with conn:` (which would COMMIT the outer
    transaction) and never commits/rolls back itself.
    """

    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn

    def load_state(self, shop_id: int):
        from smart_logic.store import SQLiteStore
        row = self._conn.execute(
            "SELECT state_json, algorithm_version FROM smart_logic_state "
            "WHERE shop_id = ?", (shop_id,)).fetchone()
        if row is None:
            return None
        try:
            raw = json.loads(row["state_json"])
        except (json.JSONDecodeError, TypeError, ValueError):
            return None
        return SQLiteStore._validate(raw, row["algorithm_version"])

    def save_state(self, shop_id: int, snapshot: dict):
        payload = json.dumps(snapshot, separators=(",", ":"), default=str)
        self._conn.execute("""
            INSERT INTO smart_logic_state (shop_id, state_json,
                                           algorithm_version, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(shop_id) DO UPDATE SET
                state_json = excluded.state_json,
                algorithm_version = excluded.algorithm_version,
                updated_at = excluded.updated_at
        """, (shop_id, payload,
              snapshot.get("algorithm_version", "unknown"), int(time.time())))

    def close(self):
        pass


def _connect(db_path: str | None) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path or database.DATABASE, timeout=10,
                           isolation_level=None)   # explicit txn control
    conn.row_factory = sqlite3.Row
    return conn


def _safe_rollback(conn: sqlite3.Connection) -> None:
    """ROLLBACK that never masks the original exception."""
    try:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
    except sqlite3.Error:
        pass


# ---------------------------------------------------------------------------
# Alert lifecycle (state machine: active -> acknowledged -> resolved, with
# documented reopen-on-recurrence policy)
# ---------------------------------------------------------------------------
def alert_upsert(conn, record: dict, decision_id: int | None) -> None:
    """Persist the tick's alerts with dedup + lifecycle semantics.

    Identity: UNIQUE(shop_id, condition_key) where condition_key encodes
    (shop, rule family, condition instance) — e.g. "1:D8:acs712_invalid".
    Unrelated incidents never collide (different rule/condition components);
    repeated evaluations of the SAME continuing condition refresh one row.

    Policies (documented, MASTER §3-B/§3-E):
      * first sight      -> INSERT status='active'
      * continuing sight -> refresh last_seen_ts/severity/message; evidence
                            replaced only by non-empty new evidence (never
                            erased); max_severity keeps the high-water mark;
                            clean_streak resets to 0; ack metadata untouched
      * recurrence after resolved -> REOPEN the same incident row (documented
                            single-incident-per-condition policy consistent
                            with the existing UNIQUE key): status='active',
                            ack metadata cleared, occurrences += 1
    """
    now = float(record.get("tick_ts") or time.time())
    updated_at = time.time()
    shop_id = record["shop_id"]
    for a in record.get("alerts", []):
        severity = a.get("severity")
        if severity in ("none", None):
            continue
        key = a["condition_key"]
        message = a["message"]
        evidence_json = json.dumps(a.get("evidence", {}), default=str)
        new_rank = SEVERITY_RANK.get(severity, 0)
        row = conn.execute(
            "SELECT * FROM smart_logic_alerts "
            "WHERE shop_id = ? AND condition_key = ?",
            (shop_id, key)).fetchone()
        if row is None:
            conn.execute("""
                INSERT INTO smart_logic_alerts (
                    shop_id, node_id, rule_id, severity, message,
                    condition_key, status, first_seen_ts, last_seen_ts,
                    evidence_json, decision_id, max_severity, occurrences,
                    clean_streak, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, ?, 1, 0, ?)
            """, (shop_id, shop_id, a["rule_id"], severity, message, key,
                  now, now, evidence_json, decision_id, severity, updated_at))
            continue

        max_sev = row["max_severity"] or row["severity"]
        max_rank = SEVERITY_RANK.get(max_sev, 0)
        new_max = max_sev if max_rank >= new_rank else severity
        non_empty_evidence = evidence_json not in ("{}", "null", "")
        if row["status"] == "resolved":
            # Recurrence of a resolved condition -> REOPEN (new episode of the
            # same tracked incident; occurrences counts episodes).
            conn.execute("""
                UPDATE smart_logic_alerts SET
                    status = 'active',
                    severity = ?,
                    max_severity = ?,
                    message = ?,
                    evidence_json = CASE WHEN ? THEN ? ELSE evidence_json END,
                    first_seen_ts = ?,
                    last_seen_ts = ?,
                    acknowledged_at = NULL,
                    acknowledged_by = NULL,
                    resolved_at = NULL,
                    resolved_by = NULL,
                    resolved_reason = NULL,
                    occurrences = occurrences + 1,
                    clean_streak = 0,
                    decision_id = ?,
                    updated_at = ?
                WHERE id = ?
            """, (severity, new_max, message, 1 if non_empty_evidence else 0,
                  evidence_json, now, now, decision_id, updated_at, row["id"]))
        else:
            # Continuing condition: refresh observation; never touch status or
            # ack metadata (acknowledgement survives severity updates).
            conn.execute("""
                UPDATE smart_logic_alerts SET
                    last_seen_ts = ?,
                    severity = ?,
                    max_severity = ?,
                    message = ?,
                    evidence_json = CASE WHEN ? THEN ? ELSE evidence_json END,
                    clean_streak = 0,
                    decision_id = ?,
                    updated_at = ?
                WHERE id = ?
            """, (now, severity, new_max, message,
                  1 if non_empty_evidence else 0, evidence_json,
                  decision_id, updated_at, row["id"]))


def _sensors_for_alert(rule_id: str, condition_key: str) -> tuple:
    """Governing sensors whose 'ok' health is required as recovery evidence."""
    if rule_id in ("D8", "D9"):
        # Data-quality rules carry the sensor in the condition instance:
        # e.g. "1:D8:acs712_invalid" -> acs712; "1:D9:dht11_stale" -> dht11.
        cond = condition_key.split(":")[-1]
        sensor = cond.split("_", 1)[0]
        if sensor in ("dht11", "acs712", "mq135", "ir_pair"):
            return (sensor,)
        return ()
    return _RULE_DOMAIN_SENSORS.get(rule_id, ())


def apply_recovery(conn, record: dict) -> None:
    """Resolve conditions that disappeared with VALID recovery evidence.

    Called once per processed READING tick (never for offline decisions — an
    offline notification is never positive recovery evidence). For every still
    open (active/acknowledged) incident of this shop whose condition_key is
    absent from the tick's alert set:

      * D10 (offline): a fresh accepted reading packet is DIRECT evidence that
        the node is reachable again -> resolve immediately.
      * every other rule: the tick qualifies as recovery evidence only when
        every governing sensor reports health 'ok' (rule-domain map above).
        Hysteresis: RECOVERY_TICKS consecutive qualifying ticks are required
        before status -> 'resolved' (never resolves on one arbitrary message).
        A tick with insufficient evidence resets the streak (keeps the
        incident open — honest degraded behaviour per MASTER §3-D).
    """
    if record.get("rejected"):
        return
    now = float(record.get("tick_ts") or time.time())
    updated_at = time.time()
    shop_id = record["shop_id"]
    health = record.get("sensor_health") or {}
    present = {a.get("condition_key")
               for a in record.get("alerts", [])
               if a.get("severity") not in ("none", None)}

    rows = conn.execute(
        "SELECT id, rule_id, condition_key, clean_streak "
        "FROM smart_logic_alerts "
        "WHERE shop_id = ? AND status IN ('active', 'acknowledged')",
        (shop_id,)).fetchall()
    for row in rows:
        if row["condition_key"] in present:
            continue  # still present; alert_upsert already reset its streak
        if row["rule_id"] == "D10":
            conn.execute("""
                UPDATE smart_logic_alerts SET status = 'resolved',
                    resolved_at = ?, resolved_by = 'auto_recovery',
                    resolved_reason = ?,
                    clean_streak = clean_streak + 1, updated_at = ?
                WHERE id = ?
            """, (now, "fresh telemetry received; node reachable again",
                  updated_at, row["id"]))
            continue
        sensors = _sensors_for_alert(row["rule_id"], row["condition_key"])
        if not sensors:
            # Unknown rule mapping: no domain evidence can be established ->
            # keep the incident open (conservative default).
            conn.execute("UPDATE smart_logic_alerts SET clean_streak = 0, "
                         "updated_at = ? WHERE id = ?", (updated_at, row["id"]))
            continue
        evidence_ok = all(health.get(s) == "ok" for s in sensors)
        if not evidence_ok:
            conn.execute("UPDATE smart_logic_alerts SET clean_streak = 0, "
                         "updated_at = ? WHERE id = ?",
                         (updated_at, row["id"]))
            continue
        streak = (row["clean_streak"] or 0) + 1
        if streak >= RECOVERY_TICKS:
            conn.execute("""
                UPDATE smart_logic_alerts SET status = 'resolved',
                    resolved_at = ?, resolved_by = 'auto_recovery',
                    resolved_reason = ?,
                    clean_streak = ?, updated_at = ?
                WHERE id = ?
            """, (now,
                  f"condition absent with valid recovery evidence for "
                  f"{streak} consecutive valid ticks",
                  streak, updated_at, row["id"]))
        else:
            conn.execute(
                "UPDATE smart_logic_alerts SET clean_streak = ?, "
                "updated_at = ? WHERE id = ?",
                (streak, updated_at, row["id"]))


def resolve_offline_alert(conn, shop_id: int, ts: float,
                          resolved_by: str = "node_online",
                          reason: str = "node reported ONLINE") -> int:
    """Resolve the D10 offline incident for a shop (ONLINE transition policy).

    Returns the number of incidents resolved. Only non-resolved incidents are
    touched; the resolution timestamp uses the event time of the transition.
    """
    updated_at = time.time()
    cur = conn.execute("""
        UPDATE smart_logic_alerts SET status = 'resolved',
            resolved_at = ?, resolved_by = ?, resolved_reason = ?,
            clean_streak = clean_streak + 1, updated_at = ?
        WHERE shop_id = ? AND rule_id = 'D10'
          AND status IN ('active', 'acknowledged')
    """, (float(ts), resolved_by, reason, updated_at, shop_id))
    return cur.rowcount


# ---------------------------------------------------------------------------
# Command outbox (engine-issued commands inside the ingestion transaction)
# ---------------------------------------------------------------------------
def create_fan_command_on_conn(conn, shop_id: int, fan_level: int,
                               issued_at: int | None = None) -> dict:
    """Insert a fan command into the EXISTING control_commands queue using the
    caller's transaction connection (durable outbox pattern). Assumes the
    process-wide control_write_lock is already held by the ingestion path and
    that `conn` has an open BEGIN IMMEDIATE transaction.

    Identical schema/lifecycle to control_service.create_fan_command — the
    gateway later polls it via /api/control/commands/next (separate delivery
    + acknowledgement states). Never dispatches anything here.

    Validation mirrors control_service.create_fan_command exactly: fan_level
    must be an int in 0..2 (booleans rejected — True/False are ints in Python
    but are not fan levels), shop_id 1..3. Invalid input raises ValueError so
    the ingestion transaction rolls back — never silently coerced to another fan state.
    """
    if not isinstance(shop_id, int) or isinstance(shop_id, bool) \
            or shop_id not in (1, 2, 3):
        raise ValueError("shop_id must be 1, 2, or 3")
    if not isinstance(fan_level, int) or isinstance(fan_level, bool) \
            or fan_level not in (0, 1, 2):
        raise ValueError("fan_level must be 0, 1, or 2")
    from control_service import _next_command_id
    issued_at = issued_at or int(time.time())
    cursor = conn.cursor()
    command_id = _next_command_id(cursor)
    cursor.execute("""
        INSERT INTO control_commands (
            command_id, shop_id, command_type, fan_level,
            protocol_version, issued_at, status, created_at
        )
        VALUES (?, ?, 'SET_FAN_LEVEL', ?, 1, ?, 'PENDING', ?)
    """, (command_id, shop_id, fan_level, issued_at, issued_at))
    cursor.execute("""
        UPDATE shop_fan_state
        SET last_requested_fan_level = ?, last_requested_at = ?,
            last_command_id = ?
        WHERE shop_id = ?
    """, (fan_level, issued_at, command_id, shop_id))
    return {"command_id": command_id, "shop_id": shop_id,
            "fan_level": fan_level, "status": "PENDING"}


# ---------------------------------------------------------------------------
# Ledger helpers
# ---------------------------------------------------------------------------
def _ledger_get(conn, msg_key: str):
    return conn.execute(
        "SELECT * FROM processing_ledger WHERE msg_key = ?",
        (msg_key,)).fetchone()


def _ledger_insert_pending(conn, msg_key: str, kind: str, shop_id,
                           payload: dict, received_at: int) -> None:
    conn.execute("""
        INSERT INTO processing_ledger (msg_key, kind, shop_id, status,
                                       payload_json, received_at)
        VALUES (?, ?, ?, 'PENDING', ?, ?)
        ON CONFLICT(msg_key) DO NOTHING
    """, (msg_key, kind, shop_id,
          json.dumps(payload, separators=(",", ":"), default=str),
          received_at))


def _backoff(attempts: int) -> float:
    return min(RETRY_BACKOFF_CAP_S,
               RETRY_BACKOFF_S * (2 ** max(0, attempts - 1)))


def _decide_tick_ts(payload: dict, received_at: int) -> float:
    """Central tick stamping (USL P1, preserved from the adapter): prefer the
    node's synchronized epoch so decision spacing follows telemetry spacing."""
    ts = payload.get("timestamp")
    if isinstance(ts, int) and 0 < ts <= received_at + 300:
        return float(ts)
    return float(received_at)


def _engine_compute_reading(adapter, conn, payload: dict,
                            now_ts: float) -> dict:
    """Run the engine with its store bound to the transaction connection.

    If anything goes wrong the caller rolls the transaction back and discards
    the engine: the in-memory state is a cache; the database is authoritative
    (reloaded from the last committed snapshot on the next request).
    """
    fault_check("engine.compute")
    eng = adapter.engine
    previous_store = eng.store
    eng.store = TransactionalStore(conn)
    try:
        with adapter.transactional_command_scope(conn):
            record = eng.process_reading(payload, now=now_ts)
    finally:
        eng.store = previous_store
    return record


def _persist_decision(conn, record: dict, received_at: int) -> int | None:
    fault_check("decision.persist")
    cur = conn.execute("""
        INSERT INTO smart_logic_decisions
            (shop_id, tick_ts, created_at, payload_json)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(shop_id, tick_ts) DO NOTHING
    """, (record["shop_id"], float(record["tick_ts"]), int(received_at),
          json.dumps(record, separators=(",", ":"), default=str)))
    if cur.lastrowid:
        return int(cur.lastrowid)
    row = conn.execute(
        "SELECT id FROM smart_logic_decisions WHERE shop_id = ? "
        "AND tick_ts = ?",
        (record["shop_id"], float(record["tick_ts"]))).fetchone()
    return int(row["id"]) if row else None


def _process_alerts(conn, record: dict, decision_id: int | None) -> None:
    fault_check("alerts.persist")
    alert_upsert(conn, record, decision_id)
    if not record.get("rejected"):
        apply_recovery(conn, record)


# ---------------------------------------------------------------------------
# Intelligence modules (2026-12-04): Occupancy Intelligence (Module A) and
# Rule-Based Fan Logic (Module B) run INSIDE the ingestion transaction, each
# in its OWN SAVEPOINT. A failure in either module rolls back ONLY its own
# savepoint, invalidates that module's in-memory shop state (uncommitted
# state is never treated as committed) and is logged — the reading row, the
# USL engine decision, alerts and the OTHER module are all unaffected. Neither
# module can discard an otherwise valid sensor reading.
# ---------------------------------------------------------------------------
def _run_intelligence_modules(conn, data: dict, record, received_at: int,
                              now_ts: float, db_path, logger) -> dict:
    outcomes = {}
    shop_id = data["shop_id"]
    # Module order is fixed: Module A occupancy -> Module B baseline ->
    # OrMax shadow (consumes the SAME validated inputs; never the baseline's
    # OUTPUT — agreement is computed from the pure rule function) ->
    # Module 3 persistence (consumes the engine record's hw_power section).
    # Each module runs inside its OWN SAVEPOINT: a failure in one rolls back
    # ONLY its own savepoint, invalidates that module's in-memory shop state
    # (uncommitted state is never treated as committed) and is logged — the
    # reading row, the USL engine decision, alerts and the OTHER modules are
    # all unaffected. No module can discard an otherwise valid sensor reading.
    modules = (
        ("occupancy_intelligence", occupancy_intelligence),
        ("fan_logic", fan_logic),
        ("ormax_shadow", ormax_engine),
        ("power_intelligence", power_intelligence),
    )
    for name, mod in modules:
        sp = f"sp_{name}"
        try:
            conn.execute(f"SAVEPOINT {sp}")
            result = mod.process_reading(
                conn, db_path=db_path, shop_id=shop_id, data=data,
                received_at=received_at, now_ts=now_ts, engine_record=record)
            conn.execute(f"RELEASE {sp}")
            outcomes[name] = {"status": "processed", "result": result}
        except FaultInjected as exc:
            _rollback_savepoint(conn, sp)
            mod.invalidate_shop(shop_id, db_path=db_path)
            raise   # fault-injection tests must see the documented behaviour
        except Exception as exc:
            _rollback_savepoint(conn, sp)
            mod.invalidate_shop(shop_id, db_path=db_path)
            outcomes[name] = {"status": "failed",
                              "error": f"{type(exc).__name__}: {exc}"}
            _log(logger, "exception",
                 "%s failed for reading shop=%s seq=%s; its savepoint was "
                 "rolled back and the reading is unaffected",
                 name, shop_id, data.get("sequence_number"))
    return outcomes


def _rollback_savepoint(conn, sp: str) -> None:
    try:
        conn.execute(f"ROLLBACK TO SAVEPOINT {sp}")
        conn.execute(f"RELEASE {sp}")
    except sqlite3.Error:
        pass


def _publish_intel_events(outcomes: dict, shop_id: int) -> None:
    """Advisory post-commit notifications (never announce uncommitted data)."""
    occ = outcomes.get("occupancy_intelligence") or {}
    if occ.get("status") == "processed":
        result = occ.get("result") or {}
        _publish_safe("occupancy.changed", {
            "shop_id": shop_id,
            "traffic_status": result.get("traffic_status"),
            "current_occupancy": result.get("current_occupancy"),
            "peak_transition": result.get("peak_transition"),
        })
    fl = outcomes.get("fan_logic") or {}
    if fl.get("status") == "processed":
        result = fl.get("result") or {}
        _publish_safe("fanlogic.changed", {
            "shop_id": shop_id,
            "decision_status": result.get("decision_status"),
            "matched_rule": result.get("matched_rule"),
            "recommended_fan_level": result.get("recommended_fan_level"),
            "recommended_pwm": result.get("recommended_pwm"),
            "execution_mode": result.get("execution_mode"),
            "command_id": result.get("command_id"),
            "command_status": result.get("command_status"),
        })
    om = outcomes.get("ormax_shadow") or {}
    if om.get("status") == "processed":
        result = om.get("result") or {}
        _publish_safe("ormax.changed", {
            "shop_id": shop_id,
            "prediction_status": result.get("prediction_status"),
            "ormax_fan_level": result.get("ormax_fan_level"),
            "baseline_fan_level": result.get("baseline_fan_level"),
            "agreement": result.get("agreement"),
            "execution_mode": result.get("execution_mode"),
        })
    pi = outcomes.get("power_intelligence") or {}
    if pi.get("status") == "processed":
        result = pi.get("result") or {}
        _publish_safe("power.changed", {
            "shop_id": shop_id,
            "verdict": result.get("verdict"),
            "active_anomalies": result.get("active_anomalies") or [],
            "measured_wh_total": result.get("measured_wh_total"),
        })


def _duplicate_verdict(led):
    """Response for a duplicate message whose ledger says processing is done
    (PROCESSED or DEAD). Returns (body_template, kind) or None when unfinished
    work must be processed."""
    if led is None:
        return None
    if led["status"] == "PROCESSED":
        return ("processed", None)
    if led["status"] == "DEAD":
        return ("failed_terminal", led["last_error"])
    return None


# ---------------------------------------------------------------------------
# Core: coordinated ingestion transaction (readings)
# ---------------------------------------------------------------------------
# Outcome tags returned by the inner transaction runner.
_OK = "ok"                # committed; body/status ready
_TRANSIENT = "transient"  # rolled back; caller gets 500
_PERMANENT = "permanent"  # rolled back; caller records durable failure


def _publish_safe(event_type: str, payload: dict) -> None:
    """Publish an SSE event AFTER the caller's transaction committed.

    Notifications are advisory: a failure here must never turn an already
    committed 201 into a 500, so every error is logged and swallowed. The
    dashboard's periodic poll is the correctness fallback either way.
    """
    try:
        events.publish(event_type, payload)
    except Exception:
        import logging
        logging.getLogger("wsn.events").exception(
            "SSE publish failed (%s) — committed data is unaffected",
            event_type)


def _publish_decision_events(record: dict, decision_id: int | None) -> None:
    """Fan out the committed decision record as SSE events (post-commit)."""
    sid = record.get("shop_id")
    _publish_safe("decision.new", {"shop_id": sid, "decision_id": decision_id,
                                   "tick_ts": record.get("tick_ts")})
    for a in record.get("alerts", []) or []:
        _publish_safe("alert.changed", {
            "shop_id": sid, "rule_id": a.get("rule_id"),
            "severity": a.get("severity"),
            "condition_key": a.get("condition_key"),
            "blocks": a.get("blocks") or [],
        })
    # Engine-issued command (durable outbox committed with this decision):
    # announce it on the same lifecycle channel the control API uses. The
    # event carries the EXECUTABLE PWM level the engine selected
    # (target_state.fan, 0..2) — not the raw desired level.
    fc = record.get("feasible_command") or {}
    if fc.get("action") == "ISSUED" and fc.get("command_id"):
        _publish_safe("command.changed", {
            "shop_id": sid, "command_id": fc.get("command_id"),
            "status": "PENDING",
            "fan_level": (fc.get("target_state") or {}).get("fan"),
            "source": "smart_logic",
        })


def ingest_reading(data: dict, received_at: int, db_path: str | None = None,
                   logger=None) -> tuple[dict, int]:
    """Process one accepted telemetry reading with durable, idempotent
    semantics. Returns (response_body, http_status).

    Behaviour contract (MASTER §6):
      * fresh message  -> 201 {"ok": true, "id": ..., "smart_logic": "processed"}
      * transient failure -> full rollback, 500 {"error": "Database error"};
        the client retry replays the whole transaction from scratch.
      * permanent failure -> rollback, then a dedicated transaction commits the
        reading + FAILED ledger row; 201 {"ok": true, "id": ...,
        "smart_logic": "failed", ...} — never a false success. If even the
        failure record cannot be committed -> 500 (never a false success).
      * duplicate of a PROCESSED message -> 200 {"ok": true, "duplicate": true}
        (no reprocessing; no double counters/energy/decisions/alerts/commands).
      * duplicate of an unfinished message (FAILED/PENDING/RETRY_PENDING and
        attempts remain) -> inline recovery reprocessing; 200 with
        "recovered": true.
      * duplicate of a DEAD message -> 200 with "smart_logic": "failed_terminal".
    """
    msg_key = (f"reading:{data['shop_id']}:"
               f"{data['sequence_number']}:{data['timestamp']}")
    adapter = _adapter(db_path or database.DATABASE)
    reading_id: int | None = None
    inserted = False
    record = None               # bound only when the engine tick completed
    record_decision_id = None   # decision row id for the committed record
    outcome, payload_out = _OK, None

    with database.control_write_lock:
        # Warm up the engine BEFORE opening the write transaction: engine
        # construction (SQLiteStore._ensure_table / _restore_all) opens its
        # own connection and would deadlock against our BEGIN IMMEDIATE.
        _ = adapter.engine
        conn = _connect(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                fault_check("reading.before_insert")
                # 1+2: durable reading row + ledger row (identities mirror).
                cur = conn.execute("""
                    INSERT OR IGNORE INTO readings (
                        shop_id, sequence_number, timestamp, customers,
                        current_a, power_w, temperature_c, humidity_pct,
                        mq135_raw_adc, fan_level, received_at,
                        people_in_total, people_out_total)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (data["shop_id"], data["sequence_number"],
                      data["timestamp"], data["customers"], data["current_a"],
                      data["power_w"], data["temperature_c"],
                      data["humidity_pct"], data["mq135_raw_adc"],
                      data["fan_level"], received_at,
                      data.get("people_in_total"),
                      data.get("people_out_total")))
                inserted = cur.rowcount == 1
                row = conn.execute(
                    "SELECT id FROM readings WHERE shop_id = ? AND "
                    "sequence_number = ? AND timestamp = ?",
                    (data["shop_id"], data["sequence_number"],
                     data["timestamp"])).fetchone()
                reading_id = row["id"] if row else None
                _ledger_insert_pending(conn, msg_key, "reading",
                                       data["shop_id"], data, received_at)
                led = _ledger_get(conn, msg_key)

                fault_check("reading.after_insert")

                if not inserted:
                    verdict = _duplicate_verdict(led)
                    if verdict is not None:
                        kind, last_error = verdict
                        conn.execute("COMMIT")
                        # SSE (post-commit): duplicates confirm liveness without
                        # reprocessing — the UI refresh hint is side-effect free.
                        _publish_safe("telemetry.new", {
                            "shop_id": data["shop_id"], "reading_id": reading_id,
                            "received_at": received_at, "duplicate": True,
                        })
                        if kind == "processed":
                            return ({"ok": True, "duplicate": True,
                                     "id": reading_id,
                                     "smart_logic": "processed"}, 200)
                        return ({"ok": True, "duplicate": True,
                                 "id": reading_id,
                                 "smart_logic": "failed_terminal",
                                 "error": last_error}, 200)
                    # Unfinished work (FAILED/PENDING/RETRY_PENDING): fall
                    # through to inline recovery reprocessing below.

                attempts = (led["attempts"] or 0) if led is not None else 0
                if attempts >= MAX_ATTEMPTS and led is not None \
                        and led["status"] in ("FAILED", "RETRY_PENDING"):
                    # Bounded-retry budget exhausted on a prior attempt.
                    conn.execute(
                        "UPDATE processing_ledger SET status = 'DEAD', "
                        "error_category = "
                        "COALESCE(error_category, 'permanent') "
                        "WHERE msg_key = ?", (msg_key,))
                    conn.execute("COMMIT")
                    return ({"ok": True, "duplicate": True,
                             "id": reading_id,
                             "smart_logic": "failed_terminal",
                             "error": led["last_error"]}, 200)

                # Mark PROCESSING (inside the transaction: a crash rolls the
                # whole thing back to PENDING; nothing is ever half-claimed).
                conn.execute("""
                    UPDATE processing_ledger SET status = 'PROCESSING',
                        attempts = attempts + 1, started_at = ?
                    WHERE msg_key = ?
                """, (time.time(), msg_key))

                now_ts = _decide_tick_ts(data, received_at)
                record = _engine_compute_reading(adapter, conn, data, now_ts)
                decision_id = None
                if record and not record.get("rejected"):
                    decision_id = _persist_decision(conn, record, received_at)
                    _process_alerts(conn, record, decision_id)
                record_decision_id = decision_id

                # Module A + Module B (each savepoint-isolated; a failure in
                # one never affects the reading, the engine, or the other).
                intel_outcomes = _run_intelligence_modules(
                    conn, data, record, received_at, now_ts,
                    db_path or database.DATABASE, logger)

                fault_check("ledger.complete")
                conn.execute("""
                    UPDATE processing_ledger SET status = 'PROCESSED',
                        completed_at = ?, decision_id = ?, last_error = NULL,
                        error_category = NULL, next_retry_at = NULL
                    WHERE msg_key = ?
                """, (time.time(), decision_id, msg_key))
                conn.execute("COMMIT")
            except FaultInjected as exc:
                _safe_rollback(conn)
                # The in-memory engine mutated during the tick that just
                # rolled back: discard it so the next request rebuilds from
                # the last COMMITTED snapshot (no phantom commanded state, no
                # missed re-issuance, no double energy).
                adapter.invalidate_engine()
                if exc.category == "transient":
                    outcome = _TRANSIENT
                    _log(logger, "warning",
                         "Transient fault at %s for %s; transaction rolled "
                         "back (caller may retry)", exc.point, msg_key)
                else:
                    outcome, payload_out = _PERMANENT, str(exc)
            except sqlite3.Error:
                _safe_rollback(conn)
                adapter.invalidate_engine()
                outcome = _TRANSIENT
                _log(logger, "exception",
                     "Database error while processing reading shop=%s seq=%s; "
                     "transaction rolled back",
                     data.get("shop_id"), data.get("sequence_number"))
            except Exception as exc:  # unexpected processing bug
                _safe_rollback(conn)
                adapter.invalidate_engine()
                outcome, payload_out = _PERMANENT, f"{type(exc).__name__}: {exc}"
                _log(logger, "exception",
                     "Smart Logic processing failed for reading shop=%s seq=%s",
                     data.get("shop_id"), data.get("sequence_number"))
        finally:
            conn.close()

    if outcome == _TRANSIENT:
        return {"error": "Database error"}, 500
    if outcome == _PERMANENT:
        return _commit_permanent_failure(
            db_path or database.DATABASE, data, received_at, msg_key,
            payload_out, logger)

    fault_check("reading.after_commit")  # response-lost simulation point
    # SSE push (post-commit only — events never announce uncommitted data).
    # `record` is bound only when the transaction completed the engine tick.
    if record is not None and not record.get("rejected"):
        _publish_safe("telemetry.new", {
            "shop_id": data["shop_id"], "reading_id": reading_id,
            "received_at": received_at, "duplicate": not inserted,
        })
        _publish_decision_events(record, record_decision_id)
        _publish_intel_events(intel_outcomes, data["shop_id"])
    body = {"ok": True, "id": reading_id, "smart_logic": "processed"}
    if not inserted:
        body.update({"duplicate": True, "recovered": True})
    return body, 200 if not inserted else 201


def _commit_permanent_failure(db_path: str, data: dict, received_at: int,
                              msg_key: str, error: str, logger
                              ) -> tuple[dict, int]:
    """Durable failure record after a rolled-back permanent processing error:
    commit the reading row + ledger FAILED/DEAD in a dedicated transaction so
    the telemetry is preserved and the unfinished work is visible/recoverable.
    If even this recording fails (or a fault fires here), report 500 — never a
    false success.
    """
    fault_check("failure.record")
    conn = _connect(db_path)
    try:
        with database.control_write_lock:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute("""
                    INSERT OR IGNORE INTO readings (
                        shop_id, sequence_number, timestamp, customers,
                        current_a, power_w, temperature_c, humidity_pct,
                        mq135_raw_adc, fan_level, received_at,
                        people_in_total, people_out_total)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (data["shop_id"], data["sequence_number"],
                      data["timestamp"], data["customers"], data["current_a"],
                      data["power_w"], data["temperature_c"],
                      data["humidity_pct"], data["mq135_raw_adc"],
                      data["fan_level"], received_at,
                      data.get("people_in_total"),
                      data.get("people_out_total")))
                row = conn.execute(
                    "SELECT id FROM readings WHERE shop_id = ? AND "
                    "sequence_number = ? AND timestamp = ?",
                    (data["shop_id"], data["sequence_number"],
                     data["timestamp"])).fetchone()
                reading_id = row["id"] if row else None
                _ledger_insert_pending(conn, msg_key, "reading",
                                       data["shop_id"], data, received_at)
                attempts = conn.execute(
                    "SELECT attempts FROM processing_ledger WHERE msg_key = ?",
                    (msg_key,)).fetchone()
                n = ((attempts["attempts"] or 0) + 1) if attempts else 1
                status = "DEAD" if n >= MAX_ATTEMPTS else "FAILED"
                conn.execute("""
                    UPDATE processing_ledger SET status = ?, attempts = ?,
                        last_error = ?, error_category = 'permanent',
                        next_retry_at = ?
                    WHERE msg_key = ?
                """, (status, n, error[:2000], time.time() + _backoff(n),
                      msg_key))
                conn.execute("COMMIT")
            except sqlite3.Error:
                _safe_rollback(conn)
                _log(logger, "exception",
                     "Could not durably record the processing failure for %s",
                     msg_key)
                return {"error": "Database error"}, 500
    finally:
        conn.close()
    _log(logger, "error",
         "Reading %s stored with FAILED Smart Logic processing "
         "(attempts=%d, status=%s): %s", msg_key, n, status, error)
    body = {"ok": True, "id": reading_id, "smart_logic": "failed",
            "error_category": "permanent", "error": error[:500],
            "retry": {"attempts": n, "max_attempts": MAX_ATTEMPTS,
                      "ledger_status": status}}
    return body, 201


# ---------------------------------------------------------------------------
# Core: node-status ingestion (OFFLINE decision + D10 alert, ONLINE resolution)
# ---------------------------------------------------------------------------
def ingest_node_status(shop_id: int, status: str, event_at: int,
                       stored_at: int, db_path: str | None = None,
                       logger=None) -> tuple[dict, int]:
    """Process a node ONLINE/OFFLINE transition atomically (MASTER §3-F):

    OFFLINE -> node_status row + engine offline decision + the D10 offline
               alert, all in ONE transaction. Repeated OFFLINE notifications
               refresh the same incident (dedup by alert identity; no
               duplicate active incidents).
    ONLINE  -> node_status row + resolution of the D10 incident (positive
               recovery evidence), in one transaction.
    """
    msg_key = f"node_status:{shop_id}:{status}:{event_at}"
    adapter = _adapter(db_path or database.DATABASE)
    status_id: int | None = None
    inserted = False
    record = None               # bound only for the OFFLINE engine decision
    record_decision_id = None
    outcome, payload_out = _OK, None
    resolved_offline = 0

    with database.control_write_lock:
        # Warm up the engine BEFORE opening the write transaction (see
        # ingest_reading: engine construction self-deadlocks inside a txn).
        _ = adapter.engine
        conn = _connect(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                fault_check("node_status.before_insert")
                cur = conn.execute("""
                    INSERT OR IGNORE INTO node_status
                        (shop_id, status, event_at, stored_at)
                    VALUES (?, ?, ?, ?)
                """, (shop_id, status, event_at, stored_at))
                inserted = cur.rowcount == 1
                row = conn.execute(
                    "SELECT id FROM node_status WHERE shop_id = ? AND "
                    "status = ? AND event_at = ?",
                    (shop_id, status, event_at)).fetchone()
                status_id = row["id"] if row else None
                _ledger_insert_pending(conn, msg_key, "node_status", shop_id,
                                       {"shop_id": shop_id, "status": status,
                                        "event_at": event_at}, stored_at)
                led = _ledger_get(conn, msg_key)

                if not inserted:
                    verdict = _duplicate_verdict(led)
                    if verdict is not None:
                        kind, last_error = verdict
                        conn.execute("COMMIT")
                        if kind == "processed":
                            return ({"ok": True, "duplicate": True,
                                     "id": status_id,
                                     "smart_logic": "processed"}, 200)
                        return ({"ok": True, "duplicate": True,
                                 "id": status_id,
                                 "smart_logic": "failed_terminal",
                                 "error": last_error}, 200)

                attempts = (led["attempts"] or 0) if led is not None else 0
                if attempts >= MAX_ATTEMPTS and led is not None \
                        and led["status"] in ("FAILED", "RETRY_PENDING"):
                    conn.execute(
                        "UPDATE processing_ledger SET status = 'DEAD', "
                        "error_category = "
                        "COALESCE(error_category, 'permanent') "
                        "WHERE msg_key = ?", (msg_key,))
                    conn.execute("COMMIT")
                    return ({"ok": True, "duplicate": True, "id": status_id,
                             "smart_logic": "failed_terminal",
                             "error": led["last_error"]}, 200)

                conn.execute("""
                    UPDATE processing_ledger SET status = 'PROCESSING',
                        attempts = attempts + 1, started_at = ?
                    WHERE msg_key = ?
                """, (time.time(), msg_key))

                if status == "OFFLINE":
                    fault_check("engine.compute")
                    eng = adapter.engine
                    previous_store = eng.store
                    eng.store = TransactionalStore(conn)
                    try:
                        with adapter.transactional_command_scope(conn):
                            record = eng.process_offline(shop_id,
                                                         now=float(event_at))
                    finally:
                        eng.store = previous_store
                    decision_id = _persist_decision(conn, record, stored_at)
                    _process_alerts(conn, record, decision_id)
                    record_decision_id = decision_id
                else:  # ONLINE — positive recovery evidence for the offline
                       # condition; no engine compute required (the engine
                       # marks the node online on its next processed reading).
                    fault_check("alerts.persist")
                    resolved_offline = resolve_offline_alert(conn, shop_id,
                                                             float(event_at))
                    decision_id = None

                fault_check("ledger.complete")
                conn.execute("""
                    UPDATE processing_ledger SET status = 'PROCESSED',
                        completed_at = ?, decision_id = ?, last_error = NULL,
                        error_category = NULL, next_retry_at = NULL
                    WHERE msg_key = ?
                """, (time.time(), decision_id, msg_key))
                conn.execute("COMMIT")
            except FaultInjected as exc:
                _safe_rollback(conn)
                adapter.invalidate_engine()   # no phantom offline state
                if exc.category == "transient":
                    outcome = _TRANSIENT
                    _log(logger, "warning",
                         "Transient fault at %s for %s; rolled back",
                         exc.point, msg_key)
                else:
                    outcome, payload_out = _PERMANENT, str(exc)
            except sqlite3.Error:
                _safe_rollback(conn)
                adapter.invalidate_engine()
                outcome = _TRANSIENT
                _log(logger, "exception",
                     "Database error while processing node status shop=%s %s",
                     shop_id, status)
            except Exception as exc:
                _safe_rollback(conn)
                adapter.invalidate_engine()
                outcome, payload_out = _PERMANENT, f"{type(exc).__name__}: {exc}"
                _log(logger, "exception",
                     "Smart Logic processing failed for node_status shop=%s %s",
                     shop_id, status)
        finally:
            conn.close()

    if outcome == _TRANSIENT:
        return {"error": "Database error"}, 500
    if outcome == _PERMANENT:
        return _commit_node_status_failure(
            db_path or database.DATABASE, shop_id, status, event_at,
            stored_at, msg_key, payload_out, logger)

    fault_check("node_status.after_commit")
    # SSE push (post-commit only).
    if inserted:
        _publish_safe("node.status", {"shop_id": shop_id, "status": status,
                                      "event_at": event_at})
        if status == "OFFLINE" and record is not None:
            _publish_decision_events(record, record_decision_id)
        elif status == "ONLINE" and resolved_offline:
            _publish_safe("alert.changed", {
                "shop_id": shop_id, "rule_id": "D10", "severity": None,
                "condition_key": f"{shop_id}:D10:offline",
                "resolved": True,
            })
    body = {"ok": True, "id": status_id, "smart_logic": "processed"}
    if not inserted:
        body.update({"duplicate": True, "recovered": True})
    if status == "ONLINE" and resolved_offline:
        body["offline_alerts_resolved"] = resolved_offline
    return body, 200 if not inserted else 201


def _commit_node_status_failure(db_path: str, shop_id: int, status: str,
                                event_at: int, stored_at: int, msg_key: str,
                                error: str, logger) -> tuple[dict, int]:
    """Durable FAILED record for a node_status message (mirrors readings)."""
    fault_check("failure.record")
    conn = _connect(db_path)
    try:
        with database.control_write_lock:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute("""
                    INSERT OR IGNORE INTO node_status
                        (shop_id, status, event_at, stored_at)
                    VALUES (?, ?, ?, ?)
                """, (shop_id, status, event_at, stored_at))
                row = conn.execute(
                    "SELECT id FROM node_status WHERE shop_id = ? AND "
                    "status = ? AND event_at = ?",
                    (shop_id, status, event_at)).fetchone()
                status_id = row["id"] if row else None
                _ledger_insert_pending(conn, msg_key, "node_status", shop_id,
                                       {"shop_id": shop_id, "status": status,
                                        "event_at": event_at}, stored_at)
                attempts = conn.execute(
                    "SELECT attempts FROM processing_ledger WHERE msg_key = ?",
                    (msg_key,)).fetchone()
                n = ((attempts["attempts"] or 0) + 1) if attempts else 1
                st = "DEAD" if n >= MAX_ATTEMPTS else "FAILED"
                conn.execute("""
                    UPDATE processing_ledger SET status = ?, attempts = ?,
                        last_error = ?, error_category = 'permanent',
                        next_retry_at = ?
                    WHERE msg_key = ?
                """, (st, n, error[:2000], time.time() + _backoff(n), msg_key))
                conn.execute("COMMIT")
            except sqlite3.Error:
                _safe_rollback(conn)
                _log(logger, "exception",
                     "Could not durably record node_status failure for %s",
                     msg_key)
                return {"error": "Database error"}, 500
    finally:
        conn.close()
    _log(logger, "error",
         "node_status %s stored with FAILED Smart Logic processing: %s",
         msg_key, error)
    return ({"ok": True, "id": status_id, "smart_logic": "failed",
             "error_category": "permanent", "error": error[:500]}, 201)


# ---------------------------------------------------------------------------
# Recovery sweepers + diagnostics (MASTER §6: expose failure diagnostics,
# bounded retry, stale PROCESSING recovery, no tight retry loops)
# ---------------------------------------------------------------------------
def recover_stale_processing(db_path: str | None = None,
                             logger=None) -> int:
    """Requeue PROCESSING rows abandoned by a crashed process (defence in
    depth: the coordinated transaction already makes this unreachable for the
    normal path — a crash rolls the whole transaction back to PENDING).
    Called at startup and available to the status endpoint.
    """
    fault_check("recover.sweep")
    conn = _connect(db_path)
    try:
        cutoff = time.time() - STALE_PROCESSING_S
        cur = conn.execute("""
            UPDATE processing_ledger SET status = 'RETRY_PENDING',
                next_retry_at = ?, last_error =
                COALESCE(last_error, 'recovered: stale PROCESSING row')
            WHERE status = 'PROCESSING'
              AND (started_at IS NULL OR started_at < ?)
        """, (time.time(), cutoff))
        conn.commit()
        moved = cur.rowcount
        if moved:
            _log(logger, "warning",
                 "Recovered %d stale PROCESSING ledger row(s) -> RETRY_PENDING",
                 moved)
        return moved
    finally:
        conn.close()


def retry_failed_messages(limit: int = 50, db_path: str | None = None,
                          logger=None, respect_backoff: bool = False) -> dict:
    """Reprocess FAILED/RETRY_PENDING/PENDING ledger rows (bounded).

    respect_backoff=True (auto sweeps) skips rows whose next_retry_at is in
    the future; manual operator retries (respect_backoff=False) override it.
    Each row is reprocessed through the SAME coordinated transaction as a
    fresh message — recovered work cannot double-count counters, energy,
    decisions, alerts, or commands (the reading UNIQUE key + ledger identity
    make the replay idempotent, and the engine reloads its committed state).
    """
    conn = sqlite3.connect(db_path or database.DATABASE, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        now = time.time()
        if respect_backoff:
            rows = conn.execute("""
                SELECT * FROM processing_ledger
                WHERE status IN ('FAILED', 'RETRY_PENDING', 'PENDING')
                  AND attempts < ?
                  AND (next_retry_at IS NULL OR next_retry_at <= ?)
                ORDER BY id LIMIT ?
            """, (MAX_ATTEMPTS, now, int(limit))).fetchall()
        else:
            rows = conn.execute("""
                SELECT * FROM processing_ledger
                WHERE status IN ('FAILED', 'RETRY_PENDING', 'PENDING')
                  AND attempts < ?
                ORDER BY id LIMIT ?
            """, (MAX_ATTEMPTS, int(limit))).fetchall()
    finally:
        conn.close()

    summary = {"attempted": 0, "processed": 0, "still_failed": 0, "rows": []}
    for row in rows:
        summary["attempted"] += 1
        try:
            payload = json.loads(row["payload_json"])
        except (json.JSONDecodeError, TypeError):
            _mark_dead(row["msg_key"], "corrupt ledger payload", db_path)
            summary["still_failed"] += 1
            summary["rows"].append({"msg_key": row["msg_key"],
                                    "result": "dead_corrupt_payload"})
            continue
        if row["kind"] == "reading":
            body, status = ingest_reading(payload, row["received_at"],
                                          db_path=db_path, logger=logger)
        elif row["kind"] == "node_status":
            body, status = ingest_node_status(
                payload.get("shop_id"), payload.get("status"),
                payload.get("event_at", 0), row["received_at"],
                db_path=db_path, logger=logger)
        else:
            _mark_dead(row["msg_key"], f"unknown ledger kind {row['kind']}",
                       db_path)
            summary["still_failed"] += 1
            summary["rows"].append({"msg_key": row["msg_key"],
                                    "result": "dead_unknown_kind"})
            continue
        processed = (
            (status == 201 and body.get("smart_logic") == "processed")
            or (status == 200 and body.get("duplicate")
                and body.get("smart_logic") == "processed"))
        if processed:
            summary["processed"] += 1
            summary["rows"].append({"msg_key": row["msg_key"],
                                    "result": "processed"})
        else:
            summary["still_failed"] += 1
            summary["rows"].append({"msg_key": row["msg_key"],
                                    "result": "still_failed",
                                    "http_status": status, "body": body})
    if summary["attempted"]:
        _log(logger, "info",
             "Ledger retry sweep: attempted=%d processed=%d still_failed=%d",
             summary["attempted"], summary["processed"],
             summary["still_failed"])
        # The retry path re-enters ingest_reading/ingest_node_status, which
        # publish their own domain events; this only flags the ledger-status
        # change itself so open dashboards re-poll /api/processing/status.
        _publish_safe("processing.changed", {
            "attempted": summary["attempted"],
            "processed": summary["processed"],
            "still_failed": summary["still_failed"],
        })
    return summary


def _mark_dead(msg_key: str, error: str, db_path: str | None) -> None:
    conn = _connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""
            UPDATE processing_ledger SET status = 'DEAD', last_error = ?,
                error_category = 'permanent', completed_at = ?
            WHERE msg_key = ?
        """, (error[:2000], time.time(), msg_key))
        conn.execute("COMMIT")
    finally:
        conn.close()


def processing_status(db_path: str | None = None) -> dict:
    """Aggregate ledger diagnostics (GET /api/processing/status)."""
    conn = sqlite3.connect(db_path or database.DATABASE, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        counts = {r["status"]: r["n"] for r in conn.execute(
            "SELECT status, COUNT(*) AS n FROM processing_ledger "
            "GROUP BY status")}
        alerts = {r["status"]: r["n"] for r in conn.execute(
            "SELECT status, COUNT(*) AS n FROM smart_logic_alerts "
            "GROUP BY status")}
        return {
            "ledger": {"PENDING": counts.get("PENDING", 0),
                       "PROCESSING": counts.get("PROCESSING", 0),
                       "PROCESSED": counts.get("PROCESSED", 0),
                       "FAILED": counts.get("FAILED", 0),
                       "RETRY_PENDING": counts.get("RETRY_PENDING", 0),
                       "DEAD": counts.get("DEAD", 0)},
            "alerts": alerts,
            "max_attempts": MAX_ATTEMPTS,
            "recovery_ticks": RECOVERY_TICKS,
            "stale_processing_s": STALE_PROCESSING_S,
        }
    finally:
        conn.close()


def failed_messages(limit: int = 50, db_path: str | None = None) -> dict:
    """Recent unfinished work (GET /api/processing/failed)."""
    conn = sqlite3.connect(db_path or database.DATABASE, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute("""
            SELECT id, msg_key, kind, shop_id, status, attempts, last_error,
                   error_category, received_at, next_retry_at, started_at,
                   completed_at
            FROM processing_ledger
            WHERE status IN ('FAILED', 'RETRY_PENDING', 'DEAD', 'PROCESSING',
                             'PENDING')
            ORDER BY id DESC LIMIT ?
        """, (int(limit),)).fetchall()
        return {"failed": [dict(r) for r in rows]}
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Manual alert resolution (POST /api/alerts/<id>/resolve)
# ---------------------------------------------------------------------------
def resolve_alert_manual(alert_id: int, shop_id: int, operator: str,
                         note: str, db_path: str | None = None) -> bool:
    conn = _connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute("""
            UPDATE smart_logic_alerts SET status = 'resolved',
                resolved_at = ?, resolved_by = ?, resolved_reason = ?,
                updated_at = ?
            WHERE id = ? AND shop_id = ?
              AND status IN ('active', 'acknowledged')
        """, (time.time(), f"manual:{operator}" if operator else "manual",
              note or "resolved by operator", time.time(), alert_id, shop_id))
        conn.execute("COMMIT")
        if cur.rowcount == 1:
            _publish_safe("alert.changed", {
                "shop_id": shop_id, "alert_id": alert_id,
                "status": "resolved", "resolved_by": "manual",
            })
            return True
        return False
    except sqlite3.Error:
        _safe_rollback(conn)
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------------------
def _adapter(db_path: str):
    from smart_logic_adapter import adapter_for
    return adapter_for(db_path)


def _log(logger, level: str, msg: str, *args) -> None:
    if logger is not None:
        try:
            getattr(logger, level)(msg, *args)
        except (TypeError, ValueError):
            logger.info(msg)
    else:
        import logging
        lvl = {"warning": logging.WARNING, "error": logging.ERROR,
               "exception": logging.ERROR, "info": logging.INFO}.get(
                   level, logging.INFO)
        logging.getLogger("wsn.processing").log(lvl, msg, *args)
