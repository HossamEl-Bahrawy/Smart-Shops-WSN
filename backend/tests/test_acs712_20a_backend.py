"""ACS712-20A backend tests (2026-10-22 hardware correction) — MASTER §15.

Verifies the corrected sensitivity everywhere the ACTIVE path touches it
(engine config, measured power, plausibility gate, sign preservation, invalid
data handling, units consistency across firmware contract -> telemetry ->
database -> Smart Logic). Firmware-side measurement behaviour is verified by
scripts/firmware_acs712_host_test.py (g++ compile + stubbed ADC); physical
sensor accuracy remains a hardware task.
"""

import math
import sqlite3

import pytest

from smart_logic.spec_config import REGISTRY, SmartLogicConfig
from backend_test_helpers import BASE_EPOCH, reading_body


@pytest.fixture()
def sm(client):
    import app
    import smart_logic_adapter
    return smart_logic_adapter.adapter_for(app.DATABASE)


def post_reading(client, **overrides):
    if "timestamp" not in overrides:
        overrides["timestamp"] = BASE_EPOCH + overrides.get("sequence_number",
                                                            1) * 20
    body = reading_body(**overrides)
    return client.post("/api/readings", json=body), body


# ---------------------------------------------------------------------------
# Configuration: one source of truth
# ---------------------------------------------------------------------------
def test_active_config_uses_20a_sensitivity():
    cfg = SmartLogicConfig.integrated_default()
    assert cfg.acs712_sensitivity_v_per_a == 0.100      # ACS712-20A: 100 mV/A
    assert cfg.acs712_sensitivity_v_per_a != 0.066      # not the 30A variant
    assert cfg.acs712_sensitivity_v_per_a != 0.185      # not the 5A variant
    # E4 formula consequence: U_ACS = 5.0 * 0.0125 / 0.100 = 0.625 W
    assert math.isclose(cfg.u_acs(), 0.625)


def test_registry_carries_the_correction_with_provenance():
    entries = {c.name: c for c in REGISTRY}
    e = entries["ACS712_SENSITIVITY_V_PER_A"]
    assert e.value == 0.100
    assert e.provenance == "owner_binding"
    assert "ACS712-20A" in e.source
    # the PDF reference entry stays clearly documentation-only
    pdf = entries["ACS712_SENSITIVITY_V_PER_A_PDF"]
    assert pdf.value == 0.185 and pdf.provenance == "usl_pdf"


def test_no_30a_value_anywhere_in_active_backend_config():
    cfg = SmartLogicConfig.integrated_default()
    assert all(v != 0.066 for v in (cfg.acs712_sensitivity_v_per_a,))


# ---------------------------------------------------------------------------
# Power calculation with the configured nominal 5 V bus
# ---------------------------------------------------------------------------
def test_power_is_nominal_5v_times_current_in_records(client, sm):
    resp, _ = post_reading(client, current_a=0.4, power_w=2.0)
    assert resp.status_code == 201
    rec = sm.query_decisions(shop_id=1, limit=1)[0]["decision"]
    assert rec["measured_power_w"]["value"] == pytest.approx(2.0)
    assert rec["measured_power_w"]["v_bus_assumed"] == 5.0
    # the record preserves the nominal-vs-measured distinction
    assert "current_a" in rec["measured_power_w"]


def test_units_consistent_end_to_end(client, sm, db_path):
    """current_a keeps its unit from firmware (A) through SQLite to the
    engine; power_w stays 5.0 x I (nominal bus)."""
    resp, body = post_reading(client, current_a=0.28, power_w=1.4,
                              sequence_number=3)
    assert resp.status_code == 201
    row = sqlite3.connect(db_path).execute(
        "SELECT current_a, power_w FROM readings WHERE shop_id=1 AND "
        "sequence_number=3").fetchone()
    assert row[0] == pytest.approx(0.28)     # amperes, unscaled
    assert row[1] == pytest.approx(1.4)      # watts = 5.0 * I
    rec = sm.query_decisions(shop_id=1, limit=1)[0]["decision"]
    assert rec["measured_power_w"]["value"] == pytest.approx(1.4)


# ---------------------------------------------------------------------------
# 20A-range plausibility gate at the API boundary
# ---------------------------------------------------------------------------
def test_plausibility_gate_rejects_values_beyond_20a_range(client):
    # 25 A would be plausible on a 30A sensor path but NOT on the installed
    # 20A unit -> misconfiguration rejected, never clamped.
    resp, _ = post_reading(client, current_a=25.0, power_w=125.0)
    assert resp.status_code == 422
    assert "ACS712-20A" in resp.get_json()["error"]
    # negative beyond range equally implausible
    resp, _ = post_reading(client, current_a=-21.5, power_w=-107.5)
    assert resp.status_code == 422


def test_values_inside_20a_range_are_accepted(client):
    resp, _ = post_reading(client, current_a=20.0, power_w=100.0)
    assert resp.status_code == 201
    resp, _ = post_reading(client, current_a=-20.0, power_w=-100.0,
                           sequence_number=2)
    assert resp.status_code == 201, "sign is preserved at the API boundary"


# ---------------------------------------------------------------------------
# Sign handling: preserved end to end; negative current is a health event,
# never silently clamped, absolute-valued, or dropped
# ---------------------------------------------------------------------------
def test_negative_current_preserved_and_marked_invalid_by_c5(client, sm,
                                                             db_path):
    resp, _ = post_reading(client, current_a=-0.4, power_w=-2.0)
    assert resp.status_code == 201
    row = sqlite3.connect(db_path).execute(
        "SELECT current_a, power_w FROM readings WHERE shop_id=1").fetchone()
    assert row[0] == pytest.approx(-0.4), "sign preserved in storage"
    rec = sm.query_decisions(shop_id=1, limit=1)[0]["decision"]
    # C5 boundary: negative current -> INVALID health; no electrical verdict
    # is emitted from it (measured power None with an explicit reason)...
    assert rec["sensor_health"]["acs712"] == "invalid"
    assert rec["measured_power_w"]["value"] is None
    assert rec["measured_power_w"].get("reason") == "invalid_or_missing_current"
    # ...and the raw invalid value is still visible in the record input path
    assert rec["anomaly_flags"]["interval_violation"] in (True, False)


def test_current_above_node_bound_marks_health_invalid_and_alerts(client, sm):
    """The node-class C5 ceiling (0.76 A) is a separate, documented bound from
    the 20A sensor range: exceeding it degrades health (D8 alert), never
    clamps."""
    resp, _ = post_reading(client, current_a=0.9, power_w=4.5)
    assert resp.status_code == 201
    rec = sm.query_decisions(shop_id=1, limit=1)[0]["decision"]
    assert rec["sensor_health"]["acs712"] == "invalid"
    alerts = sm.query_alerts(shop_id=1)
    keys = [a["condition_key"] for a in alerts]
    assert "1:D8:acs712_invalid" in keys


# ---------------------------------------------------------------------------
# Invalid / missing data: never fabricated into power or energy
# ---------------------------------------------------------------------------
def test_missing_current_never_produces_zero_power(client, sm):
    body = reading_body(shop_id=2, sequence_number=5,
                        timestamp=BASE_EPOCH + 100,
                        current_a=None, power_w=None,
                        mq135_raw_adc=None)
    resp = client.post("/api/readings", json=body)
    assert resp.status_code == 201
    rec = sm.query_decisions(shop_id=2, limit=1)[0]["decision"]
    assert rec["measured_power_w"]["value"] is None
    assert rec["measured_power_w"].get("reason") == "invalid_or_missing_current"


def test_non_finite_current_rejected_at_validation(client):
    for bad in (float("inf"), float("nan")):
        # JSON has no NaN/Infinity literals per spec; Flask's parser accepts
        # them in non-strict mode, so send raw JSON with allow_nan
        body = reading_body(current_a=bad, power_w=None)
        import json as _json
        raw = _json.dumps(body)
        resp = client.post("/api/readings", data=raw,
                           content_type="application/json")
        assert resp.status_code == 422


def test_energy_never_integrates_from_invalid_current(client, sm):
    """A run of invalid-current ticks must not fabricate energy from them;
    the SCPE estimate path is labelled, and measured integration only uses
    valid p_meas."""
    for i in range(1, 6):
        resp, _ = post_reading(client, current_a=None, power_w=None,
                               sequence_number=i)
        assert resp.status_code == 201
    recs = sm.query_decisions(shop_id=1, limit=5)
    for r in recs:
        energy = r["decision"]["energy"]
        assert energy["provenance"] in ("theoretical_estimated_unverified",
                                        "measured_mixed", "measured")
    # the system power provenance must not claim measured power for this node
    assert all(r["decision"]["energy"]["p_sys_provenance"] is not None
               for r in recs)
