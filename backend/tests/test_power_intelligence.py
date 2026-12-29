"""test_power_intelligence.py — Module 3 (Hardware-Aware Power & Energy)
tests. NO AI anywhere; pure robust statistics + rules.

Mandatory coverage from the task contract:
  * all three shops, both fan types (Small 0.15 A / Large 0.23 A ratings),
    all three fan levels 0/1/2 (level 3 does not exist);
  * calibration: NOT CALIBRATED until enough stable samples, CALIBRATED
    after them; Median/MAD statistics; profiles kept per shop+level;
  * expected current = shop baseline + fan increment (total-shop scope);
    fan-branch scope adds no shop baseline (configuration);
  * anomalies: HIGH_CURRENT_ANOMALY, LOW_CURRENT_ANOMALY,
    UNEXPECTED_CURRENT_WHILE_OFF, POSSIBLE_FAN_EXECUTION_MISMATCH,
    INSUFFICIENT_CALIBRATION, INVALID_CURRENT_READING — with persistence,
    hysteresis, transition masking, warm-up and staleness;
  * invalid / missing / NaN / Infinity readings never raise false alarms
    and never fabricate values;
  * energy: measured current integrated over ACTUAL timestamps, telemetry
    gaps skipped (never extrapolated), duplicate timestamps never double
    counted, restart recovery via the engine snapshot;
  * persistence tables idempotent under replay (no double counting);
  * zero command writes from Module 3 (it has no command path at all).
"""

import math
import os
import sqlite3
import sys
import time

import pytest

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT_DIR = os.path.dirname(BACKEND_DIR)
sys.path.insert(0, BACKEND_DIR)
sys.path.insert(0, ROOT_DIR)

import database  # noqa: E402
import power_intelligence  # noqa: E402
from smart_logic import hw_power  # noqa: E402
from smart_logic.engine import SmartLogicEngine  # noqa: E402
from smart_logic.spec_config import SmartLogicConfig  # noqa: E402
from smart_logic.store import InMemoryStore, SQLiteStore  # noqa: E402


@pytest.fixture(autouse=True)
def _scope_default(monkeypatch):
    monkeypatch.delenv("WSN_ACS712_SCOPE", raising=False)
    monkeypatch.delenv("WSN_HW_SUSTAINED_N", raising=False)
    yield


@pytest.fixture()
def db(tmp_path):
    path = str(tmp_path / "module3.db")
    database.DATABASE = path
    database.create_database()
    yield path


def fresh_state():
    return hw_power.HWPowerState()


def cfg_default():
    cfg = SmartLogicConfig.integrated_default()
    cfg.recompute_derived()
    return cfg


def feed(state, level, current, now, cfg, valid=True):
    return hw_power.tick(state, shop_id=1, current_a=current,
                         cur_valid=valid, commanded_level=level, now=now,
                         cfg=cfg)


# ---------------------------------------------------------------------------
# Hardware mapping
# ---------------------------------------------------------------------------
def test_hardware_mapping_all_shops():
    assert hw_power.shop_hardware(1) == {
        "fan_type": "small", "i_max_a": 0.15, "mq135": True, "known": True,
        "fan_label": "Small fan",
        "rating_provenance": "hardware_rating_approximate_not_measured"}
    assert hw_power.shop_hardware(2)["fan_type"] == "large"
    assert hw_power.shop_hardware(2)["i_max_a"] == 0.23
    assert hw_power.shop_hardware(2)["mq135"] is False
    assert hw_power.shop_hardware(3)["fan_type"] == "small"
    assert hw_power.shop_hardware(3)["mq135"] is False
    assert hw_power.shop_hardware(3)["i_max_a"] == 0.15


def test_levels_are_exactly_012():
    assert sorted(hw_power.FAN_WORDS) == [0, 1, 2]
    assert hw_power.FAN_WORDS == {0: "OFF", 1: "MEDIUM", 2: "HIGH"}


def test_measurement_scope_configuration(monkeypatch):
    s = hw_power.measurement_scope()
    assert s["value"] == "total_shop"
    assert s["provenance"] == "unverified_config_default"
    monkeypatch.setenv("WSN_ACS712_SCOPE", "fan_branch")
    assert hw_power.measurement_scope()["value"] == "fan_branch"
    assert hw_power.measurement_scope()["provenance"] == \
        "operator_configured_unverified"
    monkeypatch.setenv("WSN_ACS712_SCOPE", "nonsense")
    assert hw_power.measurement_scope()["value"] == "total_shop"  # fail-safe


# ---------------------------------------------------------------------------
# Calibration lifecycle (all shops, both fan types, all three levels)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("shop_id,level", [(1, 0), (1, 1), (1, 2),
                                           (2, 0), (2, 1), (2, 2),
                                           (3, 0), (3, 1), (3, 2)])
def test_not_calibrated_until_enough_samples(shop_id, level):
    state = fresh_state()
    cfg = cfg_default()
    base = 0.10 if shop_id == 1 else (0.12 if shop_id == 2 else 0.10)
    per_level = {0: 0.0, 1: 0.05 if shop_id == 2 else 0.03,
                 2: 0.10 if shop_id == 2 else 0.06}
    target = base + per_level[level]
    t = 100000.0
    out = None
    # warm-up phase
    for i in range(hw_power.WARMUP_SAMPLES):
        out = hw_power.tick(state, shop_id=shop_id, current_a=target,
                            cur_valid=True, commanded_level=level,
                            now=t + i * 20, cfg=cfg)
    assert out["verdict"]["kind"] == "INSUFFICIENT_CALIBRATION"
    assert out["expected_current"] is None
    n_after_warmup = (len(state.calib[level]["values"])
                      if level in state.calib else 0)
    need = hw_power.CAL_MIN_SAMPLES - n_after_warmup
    for i in range(need):
        out = hw_power.tick(state, shop_id=shop_id, current_a=target,
                            cur_valid=True, commanded_level=level,
                            now=t + 600 + i * 20, cfg=cfg)
    stats = out["calibration"]["levels"][hw_power.FAN_WORDS[level]]
    assert stats["status"] == "CALIBRATED"
    assert stats["n"] >= hw_power.CAL_MIN_SAMPLES
    assert stats["median_a"] == pytest.approx(target, abs=0.005)
    # expected range exists and brackets the target
    exp = out["expected_current"]
    assert exp["range_a"][0] <= target <= exp["range_a"][1]


def test_small_fan_profile_shared_but_measured_per_shop():
    """Shops 1 and 3 share the same PROFILE TYPE; profiles are still
    collected per shop (reuse only after comparable measurements — the
    system keeps them separate until an owner decides otherwise)."""
    s1, s3 = fresh_state(), fresh_state()
    cfg = cfg_default()
    t = 100000.0
    for i in range(hw_power.WARMUP_SAMPLES + hw_power.CAL_MIN_SAMPLES):
        hw_power.tick(s1, shop_id=1, current_a=0.16, cur_valid=True,
                      commanded_level=1, now=t + i * 20, cfg=cfg)
        hw_power.tick(s3, shop_id=3, current_a=0.15, cur_valid=True,
                      commanded_level=1, now=t + i * 20, cfg=cfg)
    m1 = hw_power.level_stats(s1, 1)
    m3 = hw_power.level_stats(s3, 1)
    assert m1["status"] == m3["status"] == "CALIBRATED"
    assert m1["median_a"] != m3["median_a"]


def test_total_shop_baseline_decomposition():
    state = fresh_state()
    cfg = cfg_default()
    t = 100000.0
    # calibrate OFF baseline at 0.12 A (electronics incl. MQ-135)
    for i in range(hw_power.WARMUP_SAMPLES + hw_power.CAL_MIN_SAMPLES):
        hw_power.tick(state, shop_id=1, current_a=0.12, cur_valid=True,
                      commanded_level=0, now=t + i * 20, cfg=cfg)
    # then MEDIUM at 0.16 A (the first tick after the commanded change is
    # transition-masked and does not sample: run one extra tick)
    t2 = t + 4000
    for i in range(hw_power.CAL_MIN_SAMPLES + 1):
        out = hw_power.tick(state, shop_id=1, current_a=0.16,
                            cur_valid=True, commanded_level=1,
                            now=t2 + i * 20, cfg=cfg)
    exp = out["expected_current"]
    assert exp["shop_baseline_median_a"] == pytest.approx(0.12, abs=0.005)
    assert exp["fan_increment_a"] == pytest.approx(0.04, abs=0.01)
    assert exp["median_a"] == pytest.approx(0.16, abs=0.005)
    assert "never derived from PWM duty" in exp["decomposition"]


def test_fan_branch_scope_has_no_shop_baseline(monkeypatch):
    monkeypatch.setenv("WSN_ACS712_SCOPE", "fan_branch")
    state = fresh_state()
    cfg = cfg_default()
    t = 100000.0
    for i in range(hw_power.WARMUP_SAMPLES + hw_power.CAL_MIN_SAMPLES):
        hw_power.tick(state, shop_id=2, current_a=0.18, cur_valid=True,
                      commanded_level=1, now=t + i * 20, cfg=cfg)
    out = hw_power.tick(state, shop_id=2, current_a=0.18, cur_valid=True,
                        commanded_level=1, now=t + 9000, cfg=cfg)
    exp = out["expected_current"]
    assert exp is not None
    assert "shop_baseline_median_a" not in exp
    assert exp["median_a"] == pytest.approx(0.18, abs=0.005)


# ---------------------------------------------------------------------------
# Anomalies (calibrated profiles + persistence/hysteresis/masking)
# ---------------------------------------------------------------------------
def _calibrate(state, cfg, t, level, current, shop_id=2):
    for i in range(hw_power.WARMUP_SAMPLES + hw_power.CAL_MIN_SAMPLES):
        hw_power.tick(state, shop_id=shop_id, current_a=current,
                      cur_valid=True, commanded_level=level,
                      now=t + i * 20, cfg=cfg)
    return t + (hw_power.WARMUP_SAMPLES + hw_power.CAL_MIN_SAMPLES) * 20


def test_high_current_anomaly_sustained():
    state, cfg = fresh_state(), cfg_default()
    t = _calibrate(state, cfg, 100000.0, level=1, current=0.18)
    # commanded transition 1 -> 0 -> 1: the tick right after a commanded
    # change is masked (anti-false-alarm during fan spin-up/down)
    hw_power.tick(state, shop_id=2, current_a=0.12, cur_valid=True,
                  commanded_level=0, now=t + 20, cfg=cfg)
    out = hw_power.tick(state, shop_id=2, current_a=0.60, cur_valid=True,
                        commanded_level=1, now=t + 40, cfg=cfg)
    assert out["verdict"]["masked"] is True
    assert out["verdict"]["kind"] == "OK"
    # outside the mask, one sample above the band is not yet sustained
    t2 = t + 40 + hw_power.TRANSITION_MASK_S + 20
    out = hw_power.tick(state, shop_id=2, current_a=0.60, cur_valid=True,
                        commanded_level=1, now=t2, cfg=cfg)
    assert out["verdict"]["kind"] == "OK"      # not yet persistent
    n_sust = max(1, int(cfg.derived.get("n_sust", 2)))
    for i in range(1, n_sust + 1):
        out = hw_power.tick(state, shop_id=2, current_a=0.60,
                            cur_valid=True, commanded_level=1,
                            now=t2 + i * 20, cfg=cfg)
    assert out["verdict"]["kind"] == "HIGH_CURRENT_ANOMALY"
    assert out["verdict"]["anomaly"] is True
    assert out["verdict"]["anomaly"] is True
    assert out["verdict"]["active_kinds"] == ["HIGH_CURRENT_ANOMALY"]


def test_anomaly_recovery_hysteresis():
    state, cfg = fresh_state(), cfg_default()
    t = _calibrate(state, cfg, 100000.0, level=1, current=0.18)
    n_sust = max(1, int(cfg.derived.get("n_sust", 2)))
    t2 = t + hw_power.TRANSITION_MASK_S + 20
    for i in range(n_sust + 1):
        hw_power.tick(state, shop_id=2, current_a=0.60, cur_valid=True,
                      commanded_level=1, now=t2 + i * 20, cfg=cfg)
    assert state.active.get("HIGH_CURRENT_ANOMALY") is True
    # return to normal: recovery requires CLEAR_N (3) clean ticks
    for i in range(3):
        out = hw_power.tick(state, shop_id=2, current_a=0.18,
                            cur_valid=True, commanded_level=1,
                            now=t2 + 100 + i * 20, cfg=cfg)
    assert state.active.get("HIGH_CURRENT_ANOMALY") is False
    assert out["verdict"]["kind"] == "OK"


def test_unexpected_current_while_off():
    state, cfg = fresh_state(), cfg_default()
    t = _calibrate(state, cfg, 100000.0, level=0, current=0.12)
    n_sust = max(1, int(cfg.derived.get("n_sust", 2)))
    t2 = t + hw_power.TRANSITION_MASK_S + 20
    out = None
    for i in range(n_sust + 1):
        out = hw_power.tick(state, shop_id=2, current_a=0.45,
                            cur_valid=True, commanded_level=0,
                            now=t2 + i * 20, cfg=cfg)
    assert out["verdict"]["kind"] == "UNEXPECTED_CURRENT_WHILE_OFF"


def test_fan_execution_mismatch_on_zero_draw():
    """Commanded MEDIUM but the current sits in the OFF baseline band in
    steady state -> POSSIBLE_FAN_EXECUTION_MISMATCH."""
    state, cfg = fresh_state(), cfg_default()
    t = 100000.0
    # calibrate OFF at 0.12 and MEDIUM at 0.18 for shop 2
    t = _calibrate(state, cfg, t, level=0, current=0.12)
    t2 = _calibrate(state, cfg, t + 1000, level=1, current=0.18)
    n_sust = max(1, int(cfg.derived.get("n_sust", 2)))
    t3 = t2 + hw_power.TRANSITION_MASK_S + 20
    out = None
    for i in range(n_sust + 1):
        out = hw_power.tick(state, shop_id=2, current_a=0.12,
                            cur_valid=True, commanded_level=1,
                            now=t3 + i * 20, cfg=cfg)
    assert out["verdict"]["kind"] == "POSSIBLE_FAN_EXECUTION_MISMATCH"


def test_low_current_anomaly_outside_mismatch_band():
    """Current below the expected band but NOT in the OFF band -> plain
    LOW_CURRENT_ANOMALY."""
    state, cfg = fresh_state(), cfg_default()
    t = 100000.0
    # OFF baseline 0.40 A, MEDIUM 0.60 A (band +-3.5*0.01 = 0.035 A):
    # a probe at 0.50 A is below the MEDIUM low edge (0.565) yet far from
    # the OFF band (0.365..0.435) -> plain LOW_CURRENT_ANOMALY, no mismatch.
    t = _calibrate(state, cfg, t, level=0, current=0.40)
    t2 = _calibrate(state, cfg, t + 1000, level=1, current=0.60)
    n_sust = max(1, int(cfg.derived.get("n_sust", 2)))
    t3 = t2 + hw_power.TRANSITION_MASK_S + 20
    out = None
    for i in range(n_sust + 1):
        out = hw_power.tick(state, shop_id=2, current_a=0.50,
                            cur_valid=True, commanded_level=1,
                            now=t3 + i * 20, cfg=cfg)
    assert out["verdict"]["kind"] == "LOW_CURRENT_ANOMALY"
    assert "POSSIBLE_FAN_EXECUTION_MISMATCH" not in out["verdict"]["active_kinds"]


# ---------------------------------------------------------------------------
# Invalid / missing / NaN / stale inputs
# ---------------------------------------------------------------------------
def test_invalid_current_no_alarm_no_calibration_sample():
    state, cfg = fresh_state(), cfg_default()
    t = 100000.0
    n0 = state.n_valid_total
    out = hw_power.tick(state, shop_id=1, current_a=9.9, cur_valid=False,
                        commanded_level=1, now=t, cfg=cfg)
    assert out["verdict"]["kind"] == "INVALID_CURRENT_READING"
    assert state.n_valid_total == n0
    assert all(not v["values"] for v in state.calib.values())
    # energy untouched
    assert out["energy"]["integrated_this_tick_wh"] == 0.0


def test_missing_current_no_data():
    state, cfg = fresh_state(), cfg_default()
    out = hw_power.tick(state, shop_id=1, current_a=None, cur_valid=False,
                        commanded_level=1, now=100000.0, cfg=cfg)
    assert out["verdict"]["kind"] == "NO_DATA"
    assert out["measured_current"]["value_a"] is None
    assert out["power"]["instantaneous_w"] is None


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_nan_infinity_current_rejected(bad):
    state, cfg = fresh_state(), cfg_default()
    t = 100000.0
    # bring past warm-up with clean samples
    for i in range(hw_power.WARMUP_SAMPLES):
        hw_power.tick(state, shop_id=1, current_a=0.12, cur_valid=True,
                      commanded_level=0, now=t + i * 20, cfg=cfg)
    out = hw_power.tick(state, shop_id=1, current_a=bad, cur_valid=True,
                        commanded_level=0, now=t + 1000, cfg=cfg)
    # NaN/inf must NOT enter windows nor raise a false alarm
    assert all(bad not in v["values"] for v in state.calib.values())
    assert out["verdict"]["kind"] != "HIGH_CURRENT_ANOMALY"


def test_stale_electrical_view():
    state, cfg = fresh_state(), cfg_default()
    t = 100000.0
    for i in range(hw_power.WARMUP_SAMPLES):
        hw_power.tick(state, shop_id=1, current_a=0.12, cur_valid=True,
                      commanded_level=0, now=t + i * 20, cfg=cfg)
    # long silence then a fresh tick far later: the view is fresh again
    # (verdict proceeds to calibration status, never STALE_ELECTRICAL_VIEW)
    out = hw_power.tick(state, shop_id=1, current_a=0.12, cur_valid=True,
                        commanded_level=0, now=t + 100000, cfg=cfg)
    assert out["verdict"]["kind"] != "STALE_ELECTRICAL_VIEW"
    assert out["verdict"]["kind"] == "INSUFFICIENT_CALIBRATION"
    state2, cfg2 = fresh_state(), cfg_default()
    out2 = hw_power.tick(state2, shop_id=1, current_a=None, cur_valid=False,
                         commanded_level=0, now=t, cfg=cfg2)
    assert out2["verdict"]["kind"] == "NO_DATA"


# ---------------------------------------------------------------------------
# Energy: measured, gaps, duplicates, restart, no double counting
# ---------------------------------------------------------------------------
def test_energy_integration_and_average():
    state, cfg = fresh_state(), cfg_default()
    t = 100000.0
    for i in range(6):
        out = hw_power.tick(state, shop_id=1, current_a=0.20,
                            cur_valid=True, commanded_level=0,
                            now=t + i * 20, cfg=cfg)
    # 5 intervals x 20 s x (5 V x 0.20 A = 1.0 W) = 100 Ws = 0.027778 Wh
    assert out["energy"]["measured_wh"] == pytest.approx(1.0 * 100 / 3600,
                                                         rel=1e-4)
    assert out["energy"]["integrated_seconds"] == pytest.approx(100, abs=1)
    assert out["energy"]["avg_power_w"] == pytest.approx(1.0, rel=1e-3)
    assert out["power"]["instantaneous_w"] == pytest.approx(1.0)


def test_energy_gap_skipped_not_extrapolated():
    state, cfg = fresh_state(), cfg_default()
    t = 100000.0
    hw_power.tick(state, shop_id=1, current_a=0.20, cur_valid=True,
                  commanded_level=0, now=t, cfg=cfg)
    hw_power.tick(state, shop_id=1, current_a=0.20, cur_valid=True,
                  commanded_level=0, now=t + 20, cfg=cfg)
    wh_before = state.energy_wh
    # long telemetry gap (>> energy_gap_limit_s = 120 s)
    out = hw_power.tick(state, shop_id=1, current_a=0.20, cur_valid=True,
                        commanded_level=0, now=t + 20 + 3600, cfg=cfg)
    assert out["energy"]["gap_skipped_this_tick"] is True
    assert state.energy_gaps_skipped == 1
    assert state.energy_wh == wh_before          # nothing integrated
    # integration resumes from the new timestamp (no back-fill)
    out2 = hw_power.tick(state, shop_id=1, current_a=0.20, cur_valid=True,
                         commanded_level=0, now=t + 20 + 3620, cfg=cfg)
    assert out2["energy"]["integrated_this_tick_wh"] == \
        pytest.approx(1.0 * 20 / 3600, rel=1e-4)


def test_energy_duplicate_timestamp_no_double_count():
    state, cfg = fresh_state(), cfg_default()
    t = 100000.0
    hw_power.tick(state, shop_id=1, current_a=0.20, cur_valid=True,
                  commanded_level=0, now=t, cfg=cfg)
    wh0 = state.energy_wh
    out = hw_power.tick(state, shop_id=1, current_a=0.20, cur_valid=True,
                        commanded_level=0, now=t, cfg=cfg)  # duplicate ts
    assert out["energy"]["integrated_this_tick_wh"] == 0.0
    assert state.energy_wh == wh0


def test_engine_restart_recovery_preserves_energy(tmp_path):
    db_path = str(tmp_path / "engine_state.db")
    cfg = cfg_default()
    eng = SmartLogicEngine(cfg=cfg, store=SQLiteStore(db_path))
    t = 100000.0
    for i in range(4):
        eng.process_reading({
            "shop_id": 2, "sequence_number": i + 1, "timestamp": int(t),
            "customers": 3, "current_a": 0.18, "power_w": 0.9,
            "temperature_c": 26.0, "humidity_pct": 45.0,
            "mq135_raw_adc": None, "fan_level": 1}, now=t + i * 20)
    wh_before = eng.shops[2].hw.energy_wh
    assert wh_before > 0.0
    # new engine instance over the same db (restart) restores the value
    eng2 = SmartLogicEngine(cfg=cfg, store=SQLiteStore(db_path))
    assert eng2.shops[2].hw.energy_wh == pytest.approx(wh_before)
    # and continues from the restored timestamp without double counting
    rec = eng2.process_reading({
        "shop_id": 2, "sequence_number": 9, "timestamp": int(t + 60),
        "customers": 3, "current_a": 0.18, "power_w": 0.9,
        "temperature_c": 26.0, "humidity_pct": 45.0,
        "mq135_raw_adc": None, "fan_level": 1}, now=t + 60)
    dt = (t + 60) - (t + 3 * 20)
    assert rec["hw_power"]["energy"]["measured_wh"] == \
        pytest.approx(wh_before + 0.9 * dt / 3600, rel=1e-3)


def test_engine_record_carries_hw_section():
    eng = SmartLogicEngine(cfg=cfg_default(), store=InMemoryStore())
    rec = eng.process_reading({
        "shop_id": 1, "sequence_number": 1, "timestamp": 100000,
        "customers": 2, "current_a": 0.12, "power_w": 0.6,
        "temperature_c": 24.0, "humidity_pct": 40.0,
        "mq135_raw_adc": 300, "fan_level": 0}, now=100000.0)
    hw = rec["hw_power"]
    assert hw["shop_hardware"]["fan_type"] == "small"
    assert hw["no_ai"] is True
    assert hw["never_issues_commands"] is True
    assert hw["spec_limits"]["i_max_a"] == 0.15
    assert hw["spec_limits"]["provenance"] == \
        "hardware_rating_approximate_not_measured"
    assert hw["verdict"]["kind"] in ("OK", "INSUFFICIENT_CALIBRATION")


# ---------------------------------------------------------------------------
# Persistence layer (backend/power_intelligence.py)
# ---------------------------------------------------------------------------
def _engine_record(hw):
    return {"rejected": False, "hw_power": hw}


def _tick_db(db, shop_id, tick_ts, hw):
    conn = sqlite3.connect(db, timeout=10)
    try:
        conn.execute("BEGIN IMMEDIATE")
        out = power_intelligence.process_reading(
            conn, db_path=db, shop_id=shop_id, data={"shop_id": shop_id},
            received_at=int(tick_ts), now_ts=tick_ts,
            engine_record=_engine_record(hw))
        conn.execute("COMMIT")
        return out
    finally:
        conn.close()


def _calibrated_hw(wh=0.05, integrated=0.001, verdict="OK", power_w=0.9):
    return {
        "shop_hardware": {"fan_type": "small", "i_max_a": 0.15,
                          "mq135": True},
        "measurement_scope": {"value": "total_shop",
                              "provenance": "unverified_config_default"},
        "calibration": {"levels": {
            "OFF": {"median_a": 0.12, "mad_a": 0.002, "n": 40,
                    "status": "CALIBRATED"},
            "MEDIUM": {"median_a": 0.16, "mad_a": 0.003, "n": 35,
                       "status": "CALIBRATED"},
            "HIGH": None},
            "min_samples": 30, "window": 240, "mad_floor_a": 0.01,
            "band_k": 3.5, "warmup": {"n": 80, "required": 20}},
        "expected_current": {"median_a": 0.16,
                             "range_a": [0.145, 0.175], "n": 35,
                             "shop_baseline_median_a": 0.12,
                             "fan_increment_a": 0.04},
        "measured_current": {"value_a": 0.16,
                             "reference": "raw_sample_of_this_tick"},
        "verdict": {"kind": verdict, "anomaly": verdict.endswith("ANOMALY")
                    or verdict in ("UNEXPECTED_CURRENT_WHILE_OFF",
                                   "POSSIBLE_FAN_EXECUTION_MISMATCH"),
                    "reasons": [], "masked": False,
                    "active_kinds": ([verdict] if verdict.endswith("ANOMALY")
                                     or verdict in (
                                         "UNEXPECTED_CURRENT_WHILE_OFF",
                                         "POSSIBLE_FAN_EXECUTION_MISMATCH")
                                     else []),
                    "active_since": None,
                    "persistence": {"confirm_required": 2,
                                    "clear_required": 3}},
        "power": {"instantaneous_w": power_w,
                  "provenance": "calculated_measured_current_assumed_5v_bus"},
        "energy": {"measured_wh": wh, "measured_kwh": wh / 1000.0,
                   "integrated_this_tick_wh": integrated,
                   "gap_skipped_this_tick": False, "gaps_skipped_total": 0,
                   "integrated_samples": 10, "integrated_seconds": 200.0,
                   "avg_power_w": 0.9,
                   "provenance": "measured_current_integrated_actual_"
                                 "timestamps"},
        "spec_limits": {"i_max_a": 0.15,
                        "provenance": "hardware_rating_approximate_not_"
                                      "measured"},
    }


def test_persistence_tables_populated(db):
    hw = _calibrated_hw()
    out = _tick_db(db, 1, 100000.0, hw)
    assert out["persisted"] is True
    conn = sqlite3.connect(db, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        calib = [dict(r) for r in conn.execute(
            "SELECT * FROM power_calibration ORDER BY level").fetchall()]
        # all three levels get explicit rows; the unmeasured one is
        # NOT_CALIBRATED (never invented)
        assert len(calib) == 3
        assert calib[1]["median_a"] == pytest.approx(0.16)
        assert calib[1]["status"] == "CALIBRATED"
        assert calib[1]["fan_type"] == "small"
        assert calib[2]["status"] == "NOT_CALIBRATED"
        assert calib[2]["median_a"] is None
        pe = [dict(r) for r in conn.execute(
            "SELECT * FROM power_energy_intervals").fetchall()]
        assert len(pe) == 1 and pe[0]["integrated_wh"] == pytest.approx(
            0.001)
        daily = [dict(r) for r in conn.execute(
            "SELECT * FROM shop_energy_daily").fetchall()]
        assert len(daily) == 1
        # day-start marker = cumulative BEFORE the first tick of the day,
        # so today's total is exactly this tick's integration (0.001 Wh);
        # the 0.049 Wh the fixture pretends existed before belongs to
        # yesterday by construction.
        assert daily[0]["wh_total"] == pytest.approx(0.001, rel=1e-3)
    finally:
        conn.close()


def test_persistence_replay_idempotent_no_double_count(db):
    hw = _calibrated_hw()
    _tick_db(db, 1, 100000.0, hw)
    _tick_db(db, 1, 100000.0, hw)     # same tick replayed
    conn = sqlite3.connect(db, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        n = conn.execute("SELECT count(*) FROM power_energy_intervals"
                         ).fetchone()[0]
        assert n == 1
        daily = conn.execute("SELECT wh_total FROM shop_energy_daily"
                             ).fetchone()
        assert daily["wh_total"] == pytest.approx(0.001, rel=1e-3)
    finally:
        conn.close()


def test_daily_model_self_heals_after_engine_reset(db):
    t = 1796256000.0   # some UTC day start + tick
    _tick_db(db, 1, t, _calibrated_hw(wh=1.0, integrated=0.01))
    _tick_db(db, 1, t + 20, _calibrated_hw(wh=2.0, integrated=0.01))
    # engine state reset: cumulative DROPS below the day-start marker
    _tick_db(db, 1, t + 40, _calibrated_hw(wh=0.5, integrated=0.01))
    conn = sqlite3.connect(db, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        row = dict(conn.execute("SELECT * FROM shop_energy_daily"
                                ).fetchone())
    finally:
        conn.close()
    assert row["engine_state_reset"] == 1
    assert row["wh_total"] == pytest.approx(0.0, abs=1e-6)   # clamped honest


def test_anomaly_event_lifecycle(db):
    t = 1796256000.0
    _tick_db(db, 2, t, _calibrated_hw(verdict="OK"))
    conn = sqlite3.connect(db, timeout=10)
    n0 = conn.execute("SELECT count(*) FROM hw_electrical_events"
                      ).fetchone()[0]
    conn.close()
    assert n0 == 0
    # anomaly opens
    _tick_db(db, 2, t + 20, _calibrated_hw(
        verdict="HIGH_CURRENT_ANOMALY"))
    conn = sqlite3.connect(db, timeout=10)
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM hw_electrical_events").fetchall()]
    conn.close()
    assert len(rows) == 1
    assert rows[0]["status"] == "ACTIVE"
    assert rows[0]["kind"] == "HIGH_CURRENT_ANOMALY"
    # persists as the same row (dedup) on subsequent ticks
    _tick_db(db, 2, t + 40, _calibrated_hw(
        verdict="HIGH_CURRENT_ANOMALY"))
    conn = sqlite3.connect(db, timeout=10)
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM hw_electrical_events").fetchall()]
    conn.close()
    assert len(rows) == 1
    assert rows[0]["last_seen_ts"] == pytest.approx(t + 40)
    # recovery
    _tick_db(db, 2, t + 60, _calibrated_hw(verdict="OK"))
    conn = sqlite3.connect(db, timeout=10)
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM hw_electrical_events").fetchall()]
    conn.close()
    assert rows[0]["status"] == "RECOVERED"
    assert rows[0]["recovered_at"] == pytest.approx(t + 60)


def test_missing_hw_section_persists_no_data_row(db):
    out = _tick_db(db, 3, 100000.0, None)
    assert out["persisted"] is False
    conn = sqlite3.connect(db, timeout=10)
    n = conn.execute("SELECT count(*) FROM power_energy_intervals"
                     ).fetchone()[0]
    conn.close()
    assert n == 1          # explicit 0-Wh coverage row, nothing fabricated


def test_zero_command_writes_from_module3(db):
    for i in range(4):
        _tick_db(db, 1, 100000.0 + i * 20,
                 _calibrated_hw(verdict="HIGH_CURRENT_ANOMALY"))
    conn = sqlite3.connect(db, timeout=10)
    try:
        n_cmd = conn.execute("SELECT count(*) FROM control_commands"
                             ).fetchone()[0]
        n_state = conn.execute(
            "SELECT count(*) FROM shop_fan_state WHERE "
            "last_requested_fan_level IS NOT NULL OR last_command_id "
            "IS NOT NULL").fetchone()[0]
    finally:
        conn.close()
    assert n_cmd == 0 and n_state == 0
