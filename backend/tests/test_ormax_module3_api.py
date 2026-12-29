"""test_ormax_module3_api.py — REST API integration tests for the OrMax
Shadow Engine and Module 3 (Hardware-Aware Power & Energy) endpoints.

Uses the shared client fixture (isolated per-test SQLite database) and the
REAL ingestion path (processing.ingest_reading) so the API responses reflect
committed rows only.
"""

import os
import sqlite3
import sys
import time

import pytest

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT_DIR = os.path.dirname(BACKEND_DIR)
sys.path.insert(0, BACKEND_DIR)
sys.path.insert(0, ROOT_DIR)

import ormax_engine  # noqa: E402
import ormax_validation  # noqa: E402
from processing import ingest_reading  # noqa: E402


@pytest.fixture(autouse=True)
def _env_clean(monkeypatch):
    monkeypatch.delenv("WSN_ORMAX_MODE", raising=False)
    monkeypatch.delenv("WSN_ORMAX_ACCEPT_PRECISION_LIMITATION", raising=False)
    ormax_engine.invalidate_gate_cache()
    yield


@pytest.fixture()
def fed(client):
    """A client whose database already contains a few ingested readings for
    all three shops (through the REAL ingestion path)."""
    import database
    now = int(time.time())
    seqs = {1: 0, 2: 0, 3: 0}
    for sid, temp, cust, cur in (
            (1, 26.0, 3, 0.12), (2, 31.0, 7, 0.20), (3, 22.5, 1, 0.11),
            (1, 24.999, 2, 0.13), (2, 29.999, 2, 0.21)):
        seqs[sid] += 1
        body, status = ingest_reading({
            "shop_id": sid, "sequence_number": seqs[sid],
            "timestamp": now - 600 + seqs[sid] * 20,
            "customers": cust, "current_a": cur, "power_w": cur * 5.0,
            "temperature_c": temp, "humidity_pct": 45.0,
            "mq135_raw_adc": 300 if sid == 1 else None, "fan_level": 1,
            "people_in_total": 10, "people_out_total": 4,
        }, now - 600 + seqs[sid] * 20)
        assert status in (200, 201)
    yield client


# ---------------------------------------------------------------------------
# OrMax endpoints
# ---------------------------------------------------------------------------
def test_ormax_overview_shape(fed):
    r = fed.get("/api/ormax/overview")
    assert r.status_code == 200
    body = r.get_json()
    assert body["mode"]["requested"] == "shadow"
    assert body["mode"]["effective"] == "shadow"
    assert body["promotion_gate"]["eligible"] is False
    assert body["config"]["artifact_modified"] is False
    assert "command outbox writes" in body["config"]["never_does"]
    assert len(body["shops"]) == 3
    assert body["agreement_summary"]["valid_evaluations"] >= 3


def test_ormax_status_reports_gate_and_cautions(fed):
    r = fed.get("/api/ormax/status")
    assert r.status_code == 200
    body = r.get_json()
    gate = body["promotion_gate"]
    assert gate["eligible"] is False
    assert any("precision-boundary" in x for x in gate["reasons"])
    notes = " ".join(body["notes"])
    assert "5611/5611" in notes
    assert "NOT proof" in notes
    assert "generated threshold-based labels" in notes


def test_ormax_shop_view(fed):
    r = fed.get("/api/ormax/shops/1")
    assert r.status_code == 200
    body = r.get_json()
    d = body["latest_decision"]
    assert d is not None
    assert d["prediction_status"] in ("VALID", "UNAVAILABLE", "STALE")
    assert d["execution_mode"] == "SHADOW_INFERENCE"
    assert d["recommendation_authority"] == "baseline"
    assert "SHADOW inference" in body["disclaimer"]
    if d["prediction_status"] == "VALID":
        probs = d["probabilities"]
        assert abs(sum(probs.values()) - 1.0) < 1e-4


def test_ormax_history_filters_and_pagination(fed):
    r = fed.get("/api/ormax/shops/2/history?limit=1&offset=0")
    assert r.status_code == 200
    body = r.get_json()
    assert body["limit"] == 1
    assert len(body["decisions"]) <= 1
    assert body["total"] >= 2
    assert body["note"] == "OrMax rows are inference records — never commands"
    # agreement filter (the fed rows include two known precision mismatches)
    r2 = fed.get("/api/ormax/shops/2/history?agreement=MISMATCH")
    assert r2.status_code == 200
    for d in r2.get_json()["decisions"]:
        assert d["agreement"] == "MISMATCH"
    r3 = fed.get("/api/ormax/shops/2/history?agreement=BOGUS")
    assert r3.status_code == 422


def test_ormax_shop_validation(fed):
    assert fed.get("/api/ormax/shops/4").status_code == 422
    assert fed.get("/api/ormax/shops/abc").status_code == 404  # route int


def test_ormax_mismatch_persisted_for_precision_cases(fed):
    """The fed rows contain 24.999 °C (shop 1) and 29.999 °C (shop 2):
    both must be persisted as visible MISMATCH rows."""
    import database
    conn = sqlite3.connect(database.DATABASE)
    conn.row_factory = sqlite3.Row
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM ormax_shadow_decisions WHERE "
            "agreement = 'MISMATCH'").fetchall()]
    finally:
        conn.close()
    assert len(rows) >= 2
    temps = {(r["shop_id"], round(r["temperature_c"], 3)): r for r in rows}
    assert (1, 24.999) in temps and temps[(1, 24.999)]["ormax_fan_level"] == 1
    assert temps[(1, 24.999)]["baseline_fan_level"] == 0
    assert (2, 29.999) in temps and temps[(2, 29.999)]["ormax_fan_level"] == 2
    assert temps[(2, 29.999)]["baseline_fan_level"] == 1


# ---------------------------------------------------------------------------
# Module 3 endpoints
# ---------------------------------------------------------------------------
def test_power_overview_hardware_mapping(fed):
    r = fed.get("/api/power-intelligence/overview")
    assert r.status_code == 200
    body = r.get_json()
    assert body["no_ai"] is True
    assert body["never_issues_commands"] is True
    shops = {s["shop_id"]: s for s in body["shops"]}
    assert shops[1]["hardware"]["fan_type"] == "small"
    assert shops[1]["hardware"]["mq135"] is True
    assert shops[2]["hardware"]["fan_type"] == "large"
    assert shops[2]["hardware"]["i_max_a"] == 0.23
    assert shops[3]["hardware"]["fan_type"] == "small"
    assert shops[3]["hardware"]["i_max_a"] == 0.15
    legend = body["provenance_legend"]
    assert "specification" in legend and "measured" in legend
    # calibration starts NOT_CALIBRATED (nothing invented)
    for s in body["shops"]:
        for row in s["calibration"]:
            assert row["status"] in ("CALIBRATED", "NOT_CALIBRATED")


def test_power_shop_view_and_daily(fed):
    r = fed.get("/api/power-intelligence/shops/2")
    assert r.status_code == 200
    body = r.get_json()
    assert body["hardware"]["fan_label"] == "Large fan"
    assert body["latest_measurement"] is not None
    assert body["latest_measurement"]["power_w"] is not None
    r2 = fed.get("/api/power-intelligence/energy/daily?shop_id=2")
    assert r2.status_code == 200
    daily = r2.get_json()["daily"]
    assert len(daily) >= 1
    assert daily[0]["wh_total"] >= 0.0
    assert "gaps are excluded" in r2.get_json()["note"]


def test_power_events_endpoint(fed):
    r = fed.get("/api/power-intelligence/events?status=ACTIVE")
    assert r.status_code == 200
    body = r.get_json()
    for ev in body["events"]:
        assert ev["status"] == "ACTIVE"
        assert ev["kind"] in ("HIGH_CURRENT_ANOMALY", "LOW_CURRENT_ANOMALY",
                              "UNEXPECTED_CURRENT_WHILE_OFF",
                              "POSSIBLE_FAN_EXECUTION_MISMATCH")
    assert fed.get("/api/power-intelligence/events?status=X"
                   ).status_code == 422
    assert fed.get("/api/power-intelligence/shops/9").status_code == 422


# ---------------------------------------------------------------------------
# Cross-cutting guarantees
# ---------------------------------------------------------------------------
def test_no_commands_written_by_either_module(fed):
    import database
    conn = sqlite3.connect(database.DATABASE)
    try:
        assert conn.execute("SELECT count(*) FROM control_commands"
                            ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT count(*) FROM shop_fan_state WHERE "
            "last_requested_fan_level IS NOT NULL OR last_command_id IS "
            "NOT NULL").fetchone()[0] == 0
    finally:
        conn.close()


def test_existing_contracts_unaffected(fed):
    """The additive endpoints must not disturb the existing contracts."""
    assert fed.get("/api/dashboard/summary?shop_id=1").status_code == 200
    assert fed.get("/api/fan-logic/overview").status_code == 200
    assert fed.get("/api/occupancy-analytics/overview").status_code == 200
    assert fed.get("/api/smart-logic/state/1").status_code == 200
    # the baseline fan logic card still works with the SAME data
    r = fed.get("/api/fan-logic/shops/1")
    body = r.get_json()
    assert body["latest_decision"] is not None
    assert body["config"]["rules"][0]["fan_level"] == 2   # HIGH PWM row


def test_smart_logic_record_embeds_hw_section(fed):
    import database
    conn = sqlite3.connect(database.DATABASE)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT payload_json FROM smart_logic_decisions "
            "ORDER BY tick_ts DESC LIMIT 1").fetchone()
    finally:
        conn.close()
    import json
    rec = json.loads(row["payload_json"])
    hw = rec.get("hw_power") or {}
    assert hw, "engine record must embed the Module 3 hw_power section"
    assert hw["no_ai"] is True
    assert hw["never_issues_commands"] is True
    assert hw["shop_hardware"]["fan_type"] in ("small", "large")
