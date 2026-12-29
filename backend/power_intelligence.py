"""power_intelligence.py — Module 3 persistence + read-side APIs
(Hardware-Aware Power & Energy Intelligence, no AI; 2026-12-04).

The ELECTRICAL COMPUTATION lives in the engine (smart_logic/hw_power.py,
integrated into the decision tick). This backend module is the persistence
and read-model half: it consumes the committed record's `hw_power` section
inside its own SAVEPOINT during ingestion and maintains four additive
tables:

  power_calibration       per-shop per-level Median/MAD/n/status mirror
  power_energy_intervals  per-tick measured-energy audit rows
                          (UNIQUE(shop_id, tick_ts) -> idempotent)
  shop_energy_daily       idempotent per-day read model (absolute Wh from
                          the engine cumulative minus the day-start marker;
                          self-healing after restarts, no additive drift)
  hw_electrical_events    anomaly event lifecycle (ACTIVE -> RECOVERED,
                          deduped per shop+kind)

Idempotency / no-double-counting guarantees:
  * every row write is keyed by (shop_id, tick_ts) or (shop_id, day/level)
    with ON CONFLICT upserts that RECOMPUTE absolute values instead of
    blindly adding — a recovered/replayed ingestion transaction produces
    the same rows again, not twice the energy;
  * the engine's energy accumulator itself is transactional engine state
    (rolled back with the ingestion transaction on failure and rebuilt from
    the committed snapshot) — the same discipline as budget.py.

This module NEVER issues commands and NEVER changes any fan recommendation.
Missing engine sections (older records) degrade to explicit NO_DATA rows —
nothing is fabricated.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time

ALGO_VERSION = "power_intelligence-1.0.0"
DAY_S = 86400
SHOPS = (1, 2, 3)

ANOMALY_KINDS = (
    "HIGH_CURRENT_ANOMALY",
    "LOW_CURRENT_ANOMALY",
    "UNEXPECTED_CURRENT_WHILE_OFF",
    "POSSIBLE_FAN_EXECUTION_MISMATCH",
)


# ---------------------------------------------------------------------------
# Per-tick persistence (savepoint-isolated; same contract as fan_logic)
# ---------------------------------------------------------------------------
def process_reading(conn: sqlite3.Connection, *, db_path: str, shop_id: int,
                    data: dict, received_at: int, now_ts: float,
                    engine_record: dict | None) -> dict:
    """Persist Module 3 read-models for ONE accepted reading.

    Runs inside the caller's SAVEPOINT; raises on infrastructure failure so
    the rollback removes partial writes. Never raises for MISSING data —
    missing sections are persisted as honest NO_DATA rows.
    """
    now = float(now_ts)
    rec = engine_record if isinstance(engine_record, dict) else None
    hw = rec.get("hw_power") if rec else None
    if rec is not None and rec.get("rejected"):
        hw = None                       # rejected packet: no valid tick

    tick_ts = now
    created_at = int(time.time())

    if not isinstance(hw, dict) or not hw:
        result = {"persisted": False,
                  "reason": "no hw_power section in this engine record "
                            "(rejected packet or pre-Module-3 record)"}
        _touch_no_data(conn, shop_id, tick_ts, created_at, result)
        return result

    # ---- 1. calibration mirror --------------------------------------------
    calib = hw.get("calibration") or {}
    levels = calib.get("levels") or {}
    fan_type = ((hw.get("shop_hardware") or {}).get("fan_type")) or "unknown"
    scope = ((hw.get("measurement_scope") or {}).get("value")) or "total_shop"
    word_to_level = {"OFF": 0, "MEDIUM": 1, "HIGH": 2}
    for word, st in levels.items():
        level = word_to_level.get(word)
        if level is None:
            continue
        st = st or {}
        conn.execute("""
            INSERT INTO power_calibration (
                shop_id, fan_type, level, median_a, mad_a, n_samples,
                status, scope, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(shop_id, level) DO UPDATE SET
                fan_type = excluded.fan_type,
                median_a = excluded.median_a,
                mad_a = excluded.mad_a,
                n_samples = excluded.n_samples,
                status = excluded.status,
                scope = excluded.scope,
                updated_at = excluded.updated_at
        """, (shop_id, fan_type, level, st.get("median_a"),
              st.get("mad_a"), int(st.get("n") or 0),
              st.get("status") or "NOT_CALIBRATED", scope, created_at))

    # ---- 2. per-tick energy interval (idempotent audit row) ----------------
    energy = hw.get("energy") or {}
    integrated_wh = float(energy.get("integrated_this_tick_wh") or 0.0)
    gap_skipped = 1 if energy.get("gap_skipped_this_tick") else 0
    power_w = (hw.get("power") or {}).get("instantaneous_w")
    conn.execute("""
        INSERT INTO power_energy_intervals (
            shop_id, tick_ts, integrated_wh, gap_skipped, power_w, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(shop_id, tick_ts) DO NOTHING
    """, (shop_id, tick_ts, integrated_wh, gap_skipped, power_w, created_at))

    # ---- 3. per-day read model (absolute, self-healing) --------------------
    day_bucket = int(tick_ts // DAY_S) * DAY_S
    wh_latest = energy.get("measured_wh")
    if wh_latest is not None:
        wh_latest = float(wh_latest)
        row = conn.execute(
            "SELECT engine_wh_day_start FROM shop_energy_daily "
            "WHERE shop_id = ? AND day_bucket = ?",
            (shop_id, day_bucket)).fetchone()
        reset = 0
        day_start_prev = (row[0] if row is not None else None)
        if day_start_prev is None:
            # first tick of a day (or of the system): the day starts at the
            # cumulative value BEFORE this tick's integration
            day_start = wh_latest - integrated_wh
        else:
            day_start = float(day_start_prev)
            if wh_latest + 1e-9 < day_start:
                # engine state reset (corrupt snapshot -> declared reinit):
                # clamp honestly at zero and flag the reset
                reset = 1
                day_start = wh_latest
        wh_total = max(0.0, wh_latest - day_start)
        conn.execute("""
            INSERT INTO shop_energy_daily (
                shop_id, day_bucket, wh_total, engine_wh_latest,
                engine_wh_day_start, engine_state_reset, last_tick_ts,
                updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(shop_id, day_bucket) DO UPDATE SET
                wh_total = excluded.wh_total,
                engine_wh_latest = excluded.engine_wh_latest,
                engine_state_reset = excluded.engine_state_reset,
                last_tick_ts = excluded.last_tick_ts,
                updated_at = excluded.updated_at
        """, (shop_id, day_bucket, round(wh_total, 5), round(wh_latest, 5),
              round(day_start, 5), reset, tick_ts, created_at))

    # ---- 4. electrical anomaly event lifecycle ------------------------------
    verdict = hw.get("verdict") or {}
    active_kinds = set(verdict.get("active_kinds") or [])
    now_f = tick_ts
    for kind in ANOMALY_KINDS:
        existing = conn.execute(
            "SELECT status, first_seen_ts FROM hw_electrical_events "
            "WHERE shop_id = ? AND kind = ? AND status = 'ACTIVE'",
            (shop_id, kind)).fetchone()
        if kind in active_kinds:
            if existing is None:
                conn.execute("""
                    INSERT INTO hw_electrical_events (
                        shop_id, kind, status, first_seen_ts, last_seen_ts,
                        evidence_json)
                    VALUES (?, ?, 'ACTIVE', ?, ?, ?)
                    ON CONFLICT(shop_id, kind, status) DO NOTHING
                """, (shop_id, kind, now_f, now_f,
                      json.dumps({"reasons": verdict.get("reasons") or [],
                                  "tick_ts": tick_ts},
                                 separators=(",", ":"))))
            else:
                conn.execute("""
                    UPDATE hw_electrical_events SET last_seen_ts = ?,
                        evidence_json = ?
                    WHERE shop_id = ? AND kind = ? AND status = 'ACTIVE'
                """, (now_f,
                      json.dumps({"reasons": verdict.get("reasons") or [],
                                  "tick_ts": tick_ts},
                                 separators=(",", ":")),
                      shop_id, kind))
        elif existing is not None:
            conn.execute("""
                UPDATE hw_electrical_events SET status = 'RECOVERED',
                    recovered_at = ?
                WHERE shop_id = ? AND kind = ? AND status = 'ACTIVE'
            """, (now_f, shop_id, kind))

    return {"persisted": True,
            "verdict": verdict.get("kind"),
            "calibration_status": {
                word: (st or {}).get("status") for word, st in levels.items()},
            "integrated_wh_this_tick": integrated_wh,
            "measured_wh_total": energy.get("measured_wh"),
            "active_anomalies": sorted(active_kinds)}


def _touch_no_data(conn, shop_id, tick_ts, created_at, result):
    """No fabricated rows for missing sections — but the tick itself is
    recorded so energy-interval coverage is explicit (0 Wh, no power)."""
    conn.execute("""
        INSERT INTO power_energy_intervals (
            shop_id, tick_ts, integrated_wh, gap_skipped, power_w, created_at)
        VALUES (?, ?, 0, 0, NULL, ?)
        ON CONFLICT(shop_id, tick_ts) DO NOTHING
    """, (shop_id, tick_ts, created_at))


def invalidate_shop(shop_id: int, db_path: str | None = None):
    """Interface parity with the other intelligence modules: this module is
    stateless between ticks (all state is in the tables), so a rolled-back
    savepoint needs no in-memory cleanup."""
    return None


def reset_cache(db_path: str | None = None):
    return None


# ---------------------------------------------------------------------------
# Read-side helpers (APIs)
# ---------------------------------------------------------------------------
def _connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def shop_view(db_path: str, shop_id: int) -> dict:
    conn = _connect(db_path)
    try:
        calib = [dict(r) for r in conn.execute(
            "SELECT * FROM power_calibration WHERE shop_id = ? "
            "ORDER BY level", (shop_id,)).fetchall()]
        latest = conn.execute(
            "SELECT power_w, tick_ts FROM power_energy_intervals "
            "WHERE shop_id = ? AND power_w IS NOT NULL "
            "ORDER BY tick_ts DESC LIMIT 1", (shop_id,)).fetchone()
        today = int(time.time() // DAY_S) * DAY_S
        daily = conn.execute(
            "SELECT * FROM shop_energy_daily WHERE shop_id = ? "
            "AND day_bucket = ?", (shop_id, today)).fetchone()
        events = [dict(r) for r in conn.execute(
            "SELECT * FROM hw_electrical_events WHERE shop_id = ? "
            "ORDER BY last_seen_ts DESC LIMIT 10", (shop_id,)).fetchall()]
        interval_count = conn.execute(
            "SELECT count(*) FROM power_energy_intervals "
            "WHERE shop_id = ?", (shop_id,)).fetchone()[0]
    finally:
        conn.close()
    from smart_logic.hw_power import shop_hardware, measurement_scope
    return {
        "shop_id": shop_id,
        "hardware": shop_hardware(shop_id),
        "measurement_scope": measurement_scope(),
        "calibration": calib,
        "latest_measurement": ({"power_w": latest["power_w"],
                                "tick_ts": latest["tick_ts"]}
                               if latest else None),
        "energy_today": (dict(daily) if daily else
                         {"shop_id": shop_id, "day_bucket": today,
                          "wh_total": None,
                          "note": "no integrated samples today yet"}),
        "electrical_events": events,
        "interval_rows": interval_count,
    }


def overview(db_path: str) -> dict:
    shops = [shop_view(db_path, sid) for sid in SHOPS]
    return {
        "generated_at": int(time.time()),
        "algorithm_version": ALGO_VERSION,
        "shops": shops,
        "shop_comparison_today": shop_comparison(db_path),
        "provenance_legend": {
            "measured": "current sampled by the ACS712 (validated path)",
            "calculated": "P = V_BUS x I (measured I, assumed 5 V node bus)",
            "estimated": "calibrated-profile expected current/power "
                         "(Median/MAD statistics)",
            "specification": "hardware rating bounds (0.15 A / 0.23 A) — "
                             "approximate limits, never operating currents",
            "gateway": "state-model estimate (existing budget.py, unchanged)",
        },
        "no_ai": True,
        "never_issues_commands": True,
    }


def shop_comparison(db_path: str) -> list:
    conn = _connect(db_path)
    try:
        today = int(time.time() // DAY_S) * DAY_S
        rows = conn.execute(
            "SELECT shop_id, wh_total, engine_state_reset FROM "
            "shop_energy_daily WHERE day_bucket = ? ORDER BY shop_id",
            (today,)).fetchall()
        return [{"shop_id": r["shop_id"], "wh_today": r["wh_total"],
                 "engine_state_reset": bool(r["engine_state_reset"])}
                for r in rows]
    finally:
        conn.close()


def daily_energy(db_path: str, shop_id=None, since=None, until=None,
                 limit=30) -> list:
    conn = _connect(db_path)
    try:
        where, args = " WHERE 1=1", []
        if shop_id is not None:
            where += " AND shop_id = ?"
            args.append(int(shop_id))
        if since is not None:
            where += " AND day_bucket >= ?"
            args.append(int(since))
        if until is not None:
            where += " AND day_bucket <= ?"
            args.append(int(until))
        rows = conn.execute(
            "SELECT * FROM shop_energy_daily" + where +
            " ORDER BY day_bucket DESC, shop_id LIMIT ?",
            args + [int(limit)]).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def get_events(db_path: str, shop_id=None, status=None, limit=50,
               offset=0):
    conn = _connect(db_path)
    try:
        where, args = " WHERE 1=1", []
        if shop_id is not None:
            where += " AND shop_id = ?"
            args.append(int(shop_id))
        if status is not None:
            where += " AND status = ?"
            args.append(str(status))
        total = conn.execute(
            "SELECT count(*) FROM hw_electrical_events" + where,
            args).fetchone()[0]
        rows = conn.execute(
            "SELECT * FROM hw_electrical_events" + where +
            " ORDER BY last_seen_ts DESC, id DESC LIMIT ? OFFSET ?",
            args + [int(limit), int(offset)]).fetchall()
        out = []
        for r in rows:
            item = dict(r)
            try:
                item["evidence"] = json.loads(item.pop("evidence_json")
                                              or "{}")
            except (json.JSONDecodeError, TypeError):
                item["evidence"] = {}
            out.append(item)
        return out, total
    finally:
        conn.close()
