"""test_fan_logic.py — Module B (Rule-Based Automatic Fan Logic) tests.

Covers the exact task contract:
  * every boundary row of the baseline decision table (30 °C -> HIGH,
    6 customers -> HIGH, 25 °C does NOT qualify for OFF, 2 customers OFF
    only below 25 °C, HIGH priority over OFF);
  * missing / invalid / stale-or-unavailable inputs -> explicit
    UNAVAILABLE/STALE with a specific reason and NO recommendation;
  * exact 0..2 level + PWM mapping (never level 3);
  * per-shop isolation;
  * shadow mode: zero commands enqueued, zero shop_fan_state mutations;
  * gated auto-command: existing outbox integration, no duplicate/overlapping
    commands, no repeated confirmed target, and manual-override respect;
  * decision explanations distinguish HIGH temperature / occupancy / both;
  * hysteresis disabled by default (and functional when explicitly enabled).
"""

import sqlite3
import sys
import os
import time

import pytest

BACKEND_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, BACKEND_DIR)
sys.path.insert(0, os.path.dirname(BACKEND_DIR))

import database  # noqa: E402
import fan_logic  # noqa: E402


@pytest.fixture()
def db(tmp_path):
    path = str(tmp_path / "fanlogic.db")
    database.DATABASE = path
    database.create_database()
    fan_logic.reset_cache()
    yield path
    fan_logic.reset_cache()


def occ_view(count=None, validity="unavailable", source=None, hold_reason=None):
    return {
        "rejected": False,
        "desired_action": {"demand_status": {"occupancy": {
            "count": count, "validity": validity,
            "source": source, "hold_reason": hold_reason,
            "demand_level": None, "active": bool(count),
        }}},
        "sensor_health": {"dht11": "ok", "acs712": "ok", "mq135": "ok",
                          "ir_pair": "ok"},
    }


def tick(db, shop_id=1, temperature=24.0, occ=3, occ_validity="ok",
         counters=(10, 4), health=None):
    conn = sqlite3.connect(db, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        rec = occ_view(occ if occ_validity in ("ok", "held") else None,
                       occ_validity, "reported" if occ_validity == "ok" else "held")
        if health is not None:
            rec["sensor_health"]["dht11"] = health
        data = {
            "shop_id": shop_id, "sequence_number": 1, "timestamp": int(time.time()),
            "customers": occ, "temperature_c": temperature,
            "people_in_total": counters[0], "people_out_total": counters[1],
        }
        result = fan_logic.process_reading(
            conn, db_path=db, shop_id=shop_id, data=data, received_at=int(time.time()),
            now_ts=time.time(), engine_record=rec)
        conn.execute("COMMIT")
        return result
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Baseline rule boundaries (exact table from the task contract)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("temperature,customers,expected_rule,expected_level,expected_pwm", [
    (30, 0, "HIGH", 2, 1023),      # 30 °C is HIGH
    (29, 6, "HIGH", 2, 1023),      # 6 customers is HIGH
    (30, 6, "HIGH", 2, 1023),      # both
    (24, 2, "OFF", 0, 0),          # OFF band
    (24.9, 2, "OFF", 0, 0),        # just below 25
    (25, 2, "MEDIUM", 1, 675),     # 25 °C does NOT qualify for OFF
    (29, 3, "MEDIUM", 1, 675),     # between bands
    (24, 3, "MEDIUM", 1, 675),     # occupancy above OFF band
    (25, 6, "HIGH", 2, 1023),      # HIGH wins over OFF evaluation
    (29.999, 5, "MEDIUM", 1, 675),
    (26, 0, "MEDIUM", 1, 675),
    (0, 0, "OFF", 0, 0),
])
def test_baseline_boundaries(db, temperature, customers, expected_rule,
                             expected_level, expected_pwm):
    out = fan_logic.evaluate_baseline_rules(temperature, customers)
    assert out["rule"] == expected_rule
    assert out["fan_level"] == expected_level
    assert out["pwm"] == expected_pwm
    assert 0 <= out["fan_level"] <= 2           # level 3 never exists


def test_high_priority_over_off(db):
    # 30 °C with 0 customers must be HIGH even though customers <= 2 —
    # HIGH is evaluated first and has priority over OFF.
    out = fan_logic.evaluate_baseline_rules(30, 0)
    assert out["rule"] == "HIGH" and out["fan_level"] == 2


# ---------------------------------------------------------------------------
# Reason explanations
# ---------------------------------------------------------------------------
def test_reason_distinguishes_high_sources():
    both = fan_logic.evaluate_baseline_rules(31, 7)
    temp = fan_logic.evaluate_baseline_rules(31, 2)
    cust = fan_logic.evaluate_baseline_rules(20, 6)
    assert "both" in both["reason"].lower()
    assert "temperature" in temp["reason"].lower()
    assert "occupancy" in cust["reason"].lower()
    assert "neither" in fan_logic.evaluate_baseline_rules(26, 3)["reason"].lower()
    assert "both off conditions" in \
        fan_logic.evaluate_baseline_rules(24, 1)["reason"].lower()


# ---------------------------------------------------------------------------
# Missing / invalid inputs -> UNAVAILABLE, no recommendation
# ---------------------------------------------------------------------------
def test_missing_temperature_is_unavailable(db):
    out = tick(db, temperature=None, occ=4)
    assert out["decision_status"] in ("UNAVAILABLE", "STALE")
    assert "temperature" in out["unavailable_reason"].lower()
    assert out["recommended_fan_level"] is None
    assert out["recommended_pwm"] is None


def test_invalid_temperature_health_blocks(db):
    out = tick(db, temperature=31.0, occ=2, health="invalid")
    assert out["decision_status"] in ("UNAVAILABLE", "STALE")
    assert out["recommended_fan_level"] is None
    assert "dht11" in out["unavailable_reason"].lower()


def test_unavailable_occupancy_is_unavailable(db):
    out = tick(db, temperature=24.0, occ=None, occ_validity="unavailable")
    assert out["decision_status"] == "UNAVAILABLE"
    assert out["recommended_fan_level"] is None
    assert "occupancy" in out["unavailable_reason"].lower()


def test_held_occupancy_is_a_valid_input(db):
    # the engine's documented hold policy is part of the existing validated
    # occupancy policy — held counts remain usable inputs
    out = tick(db, temperature=24.0, occ=2, occ_validity="held")
    assert out["decision_status"] == "VALID"
    assert out["matched_rule"] == "OFF"
    assert out["recommended_fan_level"] == 0


def test_rejected_engine_record_is_unavailable(db):
    conn = sqlite3.connect(db, timeout=10)
    try:
        conn.execute("BEGIN IMMEDIATE")
        data = {"shop_id": 1, "sequence_number": 1, "timestamp": 1,
                "customers": None, "temperature_c": 30.0}
        out = fan_logic.process_reading(
            conn, db_path=db, shop_id=1, data=data, received_at=2,
            now_ts=2.0,
            engine_record={"rejected": True, "reason": "bad payload"})
        conn.execute("COMMIT")
        assert out["decision_status"] == "UNAVAILABLE"
        assert out["recommended_fan_level"] is None
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Per-shop isolation + persistence + shadow guarantees
# ---------------------------------------------------------------------------
def test_shop_isolation(db):
    tick(db, shop_id=1, temperature=31.0, occ=6)   # HIGH
    tick(db, shop_id=2, temperature=24.0, occ=1)   # OFF
    tick(db, shop_id=3, temperature=26.0, occ=3)   # MEDIUM
    rows, total = fan_logic.get_history(db, limit=10)
    assert total == 3
    by_shop = {r["shop_id"]: r for r in rows}
    assert by_shop[1]["matched_rule"] == "HIGH"
    assert by_shop[2]["matched_rule"] == "OFF"
    assert by_shop[3]["matched_rule"] == "MEDIUM"


def test_decisions_persist_with_required_fields(db):
    tick(db, temperature=31.0, occ=7)
    d = fan_logic.latest_decision(db, 1)
    for field in ("shop_id", "tick_ts", "created_at", "source_timestamp",
                  "temperature_c", "temperature_validity", "occupancy",
                  "occupancy_validity", "matched_rule",
                  "recommended_fan_level", "recommended_pwm", "reason",
                  "decision_status", "execution_mode", "config_version",
                  "data_source"):
        assert field in d, f"missing decision field {field}"
    assert d["data_source"] == "REAL"
    assert d["execution_mode"] == "RECOMMENDATION_ONLY"


def test_shadow_mode_issues_zero_commands(db):
    for t, c in ((31, 6), (24, 0), (26, 3), (31, 0)):
        tick(db, temperature=t, occ=c)
    conn = sqlite3.connect(db)
    try:
        cmds = conn.execute("SELECT COUNT(*) FROM control_commands").fetchone()[0]
        fan_state = conn.execute(
            "SELECT last_requested_fan_level, last_confirmed_fan_level "
            "FROM shop_fan_state WHERE shop_id = 1").fetchone()
    finally:
        conn.close()
    assert cmds == 0                                   # shadow: zero commands
    assert fan_state[0] is None and fan_state[1] is None


def test_tick_uniqueness_on_conflict(db):
    """Same (shop, tick_ts) twice: ON CONFLICT DO NOTHING keeps one row."""
    ts = time.time()
    for _ in range(2):
        conn = sqlite3.connect(db, timeout=10)
        try:
            conn.execute("BEGIN IMMEDIATE")
            rec = occ_view(3, "ok", "reported")
            data = {"shop_id": 1, "sequence_number": 1, "timestamp": 1,
                    "customers": 3, "temperature_c": 26.0}
            fan_logic.process_reading(conn, db_path=db, shop_id=1, data=data,
                                      received_at=1, now_ts=ts,
                                      engine_record=rec)
            conn.execute("COMMIT")
        finally:
            conn.close()
    _, total = fan_logic.get_history(db, limit=10)
    assert total == 1


# ---------------------------------------------------------------------------
# Hysteresis: disabled by default, functional when explicitly enabled
# ---------------------------------------------------------------------------
def test_hysteresis_disabled_by_default(db, monkeypatch):
    monkeypatch.delenv("WSN_FANLOGIC_HYST", raising=False)
    fan_logic.HYSTERESIS.enabled = False
    tick(db, temperature=30.5, occ=2)
    tick(db, temperature=29.6, occ=2)   # inside baseline MEDIUM band
    d = fan_logic.latest_decision(db, 1)
    assert d["matched_rule"] == "MEDIUM"
    assert d["hysteresis_enabled"] == 0 or d["hysteresis_enabled"] is False
    assert d["baseline_rule"] == "MEDIUM"


def test_hysteresis_when_explicitly_enabled(db, monkeypatch):
    monkeypatch.setenv("WSN_FANLOGIC_HYST", "1")
    fan_logic.HYSTERESIS.enabled = True
    fan_logic.HYSTERESIS.high_exit_c = 29.5
    try:
        tick(db, temperature=30.5, occ=2)    # HIGH (baseline)
        tick(db, temperature=29.6, occ=2)    # baseline MEDIUM; inside the
                                             # exit band (>= 29.5) hysteresis
                                             # keeps HIGH to avoid flapping
        d = fan_logic.latest_decision(db, 1)
        assert d["matched_rule"] == "HIGH"
        assert d["hysteresis_applied"] in (1, True)
        assert d["baseline_rule"] == "MEDIUM"
        tick(db, temperature=28.0, occ=2)    # below exit band -> baseline
        d2 = fan_logic.latest_decision(db, 1)
        assert d2["matched_rule"] == "MEDIUM"
        assert d2["hysteresis_applied"] in (0, False)
    finally:
        fan_logic.HYSTERESIS.enabled = False
        monkeypatch.delenv("WSN_FANLOGIC_HYST", raising=False)


# ---------------------------------------------------------------------------
# Infrastructure failure rolls back cleanly (no partial writes)
# ---------------------------------------------------------------------------
def test_module_error_leaves_no_partial_row(db, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("simulated persistence failure")
    monkeypatch.setattr(fan_logic, "_extract_inputs",
                        lambda *a, **k: (_ for _ in ()).throw(
                            RuntimeError("boom")))
    conn = sqlite3.connect(db, timeout=10)
    try:
        conn.execute("BEGIN IMMEDIATE")
        with pytest.raises(Exception):
            fan_logic.process_reading(
                conn, db_path=db, shop_id=1,
                data={"shop_id": 1, "sequence_number": 1, "timestamp": 1,
                      "customers": 1, "temperature_c": 30.0},
                received_at=1, now_ts=1.0, engine_record=occ_view(1, "ok", "reported"))
        conn.execute("ROLLBACK")
    finally:
        conn.close()
    _, total = fan_logic.get_history(db, limit=10)
    assert total == 0


# ---------------------------------------------------------------------------
# Module-B command dispatch: explicit mode + physical verification gate
# ---------------------------------------------------------------------------
def _command_snapshot(db):
    conn = sqlite3.connect(db)
    try:
        commands = conn.execute(
            "SELECT command_id, shop_id, fan_level, status "
            "FROM control_commands ORDER BY id").fetchall()
        state = conn.execute(
            "SELECT last_requested_fan_level, last_command_id "
            "FROM shop_fan_state WHERE shop_id = 1").fetchone()
        return commands, state
    finally:
        conn.close()


def test_auto_command_requires_explicit_hardware_verification(db, monkeypatch):
    monkeypatch.setenv("WSN_FANLOGIC_MODE", "auto_command")
    monkeypatch.delenv("WSN_SM_FAN_VERIFIED", raising=False)
    out = tick(db, temperature=31.0, occ=2)
    assert out["execution_mode"] == "AUTO_COMMAND_BLOCKED_UNVERIFIED"
    assert out["command_status"] == "BLOCKED_UNVERIFIED"
    commands, state = _command_snapshot(db)
    assert commands == []
    assert state[0] is None and state[1] is None


def test_auto_command_enqueues_exact_module_b_level(db, monkeypatch):
    monkeypatch.setenv("WSN_FANLOGIC_MODE", "auto_command")
    monkeypatch.setenv("WSN_SM_FAN_VERIFIED", "1")
    out = tick(db, temperature=31.0, occ=2)
    commands, state = _command_snapshot(db)
    assert out["execution_mode"] == "AUTO_COMMAND"
    assert out["command_status"] == "ISSUED"
    assert out["command_id"] == commands[0][0]
    assert commands == [(out["command_id"], 1, 2, "PENDING")]
    assert state[0] == 2 and state[1] == out["command_id"]


def test_auto_command_suppresses_duplicate_pending_commands(db, monkeypatch):
    monkeypatch.setenv("WSN_FANLOGIC_MODE", "auto_command")
    monkeypatch.setenv("WSN_SM_FAN_VERIFIED", "1")
    first = tick(db, temperature=31.0, occ=2)
    second = tick(db, temperature=31.5, occ=2)
    commands, _state = _command_snapshot(db)
    assert len(commands) == 1
    assert first["command_status"] == "ISSUED"
    assert second["command_status"] == "ALREADY_PENDING"
    assert second["command_id"] == first["command_id"]


def test_auto_command_does_not_repeat_confirmed_level(db, monkeypatch):
    monkeypatch.setenv("WSN_FANLOGIC_MODE", "auto_command")
    monkeypatch.setenv("WSN_SM_FAN_VERIFIED", "1")
    first = tick(db, temperature=31.0, occ=2)
    conn = sqlite3.connect(db)
    try:
        conn.execute(
            "UPDATE control_commands SET status='EXECUTED', applied_fan_level=2 "
            "WHERE command_id=?", (first["command_id"],))
        conn.execute(
            "UPDATE shop_fan_state SET last_confirmed_fan_level=2 "
            "WHERE shop_id=1")
        conn.commit()
    finally:
        conn.close()
    second = tick(db, temperature=31.0, occ=2)
    commands, _state = _command_snapshot(db)
    assert len(commands) == 1
    assert second["command_status"] == "ALREADY_CONFIRMED"


def test_auto_command_respects_existing_manual_override(db, monkeypatch):
    monkeypatch.setenv("WSN_FANLOGIC_MODE", "auto_command")
    monkeypatch.setenv("WSN_SM_FAN_VERIFIED", "1")
    now = time.time()
    conn = sqlite3.connect(db)
    try:
        conn.execute("""
            CREATE TABLE smart_logic_state (
                shop_id INTEGER PRIMARY KEY, state_json TEXT NOT NULL,
                algorithm_version TEXT NOT NULL, updated_at INTEGER NOT NULL
            )
        """)
        conn.execute(
            "INSERT INTO smart_logic_state (shop_id, state_json, algorithm_version, updated_at) "
            "VALUES (?, ?, ?, ?)",
            (1, __import__("json").dumps({
                "state": {"supervisor": {"manual_override_until": now + 90}}
            }), "test", int(now)))
        conn.commit()
    finally:
        conn.close()
    out = tick(db, temperature=31.0, occ=2)
    commands, _state = _command_snapshot(db)
    assert out["command_status"] == "BLOCKED_MANUAL_OVERRIDE"
    assert commands == []
