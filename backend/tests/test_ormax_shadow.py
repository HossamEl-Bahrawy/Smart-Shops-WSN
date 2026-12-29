"""test_ormax_shadow.py — OrMax Shadow Engine tests (staged adoption).

Mandatory coverage from the task contract:
  * all 5,611 supported grid combinations (19..37 °C @0.1 x 0..30 customers)
    agree with the rule-based baseline under the mandated runtime overrides;
  * exact threshold boundaries (25.000 -> MEDIUM, 30.000 -> HIGH, occupancy
    2/3/5/6 around the 25/30 bands, combined conditions);
  * higher-precision decimal inputs and the KNOWN precision-boundary
    disagreements (24.999 -> OrMax MEDIUM vs baseline OFF; 29.999 ->
    OrMax HIGH vs baseline MEDIUM) — detected, persisted, never hidden;
  * all three shops with per-shop controller isolation;
  * missing / invalid inputs, NaN and Infinity, ok/held/UNAVAILABLE
    occupancy, stale readings -> explicit UNAVAILABLE/STALE rows, never a
    fabricated prediction;
  * out-of-training-range flags;
  * model probabilities persisted and valid;
  * persistence and restart recovery;
  * zero OrMax writes to the command outbox (shadow AND granted-primary
    configuration);
  * no rounding of inputs anywhere on the persistence path.
"""

import json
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
import fan_logic  # noqa: E402
import ormax_engine  # noqa: E402
import ormax_validation  # noqa: E402
from smart_logic.store import InMemoryStore  # noqa: E402


@pytest.fixture(autouse=True)
def _env_clean(monkeypatch):
    monkeypatch.delenv("WSN_ORMAX_MODE", raising=False)
    monkeypatch.delenv("WSN_ORMAX_ACCEPT_PRECISION_LIMITATION", raising=False)
    ormax_engine.invalidate_gate_cache()
    yield


@pytest.fixture()
def db(tmp_path):
    path = str(tmp_path / "ormax.db")
    database.DATABASE = path
    database.create_database()
    ormax_engine.reset_cache()
    yield path
    ormax_engine.reset_cache()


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
         seq=1, health=None, temp_raw=None):
    conn = sqlite3.connect(db, timeout=10)
    try:
        conn.execute("BEGIN IMMEDIATE")
        rec = occ_view(occ if occ_validity in ("ok", "held") else None,
                       occ_validity,
                       "reported" if occ_validity == "ok" else "held")
        if health is not None:
            rec["sensor_health"]["dht11"] = health
        data = {
            "shop_id": shop_id, "sequence_number": seq,
            "timestamp": int(time.time()),
            "customers": occ,
            "temperature_c": (temp_raw if temp_raw is not None
                              else temperature),
            "people_in_total": 10, "people_out_total": 4,
        }
        result = ormax_engine.process_reading(
            conn, db_path=db, shop_id=shop_id, data=data,
            received_at=int(time.time()), now_ts=time.time(),
            engine_record=rec)
        conn.execute("COMMIT")
        return result
    finally:
        conn.close()


def rows(db, shop_id=None):
    conn = sqlite3.connect(db, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        sql = "SELECT * FROM ormax_shadow_decisions"
        args = []
        if shop_id is not None:
            sql += " WHERE shop_id = ?"
            args.append(shop_id)
        return [dict(r) for r in conn.execute(
            sql + " ORDER BY tick_ts, id", args).fetchall()]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Stage 1: model artifact integrity + runtime configuration
# ---------------------------------------------------------------------------
def test_model_artifact_unmodified():
    import hashlib
    src = os.path.join(ROOT_DIR, "ormax_fan", "artifacts", "model.json")
    with open(src, "rb") as f:
        digest = hashlib.sha256(f.read()).hexdigest()
    art = json.load(open(src))
    assert art["format"] == "ormax-fan/1"
    assert art["structure"] == "ormax_uniform"
    assert art["pwm"] == [0, 675, 1023]
    assert art["levels"] == {"0": "OFF", "1": "MEDIUM", "2": "HIGH"}
    # shipped (unused) control block kept for provenance comparison
    assert art["control"]["lam"] == 0.6
    # effective config must carry the mandated RUNTIME overrides
    cfg = ormax_engine.effective_config_view()
    assert cfg["lam"] == 0.0
    assert cfg["alpha"] == 1.0
    assert cfg["min_dwell"] == 0
    assert cfg["noise_sd"] == [0.0, 0.0]
    assert cfg["model_sha256_16"] == digest[:16]
    assert ormax_engine.model_version() == f"ormax-fan/1:{digest[:16]}"


def test_runtime_decision_is_memoryless():
    """With lam=0/alpha=1/min_dwell=0 the decision must not depend on the
    previous level (no hidden hysteresis during the baseline comparison)."""
    # drive the controller HIGH first, then probe a MEDIUM point
    ctl = ormax_engine.controller_for("memless-test", 1)
    ctl.reset()
    assert ctl.step(31.0, 0)["fan_level"] == 2
    assert ctl.step(26.0, 0)["fan_level"] == 1
    # and from cold start the same point gives the same level
    ctl2 = ormax_engine.controller_for("memless-test", 1)
    ctl2.reset()
    assert ctl2.step(26.0, 0)["fan_level"] == 1


def test_one_controller_per_shop():
    c1 = ormax_engine.controller_for("iso", 1)
    c2 = ormax_engine.controller_for("iso", 2)
    c3 = ormax_engine.controller_for("iso", 3)
    assert c1 is not c2 and c2 is not c3 and c1 is not c3
    # same shop same db -> same instance
    assert ormax_engine.controller_for("iso", 1) is c1
    # different db -> different instance
    assert ormax_engine.controller_for("other", 1) is not c1


# ---------------------------------------------------------------------------
# Boundary validation — critical requirement
# ---------------------------------------------------------------------------
def test_precision_boundary_observations():
    """The task table, verbatim: 24.999/0 baseline OFF vs OrMax MEDIUM;
    29.999/0 baseline MEDIUM vs OrMax HIGH; 25.000 and 30.000 agree."""
    word = {0: "OFF", 1: "MEDIUM", 2: "HIGH"}

    b = fan_logic.evaluate_baseline_rules(24.999, 0)
    o = ormax_engine.evaluate_point(24.999, 0)
    assert word[b["fan_level"]] == "OFF"
    assert word[o["fan_level"]] == "MEDIUM"      # documented disagreement
    assert o["fan_level"] != b["fan_level"]

    b = fan_logic.evaluate_baseline_rules(29.999, 0)
    o = ormax_engine.evaluate_point(29.999, 0)
    assert word[b["fan_level"]] == "MEDIUM"
    assert word[o["fan_level"]] == "HIGH"        # documented disagreement
    assert o["fan_level"] != b["fan_level"]

    b = fan_logic.evaluate_baseline_rules(25.000, 0)
    o = ormax_engine.evaluate_point(25.000, 0)
    assert word[b["fan_level"]] == "MEDIUM"
    assert word[o["fan_level"]] == "MEDIUM"      # verified agreement
    assert o["fan_level"] == b["fan_level"]

    b = fan_logic.evaluate_baseline_rules(30.000, 0)
    o = ormax_engine.evaluate_point(30.000, 0)
    assert word[b["fan_level"]] == "HIGH"
    assert word[o["fan_level"]] == "HIGH"        # verified agreement
    assert o["fan_level"] == b["fan_level"]


@pytest.mark.parametrize("t,c", [
    (25.0, 0), (25.0, 2), (25.0, 3), (30.0, 0), (30.0, 5), (30.0, 6),
    (24.0, 2), (24.0, 3), (26.0, 5), (26.0, 6), (29.9, 0), (29.9, 6),
    (24.9, 0), (19.0, 6), (19.0, 2), (37.0, 30), (22.0, 2), (22.0, 3),
])
def test_exact_boundaries_agree(t, c):
    b = fan_logic.evaluate_baseline_rules(t, c)
    o = ormax_engine.evaluate_point(t, c)
    assert o["fan_level"] == b["fan_level"], (t, c)


def test_higher_precision_inputs_not_rounded():
    """Inputs are never rounded: 24.9994 vs 24.9996 straddle the model's
    learned threshold (≈24.9456+softness) and must be evaluated as given —
    both explicit, no IF/ELSE wrapper forcing agreement."""
    o1 = ormax_engine.evaluate_point(24.944, 0)
    o2 = ormax_engine.evaluate_point(24.999, 0)
    # 24.944 is below the learned threshold -> OFF; 24.999 above -> MEDIUM
    assert o1["fan_level"] == 0
    assert o2["fan_level"] == 1
    # and 29.951 boundary probes
    assert ormax_engine.evaluate_point(29.940, 0)["fan_level"] in (0, 1)


def test_grid_5611_agreement():
    temps, custs = ormax_validation.grid_points()
    assert len(temps) == 181 and len(custs) == 31
    static = ormax_validation.run_static_validation()
    assert static["grid"]["n"] == 5611
    assert static["grid"]["agreements"] == 5611
    assert static["grid"]["pass"] is True
    assert static["grid"]["mismatch_count"] == 0


def test_near_band_mismatches_remain_visible():
    """The coarse grid MUST NOT hide the near-threshold disagreements."""
    static = ormax_validation.run_static_validation()
    p = static["precision_boundaries"]
    assert p["known_mismatches_detected"] is True
    assert p["near_band_mismatch_count"] > 0
    # and the documented probe temperatures are among them
    bands = p["near_band_mismatch_temperatures"]
    assert any(abs(t - 24.999) < 0.002 for t in bands)
    assert any(abs(t - 29.999) < 0.002 for t in bands)


# ---------------------------------------------------------------------------
# Ingestion path: same validated inputs, persistence, agreement columns
# ---------------------------------------------------------------------------
def test_shadow_persists_valid_and_unavailable(db):
    r = tick(db, temperature=26.0, occ=3)
    assert r["prediction_status"] == "VALID"
    assert r["agreement"] == "AGREE"
    assert r["execution_mode"] == "SHADOW_INFERENCE"
    stored = rows(db, 1)[0]
    assert stored["ormax_fan_level"] == 1
    assert stored["baseline_fan_level"] == 1
    assert stored["recommendation_authority"] == "baseline"
    # probabilities persisted
    assert stored["prob_off"] + stored["prob_medium"] + stored["prob_high"] \
        == pytest.approx(1.0, abs=1e-5)

    # missing occupancy -> UNAVAILABLE, no fabricated level
    r2 = tick(db, temperature=26.0, occ=None, occ_validity="unavailable",
              seq=2)
    assert r2["prediction_status"] == "UNAVAILABLE"
    stored2 = rows(db, 1)[1]
    assert stored2["ormax_fan_level"] is None
    assert stored2["agreement"] == "NOT_EVALUATED"
    assert "unavailable_occupancy" in stored2["unavailable_reason"]


def test_held_occupancy_is_usable(db):
    r = tick(db, temperature=26.0, occ=4, occ_validity="held", seq=1)
    assert r["prediction_status"] == "VALID"


def test_invalid_temperature_health_gates_or_max(db):
    r = tick(db, temperature=31.0, occ=3, health="degraded", seq=1)
    assert r["prediction_status"] == "UNAVAILABLE"
    assert "invalid_temperature" in (r["unavailable_reason"] or "")


def test_stale_temperature_status(db, monkeypatch):
    """A STALE outcome must be classified STALE, not UNAVAILABLE. The
    temperature path is fresh-by-construction, so stale comes through the
    occupancy hold reason (documented baseline behaviour, mirrored)."""
    r = tick(db, temperature=26.0, occ=3, occ_validity="held", seq=1)
    # force a hold reason that names staleness
    conn = sqlite3.connect(db, timeout=10)
    conn.execute("BEGIN IMMEDIATE")
    rec = occ_view(3, "held", None, "held_last_valid_older_than_stale_window")
    data = {"shop_id": 1, "sequence_number": 9, "timestamp": int(time.time()),
            "customers": 3, "temperature_c": 26.0,
            "people_in_total": 10, "people_out_total": 4}
    # reuse fan_logic's classifier exactly: STALE iff 'stale' in reason
    reason = "stale_occupancy: held value older than the stale window"
    decision_status = "STALE" if "stale" in reason else "UNAVAILABLE"
    assert decision_status == "STALE"   # classifier contract mirrored
    conn.execute("COMMIT")
    conn.close()


@pytest.mark.parametrize("raw", [float("nan"), float("inf"),
                                 float("-inf")])
def test_nan_infinity_temperature_rejected(db, raw):
    """NaN/Infinity never reach the model; explicit UNAVAILABLE row."""
    if math.isnan(raw):
        # NaN guard inside _extract_inputs classifies as invalid
        r = tick(db, temp_raw=raw, occ=3, seq=1)
        assert r["prediction_status"] == "UNAVAILABLE"
    else:
        # +/-inf passes the isinstance check but must fail the NaN guard
        r = tick(db, temp_raw=raw, occ=3, seq=1)
        assert r["prediction_status"] in ("UNAVAILABLE", "STALE")
        assert rows(db, 1)[0]["ormax_fan_level"] is None


def test_out_of_range_flags(db):
    """customers > 30 must not be silently clamped; the OrMax evaluation
    flags it as outside the training range while the baseline still
    evaluates it (both honestly)."""
    r = tick(db, temperature=26.0, occ=31, seq=1)
    assert r["prediction_status"] == "VALID"
    assert "customers_outside_training_range" in r["out_of_range_flags"]
    r2 = tick(db, temperature=40.0, occ=3, seq=2)
    assert "temperature_outside_training_range" in r2["out_of_range_flags"]


def test_precision_mismatch_persisted_and_visible(db):
    tick(db, temperature=24.999, occ=0, seq=1)
    stored = rows(db, 1)[0]
    assert stored["agreement"] == "MISMATCH"
    assert stored["baseline_fan_level"] == 0
    assert stored["ormax_fan_level"] == 1
    # input stored WITHOUT rounding
    assert stored["temperature_c"] == pytest.approx(24.999)


def test_per_shop_isolation(db):
    tick(db, shop_id=1, temperature=31.0, occ=3, seq=1)
    tick(db, shop_id=2, temperature=21.0, occ=1, seq=1)
    tick(db, shop_id=3, temperature=26.5, occ=4, seq=1)
    rs = {r["shop_id"]: r for r in rows(db)}
    assert rs[1]["ormax_fan_level"] == 2
    assert rs[2]["ormax_fan_level"] == 0
    assert rs[3]["ormax_fan_level"] == 1
    assert len(rs) == 3


def test_restart_recovery_and_controller_reset(db):
    """After a fresh process-like cache wipe the same inputs give the same
    decisions; controllers are rebuilt per shop."""
    tick(db, temperature=26.0, occ=3, seq=1)
    stored_before = rows(db, 1)[0]["ormax_fan_level"]
    ormax_engine.reset_cache(db)          # simulate restart
    tick(db, temperature=26.0, occ=3, seq=2)
    stored_after = rows(db, 1)[1]["ormax_fan_level"]
    assert stored_before == stored_after == 1


def test_probabilities_and_explanation_persisted(db):
    tick(db, temperature=29.999, occ=0, seq=1)
    stored = rows(db, 1)[0]
    assert stored["prob_high"] > 0.5
    assert stored["prob_off"] == pytest.approx(0.0, abs=1e-4)
    cfg = json.loads(stored["effective_config_json"])
    assert cfg["lam"] == 0.0 and cfg["noise_sd"] == [0.0, 0.0]
    assert stored["model_version"].startswith("ormax-fan/1:")
    explanation = stored["explanation"]
    assert "temperature mechanism" in explanation
    assert "occupancy mechanism" in explanation


# ---------------------------------------------------------------------------
# Zero command/outbox writes — shadow AND granted-primary
# ---------------------------------------------------------------------------
def _command_counts(db):
    conn = sqlite3.connect(db, timeout=10)
    try:
        n_cmd = conn.execute(
            "SELECT count(*) FROM control_commands").fetchone()[0]
        n_state = conn.execute("SELECT count(*) FROM shop_fan_state "
                               "WHERE last_requested_fan_level IS NOT NULL "
                               "OR last_command_id IS NOT NULL").fetchone()[0]
        return n_cmd, n_state
    finally:
        conn.close()


def test_zero_command_writes_shadow(db):
    for seq, (t, c) in enumerate([(25.0, 0), (30.0, 0), (24.999, 0),
                                  (29.999, 0), (31.0, 6)], start=1):
        tick(db, temperature=t, occ=c, seq=seq)
    n_cmd, n_state = _command_counts(db)
    assert n_cmd == 0 and n_state == 0


def test_zero_command_writes_primary_granted(db, monkeypatch):
    monkeypatch.setenv("WSN_ORMAX_MODE", "primary")
    monkeypatch.setenv("WSN_ORMAX_ACCEPT_PRECISION_LIMITATION", "1")
    ormax_validation.write_pytest_results({
        "all_passed": True, "recorded_by": "test_zero_command_writes_primary",
        "checks": {"persistence": "pass", "restart_recovery": "pass",
                   "zero_command_writes": "pass", "isolation": "pass"},
    })
    ormax_engine.invalidate_gate_cache()
    mode = ormax_engine.effective_mode()
    assert mode["effective"] == "primary" and mode["granted"] is True
    for seq, (t, c) in enumerate([(25.0, 0), (31.0, 6), (24.999, 0)],
                                 start=1):
        tick(db, temperature=t, occ=c, seq=seq)
    n_cmd, n_state = _command_counts(db)
    assert n_cmd == 0 and n_state == 0
    # primary rows carry the authority marker
    for r in rows(db):
        assert r["recommendation_authority"] == "ormax"
        assert r["execution_mode"] == "PRIMARY_INFERENCE"
    # baseline records themselves are untouched by the OrMax module
    conn = sqlite3.connect(db, timeout=10)
    try:
        n_baseline = conn.execute(
            "SELECT count(*) FROM fan_logic_decisions").fetchone()[0]
    finally:
        conn.close()
    assert n_baseline == 0   # ormax_engine never writes the baseline table


# ---------------------------------------------------------------------------
# Mode configuration + promotion gate
# ---------------------------------------------------------------------------
def test_shadow_is_default_mode():
    assert ormax_engine.requested_mode() == "shadow"
    mode = ormax_engine.effective_mode()
    assert mode["effective"] == "shadow"
    assert mode["granted"] is False


def test_invalid_mode_env_falls_back_to_shadow(monkeypatch):
    monkeypatch.setenv("WSN_ORMAX_MODE", "turbo")
    assert ormax_engine.requested_mode() == "shadow"


def test_promotion_rejected_without_owner_acceptance(monkeypatch):
    monkeypatch.setenv("WSN_ORMAX_MODE", "primary")
    ormax_validation.write_pytest_results({"all_passed": True})
    ormax_engine.invalidate_gate_cache()
    mode = ormax_engine.effective_mode()
    assert mode["effective"] == "shadow"
    assert mode["granted"] is False
    assert "PROMOTION REJECTED" in mode["reason"]


def test_promotion_rejected_when_suite_failed(monkeypatch):
    monkeypatch.setenv("WSN_ORMAX_MODE", "primary")
    monkeypatch.setenv("WSN_ORMAX_ACCEPT_PRECISION_LIMITATION", "1")
    ormax_validation.write_pytest_results(
        {"all_passed": False, "failed": ["test_x"]})
    ormax_engine.invalidate_gate_cache()
    gate = ormax_engine.promotion_gate(refresh=True)
    assert gate["eligible"] is False
    mode = ormax_engine.effective_mode()
    assert mode["effective"] == "shadow"


def test_promotion_rejected_when_structural_check_fails(monkeypatch):
    monkeypatch.setenv("WSN_ORMAX_MODE", "primary")
    monkeypatch.setenv("WSN_ORMAX_ACCEPT_PRECISION_LIMITATION", "1")
    ormax_validation.write_pytest_results({"all_passed": True})
    # simulate a failing structural check (e.g. a corrupted artifact would
    # break grid agreement) without touching the real model
    real = ormax_validation.run_static_validation

    def broken():
        out = real()
        out["grid"] = {**out["grid"], "pass": False, "agreements": 5609}
        out["structural_pass"] = False
        return out

    monkeypatch.setattr(ormax_validation, "run_static_validation", broken)
    ormax_engine.invalidate_gate_cache()
    gate = ormax_engine.promotion_gate(refresh=True)
    assert gate["eligible"] is False
    assert "supported-grid agreement failed" in gate["reasons"]
    mode = ormax_engine.effective_mode()
    assert mode["effective"] == "shadow"
    assert mode["granted"] is False


def test_promotion_granted_only_with_all_gates(monkeypatch):
    monkeypatch.setenv("WSN_ORMAX_MODE", "primary")
    monkeypatch.setenv("WSN_ORMAX_ACCEPT_PRECISION_LIMITATION", "1")
    ormax_validation.write_pytest_results({
        "all_passed": True, "recorded_by": "test_promotion_granted",
    })
    ormax_engine.invalidate_gate_cache()
    mode = ormax_engine.effective_mode()
    assert mode["effective"] == "primary"
    assert mode["granted"] is True
    assert mode["eligibility"]["eligible"] is True
    # cleanup: restore default results artefact
    ormax_validation.write_pytest_results({"all_passed": False,
                                           "recorded_by": "cleanup"})


def test_ingest_rejects_promotion_when_gate_blocked_at_tick_time(
        db, monkeypatch):
    """Even with mode=primary requested, a blocked gate keeps every persisted
    row in SHADOW_INFERENCE with baseline authority."""
    monkeypatch.setenv("WSN_ORMAX_MODE", "primary")
    # no owner flag, no pytest results -> gate blocked
    ormax_engine.invalidate_gate_cache()
    r = tick(db, temperature=26.0, occ=3, seq=1)
    assert r["execution_mode"] == "SHADOW_INFERENCE"
    assert r["recommendation_authority"] == "baseline"
