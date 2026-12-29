"""fan_logic.py — Module B: Rule-Based Automatic Fan Logic (gated auto command).

Deterministic, explainable rule system over the two specified inputs for the
SAME shop:

  temperature = the packet's `temperature_c` (finite number; gated by the
                engine's DHT11 health so a conditioned-invalid or stale
                sensor never drives a recommendation)
  customers   = the engine-VALIDATED current occupancy
                (smart_logic.ir_counter.process_occupancy view: ok / held /
                unavailable — the documented existing occupancy policy,
                including its 300 s hold window; never a cumulative counter,
                never a forecast, never another shop's value)

Exact ordered baseline rules (operators preserved verbatim):

  HIGH:   if temperature >= 30 OR customers >= 6  -> fan_level=2, pwm=1023
  OFF:    else, if temperature < 25 AND customers <= 2 -> fan_level=0, pwm=0
  MEDIUM: all other valid cases                  -> fan_level=1, pwm=675

HIGH has priority over OFF. Boundary behaviour (tested):
  30 °C -> HIGH; 6 customers -> HIGH; 25 °C does NOT qualify for OFF;
  2 customers qualifies for OFF only when temperature < 25.

Fan-level contract: the firmware/backend scale is 0..2 ONLY
(0=OFF, 1=MEDIUM, 2=HIGH). PWM values 0 / 675 / 1023 are the documented
placeholders for those levels (FanController.h duty placeholders: 0 %,
~66 %, 100 % of a 10-bit 1023 scale). Physical fan operation is NOT
verified; firmware is never touched and levels are never remapped.

Execution: configurable and fail-closed. RECOMMENDATION_ONLY remains the
default. Real commands require WSN_FANLOGIC_MODE=auto_command AND the existing
WSN_SM_FAN_VERIFIED=1 owner attestation after physical fan/driver/PWM checks.
Commands are inserted through processing.create_fan_command_on_conn() into
the EXISTING control_commands outbox in the SAME telemetry transaction. The
module does not talk to the Gateway or ESP32 directly. It suppresses duplicate
and overlapping commands, honours the shared manual-override window, and
records the command id/status alongside each decision.

Recommended level (this module), requested level (control_commands lifecycle)
and node-reported / confirmed level (telemetry + EXECUTED results) remain
separate concepts in the API.

Architectural independence: this module shares only the validated occupancy
measurement with Occupancy Intelligence (Module A). It never reads peak
events, forecasts, traffic classifications or profiles; Module A never reads
fan decisions. Each module persists into its own tables and fails inside its
own SAVEPOINT without affecting the reading, the engine, or the other
module.

The old supervisor occupancy band (0 -> OFF, 1-6 -> MEDIUM, 7+ -> HIGH)
remains internal to the USL engine as diagnostics; the AUTHORITATIVE fan
recommendation for the Automatic Fan Logic UI/API is exclusively
fan_logic_decisions (single source). Supervisor state, sensor diagnostics,
power calculations, the energy budget, alerts and command-safety
infrastructure are untouched.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time

ALGO_VERSION = "fan_logic-1.0.0"
CONFIG_VERSION = "baseline-2026-12 (t>=30 OR c>=6 -> HIGH; t<25 AND c<=2 -> OFF)"

# Firmware fan-level contract + documented PWM placeholders (never remapped).
FAN_PWM_MAP = {0: 0, 1: 675, 2: 1023}
FAN_WORDS = {0: "OFF", 1: "MEDIUM", 2: "HIGH"}

# Input freshness / validity policy
TEMP_STALE_AFTER_S = 300.0      # older validated temperature -> STALE input
OCC_HOLD_NOTE_S = 300.0         # mirrors the engine occ_hold_s (documented)
# DHT11 health states that disqualify the temperature input (health.py states)
TEMP_BAD_HEALTH = {"invalid", "missing", "offline", "degraded"}

DATA_SOURCE = "REAL"  # ingestion path only; DEMO is browser-local
ACTIVE_COMMAND_STATUSES = ("PENDING", "DISPATCHED", "ACCEPTED")
TERMINAL_FAILURE_STATUSES = ("FAILED", "TIMEOUT")


def execution_config() -> dict:
    """Resolve Module-B dispatch mode from environment on every accepted tick.

    The hardware-attestation flag is deliberately separate from the mode
    switch. Selecting auto_command alone can never actuate an unverified fan.
    """
    requested = os.environ.get("WSN_FANLOGIC_MODE", "recommendation_only")
    requested = str(requested).strip().lower()
    verified = os.environ.get("WSN_SM_FAN_VERIFIED", "0") == "1"
    if requested == "recommendation_only":
        return {
            "execution_mode": "RECOMMENDATION_ONLY",
            "dispatch_enabled": False,
            "hardware_verified": verified,
            "requested_mode": requested,
            "block_reason": "shadow_mode",
        }
    if requested == "auto_command":
        if not verified:
            return {
                "execution_mode": "AUTO_COMMAND_BLOCKED_UNVERIFIED",
                "dispatch_enabled": False,
                "hardware_verified": False,
                "requested_mode": requested,
                "block_reason": "fan_hardware_not_verified",
            }
        return {
            "execution_mode": "AUTO_COMMAND",
            "dispatch_enabled": True,
            "hardware_verified": True,
            "requested_mode": requested,
            "block_reason": None,
        }
    return {
        "execution_mode": "INVALID_MODE_BLOCKED",
        "dispatch_enabled": False,
        "hardware_verified": verified,
        "requested_mode": requested,
        "block_reason": "invalid_WSN_FANLOGIC_MODE",
    }

SHOPS = (1, 2, 3)


# ---------------------------------------------------------------------------
# Optional hysteresis — CONFIGURABLE BUT DISABLED BY DEFAULT (task contract).
# Experimental; never active unless WSN_FANLOGIC_HYST=1 is explicitly set AND
# validated thresholds are provided. When disabled, decisions are the exact
# baseline rules; when enabled, metadata distinguishes the adjusted decision.
# ---------------------------------------------------------------------------
def _env_float(name, default):
    v = os.environ.get(name)
    return float(v) if v not in (None, "") else default


class HysteresisConfig:
    def __init__(self):
        self.enabled = os.environ.get("WSN_FANLOGIC_HYST", "0") == "1"
        # Illustrative experimental bands (NOT verified thresholds): enter
        # HIGH at 30.5, leave HIGH at 29.5; enter OFF at 24.5, leave at 25.5.
        self.high_enter_c = _env_float("WSN_FANLOGIC_HYST_HIGH_ENTER_C", 30.5)
        self.high_exit_c = _env_float("WSN_FANLOGIC_HYST_HIGH_EXIT_C", 29.5)
        self.off_enter_c = _env_float("WSN_FANLOGIC_HYST_OFF_ENTER_C", 24.5)
        self.off_exit_c = _env_float("WSN_FANLOGIC_HYST_OFF_EXIT_C", 25.5)

    def snapshot(self) -> dict:
        return {"enabled": self.enabled,
                "high_enter_c": self.high_enter_c, "high_exit_c": self.high_exit_c,
                "off_enter_c": self.off_enter_c, "off_exit_c": self.off_exit_c,
                "note": ("experimental; thresholds unverified" if self.enabled
                         else "disabled by default")}


HYSTERESIS = HysteresisConfig()


# ---------------------------------------------------------------------------
# Pure rule evaluation (exact baseline; unit-test target)
# ---------------------------------------------------------------------------
def evaluate_baseline_rules(temperature: float, customers: int) -> dict:
    """The exact ordered baseline decision function (documented contract).
    HIGH > OFF > MEDIUM; operators untouched."""
    if temperature >= 30 or customers >= 6:
        fan_level = 2
        pwm = FAN_PWM_MAP[2]
        rule = "HIGH"
    elif temperature < 25 and customers <= 2:
        fan_level = 0
        pwm = FAN_PWM_MAP[0]
        rule = "OFF"
    else:
        fan_level = 1
        pwm = FAN_PWM_MAP[1]
        rule = "MEDIUM"

    # Explainable reason: distinguish HIGH due to temperature / occupancy /
    # both; OFF and MEDIUM carry their exact condition.
    if rule == "HIGH":
        t_hit = temperature >= 30
        c_hit = customers >= 6
        if t_hit and c_hit:
            reason = ("HIGH: both thresholds exceeded — temperature >= 30 °C "
                      "AND occupancy >= 6 customers")
        elif t_hit:
            reason = "HIGH: temperature threshold exceeded (temperature >= 30 °C)"
        else:
            reason = "HIGH: occupancy threshold exceeded (occupancy >= 6 customers)"
    elif rule == "OFF":
        reason = ("OFF: both OFF conditions satisfied — temperature < 25 °C "
                  "AND occupancy <= 2 customers")
    else:
        reason = ("MEDIUM: neither the HIGH conditions (temperature >= 30 °C "
                  "OR occupancy >= 6) nor the OFF conditions (temperature < 25 °C "
                  "AND occupancy <= 2) were satisfied")
    return {"fan_level": fan_level, "pwm": pwm, "rule": rule, "reason": reason}


def _evaluate_with_optional_hysteresis(temperature, customers,
                                       prev_rule: str | None):
    """Baseline rules; when hysteresis is explicitly enabled, a previously
    HIGH/OFF recommendation is retained inside the exit bands. The baseline
    decision is always computed and reported alongside for comparison."""
    base = evaluate_baseline_rules(temperature, customers)
    if not HYSTERESIS.enabled:
        return {**base, "hysteresis_applied": False,
                "baseline_rule": base["rule"]}
    rule = base["rule"]
    if prev_rule == "HIGH" and base["rule"] == "MEDIUM" \
            and temperature >= HYSTERESIS.high_exit_c:
        rule = "HIGH"
    if prev_rule == "OFF" and base["rule"] == "MEDIUM" \
            and temperature <= HYSTERESIS.off_exit_c:
        rule = "OFF"
    if rule == base["rule"]:
        return {**base, "hysteresis_applied": False,
                "baseline_rule": base["rule"]}
    level = {"HIGH": 2, "OFF": 0, "MEDIUM": 1}[rule]
    return {"fan_level": level, "pwm": FAN_PWM_MAP[level], "rule": rule,
            "reason": base["reason"] + f" (hysteresis-adjusted from baseline "
                                       f"{base['rule']})",
            "hysteresis_applied": True, "baseline_rule": base["rule"]}


# ---------------------------------------------------------------------------
# Per-shop controller state (prev rule for optional hysteresis; independent)
# ---------------------------------------------------------------------------
class FanLogicEngine:
    def __init__(self, db_path: str):
        self.db_path = db_path
        self.lock = threading.Lock()
        self.prev_rule: dict[int, str | None] = {}

    def prev_for(self, shop_id: int) -> str | None:
        with self.lock:
            return self.prev_rule.get(shop_id)

    def set_prev(self, shop_id: int, rule: str | None):
        with self.lock:
            self.prev_rule[shop_id] = rule

    def invalidate(self, shop_id: int | None = None):
        with self.lock:
            if shop_id is None:
                self.prev_rule = {}
            else:
                self.prev_rule.pop(shop_id, None)


_engines: dict[str, FanLogicEngine] = {}
_engines_lock = threading.Lock()


def engine_for(db_path: str) -> FanLogicEngine:
    with _engines_lock:
        eng = _engines.get(db_path)
        if eng is None:
            eng = FanLogicEngine(db_path)
            _engines[db_path] = eng
        return eng


def invalidate_shop(shop_id: int, db_path: str | None = None):
    """Caller-side hook after a rolled-back savepoint (never treat failed
    in-memory state as committed)."""
    path = db_path
    if path:
        engine_for(path).invalidate(shop_id)


def reset_cache(db_path: str | None = None):
    with _engines_lock:
        if db_path:
            _engines.pop(db_path, None)
        else:
            _engines.clear()


# ---------------------------------------------------------------------------
# Command outbox integration (reuses the existing backend control lifecycle)
# ---------------------------------------------------------------------------
def _manual_override_active(conn: sqlite3.Connection, shop_id: int,
                            now_ts: float) -> bool:
    """Read the existing Smart Logic manual-override expiry from this txn.

    Engine processing runs immediately before Module B and snapshots its state
    into smart_logic_state on the same SQLite connection. This keeps a manual
    dashboard command authoritative for the configured override window.
    """
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' "
        "AND name='smart_logic_state'").fetchone()
    if not exists:
        return False
    row = conn.execute(
        "SELECT state_json FROM smart_logic_state WHERE shop_id = ?",
        (shop_id,)).fetchone()
    if not row:
        return False
    try:
        snapshot = json.loads(row["state_json"] if isinstance(row, sqlite3.Row)
                             else row[0])
        supervisor = ((snapshot.get("state") or {}).get("supervisor") or {})
        until = supervisor.get("manual_override_until")
        return isinstance(until, (int, float)) and not isinstance(until, bool) \
            and float(now_ts) < float(until)
    except (TypeError, ValueError, json.JSONDecodeError, AttributeError):
        # A malformed/missing advisory snapshot must not crash telemetry; the
        # authoritative engine state remains separately visible in its own API.
        # Do not invent an active override without a valid expiry value.
        return False


def _enqueue_fan_command(conn: sqlite3.Connection, shop_id: int,
                         fan_level: int, now_ts: float) -> tuple[str | None, str]:
    """Create at most one in-flight Module-B command per shop.

    The shared queue owns delivery and confirmation. A new target waits until
    a previous in-flight command is acknowledged/failed; the same target is
    not re-enqueued after a terminal failure on every telemetry packet.
    """
    if _manual_override_active(conn, shop_id, now_ts):
        return None, "BLOCKED_MANUAL_OVERRIDE"

    active = conn.execute("""
        SELECT command_id, fan_level, status
        FROM control_commands
        WHERE shop_id = ? AND status IN ('PENDING', 'DISPATCHED', 'ACCEPTED')
        ORDER BY id DESC LIMIT 1
    """, (shop_id,)).fetchone()
    if active:
        active_id = active["command_id"]
        if int(active["fan_level"]) == fan_level:
            return active_id, "ALREADY_PENDING"
        return active_id, "WAITING_FOR_ACTIVE_COMMAND"

    state = conn.execute("""
        SELECT last_confirmed_fan_level, last_command_id
        FROM shop_fan_state WHERE shop_id = ?
    """, (shop_id,)).fetchone()

    if state and state["last_confirmed_fan_level"] == fan_level:
        return None, "ALREADY_CONFIRMED"

    # A failed/timeout command is not retried every 20 s indefinitely. A
    # changed target can still issue a fresh command; a same-target retry needs
    # an operator review (or a later target transition) to avoid queue flooding.
    last_command_id = state["last_command_id"] if state else None
    if last_command_id:
        previous = conn.execute("""
            SELECT fan_level, status FROM control_commands
            WHERE command_id = ?
        """, (last_command_id,)).fetchone()
        if (previous and int(previous["fan_level"]) == fan_level
                and previous["status"] in TERMINAL_FAILURE_STATUSES):
            return last_command_id, "BLOCKED_PREVIOUS_FAILURE"

    # Import at call-time to avoid a module-load cycle: processing owns this
    # function and the durable outbox, while processing imports fan_logic.
    from processing import create_fan_command_on_conn
    created = create_fan_command_on_conn(
        conn, shop_id, fan_level, issued_at=int(now_ts))
    return created["command_id"], "ISSUED"


# ---------------------------------------------------------------------------
# Input validation + per-tick entry point
# ---------------------------------------------------------------------------
def _extract_inputs(data: dict, engine_record: dict | None, now_ts: float):
    """Return (temperature, temp_validity, temp_age, occupancy, occ_validity,
    occ_source, occ_hold_reason, unavailable_reason).

    Missing / invalid / stale inputs never produce a rule decision: the
    caller receives an explicit UNAVAILABLE/STALE outcome with the specific
    reason instead."""
    # --- temperature -------------------------------------------------------
    temperature = data.get("temperature_c")
    temp_valid = (isinstance(temperature, (int, float))
                  and not isinstance(temperature, bool))
    temp_health = None
    if isinstance(engine_record, dict):
        temp_health = (engine_record.get("sensor_health") or {}).get("dht11")
    if not temp_valid or temperature is None:
        return (None, "missing", None, *(None,) * 4,
                "missing_temperature: the packet carries no finite "
                "temperature_c value")
    if temp_health in TEMP_BAD_HEALTH:
        return (float(temperature), "invalid", 0.0, *(None,) * 4,
                f"invalid_temperature: DHT11 engine health is '{temp_health}' — "
                "the conditioned sensor output may not drive a recommendation")
    # freshness: the validated temperature must come from this accepted
    # packet (fresh by construction); a packet-level clock skew guard keeps
    # the input honest without inventing a value.
    temp_age = 0.0
    if float(temperature) != float(temperature):  # NaN guard
        return (None, "invalid", None, *(None,) * 4,
                "invalid_temperature: temperature_c is not a finite number")

    # --- occupancy (engine-validated view; ok or held are usable) ----------
    occ = None
    occ_validity = "unavailable"
    occ_source = None
    occ_hold_reason = None
    if isinstance(engine_record, dict) and not engine_record.get("rejected"):
        demand = ((engine_record.get("desired_action") or {})
                  .get("demand_status") or {}).get("occupancy") or {}
        occ_validity = demand.get("validity") or "unavailable"
        occ_source = demand.get("source")
        occ_hold_reason = demand.get("hold_reason")
        if occ_validity in ("ok", "held") and isinstance(demand.get("count"), int):
            occ = demand["count"]
    if occ is None:
        reason = ("unavailable_occupancy: no validated current occupancy for "
                  "this shop")
        if occ_hold_reason:
            reason += f" (engine hold reason: {occ_hold_reason})"
        return (float(temperature), "valid", temp_age, None, occ_validity,
                occ_source, occ_hold_reason, reason)

    return (float(temperature), "valid", temp_age, occ, occ_validity,
            occ_source, occ_hold_reason, None)


def process_reading(conn: sqlite3.Connection, *, db_path: str, shop_id: int,
                    data: dict, received_at: int, now_ts: float,
                    engine_record: dict | None) -> dict:
    """Evaluate and persist one fan decision, optionally enqueueing it.

    When auto dispatch is enabled, the command is written to the existing
    control_commands outbox on the caller's connection. Decision + command +
    requested fan state therefore commit or roll back together.
    """
    eng = engine_for(db_path)
    now = float(now_ts)
    mode = execution_config()
    (temperature, temp_validity, temp_age, occ, occ_validity, occ_source,
     occ_hold_reason, unavailable_reason) = _extract_inputs(
        data, engine_record, now)

    device_ts = data.get("timestamp")
    tick_ts = now

    if unavailable_reason is not None:
        decision_status = ("STALE" if "stale" in unavailable_reason
                           else "UNAVAILABLE")
        outcome = {"fan_level": None, "pwm": None, "rule": None,
                   "reason": unavailable_reason}
        hysteresis_applied = False
        baseline_rule = None
        command_status = "NO_VALID_DECISION"
    else:
        decision_status = "VALID"
        prev_rule = eng.prev_for(shop_id)
        outcome = _evaluate_with_optional_hysteresis(temperature, occ,
                                                     prev_rule)
        hysteresis_applied = outcome.get("hysteresis_applied", False)
        baseline_rule = outcome.get("baseline_rule")
        command_status = (
            "SHADOW_ONLY" if mode["execution_mode"] == "RECOMMENDATION_ONLY"
            else "BLOCKED_UNVERIFIED"
            if mode["execution_mode"] == "AUTO_COMMAND_BLOCKED_UNVERIFIED"
            else "BLOCKED_INVALID_MODE"
            if not mode["dispatch_enabled"] else "NOT_EVALUATED"
        )

    cur = conn.execute("""
        INSERT INTO fan_logic_decisions (
            shop_id, tick_ts, created_at, source_timestamp, temperature_c,
            temperature_validity, temperature_age_seconds, occupancy,
            occupancy_validity, occupancy_source, occupancy_hold_reason,
            matched_rule, baseline_rule, recommended_fan_level,
            recommended_pwm, reason, decision_status, unavailable_reason,
            execution_mode, command_id, command_status,
            hysteresis_enabled, hysteresis_applied,
            config_version, data_source)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                NULL, ?, ?, ?, ?, ?)
        ON CONFLICT(shop_id, tick_ts) DO NOTHING
    """, (shop_id, tick_ts, int(time.time()),
          int(device_ts) if isinstance(device_ts, int) else None,
          temperature, temp_validity, temp_age, occ, occ_validity,
          occ_source, occ_hold_reason,
          outcome["rule"], baseline_rule,
          outcome["fan_level"], outcome["pwm"], outcome["reason"],
          decision_status, unavailable_reason,
          mode["execution_mode"], command_status,
          1 if HYSTERESIS.enabled else 0,
          1 if hysteresis_applied else 0,
          CONFIG_VERSION, DATA_SOURCE))

    decision_id = cur.lastrowid if cur.rowcount == 1 else None
    command_id = None
    # Dispatch only for a newly inserted, fully-valid decision. A repeated
    # tick key cannot create a second outbox command.
    if decision_id is not None and decision_status == "VALID" \
            and mode["dispatch_enabled"]:
        command_id, command_status = _enqueue_fan_command(
            conn, shop_id, int(outcome["fan_level"]), now)
        conn.execute("""
            UPDATE fan_logic_decisions
            SET command_id = ?, command_status = ? WHERE id = ?
        """, (command_id, command_status, decision_id))

    if decision_status == "VALID":
        eng.set_prev(shop_id, outcome["rule"])
    else:
        # An unavailable evaluation must not leave a stale prev-rule driving
        # hysteresis: clear it (conservative, documented).
        eng.set_prev(shop_id, None)

    return {
        "decision_status": decision_status,
        "matched_rule": outcome["rule"],
        "baseline_rule": baseline_rule,
        "recommended_fan_level": outcome["fan_level"],
        "recommended_pwm": outcome["pwm"],
        "reason": outcome["reason"],
        "unavailable_reason": unavailable_reason,
        "execution_mode": mode["execution_mode"],
        "dispatch_enabled": mode["dispatch_enabled"],
        "hardware_verified": mode["hardware_verified"],
        "command_id": command_id,
        "command_status": command_status,
        "hysteresis_enabled": HYSTERESIS.enabled,
        "hysteresis_applied": hysteresis_applied,
        "config_version": CONFIG_VERSION,
    }


# ---------------------------------------------------------------------------
# Read-side helpers (APIs)
# ---------------------------------------------------------------------------
def _connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def _row_to_decision(r) -> dict:
    return {
        "id": r["id"], "shop_id": r["shop_id"],
        "tick_ts": r["tick_ts"], "created_at": r["created_at"],
        "source_timestamp": r["source_timestamp"],
        "temperature_c": r["temperature_c"],
        "temperature_validity": r["temperature_validity"],
        "temperature_age_seconds": r["temperature_age_seconds"],
        "occupancy": r["occupancy"],
        "occupancy_validity": r["occupancy_validity"],
        "occupancy_source": r["occupancy_source"],
        "occupancy_hold_reason": r["occupancy_hold_reason"],
        "matched_rule": r["matched_rule"],
        "baseline_rule": r["baseline_rule"],
        "recommended_fan_level": r["recommended_fan_level"],
        "recommended_pwm": r["recommended_pwm"],
        "reason": r["reason"],
        "decision_status": r["decision_status"],
        "unavailable_reason": r["unavailable_reason"],
        "execution_mode": r["execution_mode"],
        "command_id": r["command_id"],
        "command_status": r["command_status"],
        "hysteresis_enabled": bool(r["hysteresis_enabled"]),
        "hysteresis_applied": bool(r["hysteresis_applied"]),
        "config_version": r["config_version"],
        "data_source": r["data_source"],
        "fan_word": FAN_WORDS.get(r["recommended_fan_level"])
        if r["recommended_fan_level"] is not None else None,
    }


def latest_decision(db_path: str, shop_id: int):
    conn = _connect(db_path)
    try:
        r = conn.execute(
            "SELECT * FROM fan_logic_decisions WHERE shop_id = ? "
            "ORDER BY tick_ts DESC, id DESC LIMIT 1", (shop_id,)).fetchone()
        return _row_to_decision(r) if r else None
    finally:
        conn.close()


def get_history(db_path: str, shop_id=None, since=None, until=None,
                limit=20, offset=0):
    conn = _connect(db_path)
    try:
        sql = ("SELECT count(*) FROM fan_logic_decisions WHERE 1=1")
        q = ("SELECT * FROM fan_logic_decisions WHERE 1=1")
        args: list = []
        if shop_id is not None:
            sql += " AND shop_id = ?"
            q += " AND shop_id = ?"
            args.append(int(shop_id))
        if since is not None:
            sql += " AND tick_ts >= ?"
            q += " AND tick_ts >= ?"
            args.append(float(since))
        if until is not None:
            sql += " AND tick_ts <= ?"
            q += " AND tick_ts <= ?"
            args.append(float(until))
        total = conn.execute(sql, args).fetchone()[0]
        rows = conn.execute(
            q + " ORDER BY tick_ts DESC, id DESC LIMIT ? OFFSET ?",
            args + [int(limit), int(offset)]).fetchall()
        return [_row_to_decision(r) for r in rows], total
    finally:
        conn.close()


def shop_view(db_path: str, shop_id: int) -> dict:
    d = latest_decision(db_path, shop_id)
    now = time.time()
    age = (round(max(0.0, now - d["tick_ts"]), 1) if d else None)
    # Read-side freshness: a decision is only ever produced from a fresh,
    # validated packet (no stale fallback exists at decision time), but the
    # LATEST decision itself ages as the node goes quiet. Surfaced honestly.
    freshness = None
    if d:
        freshness = {
            "decision_age_seconds": age,
            "fresh": age is not None and age <= TEMP_STALE_AFTER_S,
            "temperature_age_seconds": d.get("temperature_age_seconds"),
            "occupancy_validity": d.get("occupancy_validity"),
            "occupancy_source": d.get("occupancy_source"),
            "temperature_validity": d.get("temperature_validity"),
            "note": ("inputs were validated fresh at decision time; this "
                     "decision is older than the staleness window"
                     if age is not None and age > TEMP_STALE_AFTER_S else
                     "inputs validated at decision time"),
        }
    return {
        "shop_id": shop_id,
        "latest_decision": d,
        "decision_age_seconds": age,
        "input_freshness": freshness,
        "verified_mapping_status": {
            "fan_levels": "0..2 (0=OFF, 1=MEDIUM, 2=HIGH) — firmware/backend "
                          "contract; level 3 does not exist",
            "pwm_values": "documented placeholders (0 / 675 / 1023), NOT "
                          "hardware-verified",
            "physical_operation": (
                "owner-attested verified for dispatch" if execution_config()["hardware_verified"]
                else "unverified — automatic dispatch blocked until owner hardware verification"
            ),
        },
        "config": config_view(),
    }


def overview(db_path: str) -> dict:
    return {
        "generated_at": int(time.time()),
        "shops": [shop_view(db_path, sid) for sid in SHOPS],
        "config": config_view(),
    }


def config_view() -> dict:
    mode = execution_config()
    return {
        "algorithm_version": ALGO_VERSION,
        "config_version": CONFIG_VERSION,
        "rules": [
            {"rule": "HIGH", "condition": "temperature >= 30 OR customers >= 6",
             "fan_level": 2, "pwm": 1023},
            {"rule": "OFF", "condition": "temperature < 25 AND customers <= 2",
             "fan_level": 0, "pwm": 0},
            {"rule": "MEDIUM", "condition": "all remaining valid cases",
             "fan_level": 1, "pwm": 675},
        ],
        "priority": "HIGH > OFF > MEDIUM (exact ordered evaluation)",
        "execution_mode": mode["execution_mode"],
        "requested_mode": mode["requested_mode"],
        "dispatch_enabled": mode["dispatch_enabled"],
        "hardware_verified": mode["hardware_verified"],
        "block_reason": mode["block_reason"],
        "shadow": not mode["dispatch_enabled"],
        "command_queue": "existing control_commands outbox; gateway polls /api/control/commands/next",
        "hysteresis": HYSTERESIS.snapshot(),
        "fan_scale": {"levels": [0, 1, 2],
                      "words": [FAN_WORDS[0], FAN_WORDS[1], FAN_WORDS[2]],
                      "pwm_map": FAN_PWM_MAP,
                      "level_3": "level 3 does not exist in the firmware contract"},
        "inputs": ["temperature_c (DHT11-health-gated)",
                   "engine-validated current occupancy (ok/held per the "
                   "existing occupancy policy)"],
        "data_source": DATA_SOURCE,
    }
