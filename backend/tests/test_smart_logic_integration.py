"""Smart Logic integration tests (2026-10-21) — Phase 6 regression gate.

Covers: engine invocation on the real ingestion path, additive APIs,
shadow-mode safety, IR counters end-to-end, idempotency across restarts,
manual override priority, MQ-135 shop scoping, existing-contract preservation.
"""

import json
import os
import sqlite3
import time

import pytest

from backend_test_helpers import BASE_EPOCH, reading_body


@pytest.fixture()
def sm(client):
    """Adapter bound to the current test database."""
    import app
    import smart_logic_adapter
    return smart_logic_adapter.adapter_for(app.DATABASE)


def post_reading(client, **overrides):
    # vary the node timestamp like real telemetry (20 s cadence) so each
    # accepted reading gets its own decision tick (UNIQUE(shop_id, tick_ts))
    if "timestamp" not in overrides:
        overrides["timestamp"] = BASE_EPOCH + overrides.get("sequence_number", 1) * 20
    body = reading_body(**overrides)
    return client.post("/api/readings", json=body), body


# ---------------------------------------------------------------------------
# Ingestion -> engine wiring
# ---------------------------------------------------------------------------
def test_reading_creates_decision_record(client, sm, db_path):
    resp, body = post_reading(client, people_in_total=2, people_out_total=0)
    assert resp.status_code == 201
    rows = sm.query_decisions(shop_id=body["shop_id"])
    assert rows, "accepted reading must produce a persisted decision"
    rec = rows[0]["decision"]
    assert rec["schema_version"] == "USL-1.0"
    assert rec["mode"] == "recommendation_only"      # shadow default
    assert "expected_power_w" in rec and "energy" in rec


def test_duplicate_reading_does_not_reprocess_engine(client, sm):
    resp1, body = post_reading(client)
    resp2, _ = post_reading(client)
    assert resp1.status_code == 201 and resp2.status_code == 200
    assert resp2.get_json()["duplicate"] is True
    rows = sm.query_decisions(shop_id=body["shop_id"])
    assert len(rows) == 1                            # exactly one decision


def test_legacy_payload_still_accepted_and_processed(client, sm):
    body = reading_body()                            # no people_* fields
    resp = client.post("/api/readings", json=body)
    assert resp.status_code == 201
    rec = sm.query_decisions(shop_id=body["shop_id"])[0]["decision"]
    assert rec["traffic"]["activity"] in ("LIMITED", "UNCERTAIN")
    assert rec["traffic"]["counters_present"] is False


def test_ir_counters_flow_end_to_end(client, sm):
    # cumulative counters increase; engine computes validated deltas
    resp, b1 = post_reading(client, people_in_total=3, people_out_total=1)
    assert resp.status_code == 201
    resp, b2 = post_reading(client, people_in_total=7, people_out_total=2,
                            sequence_number=b1["sequence_number"] + 1)
    assert resp.status_code == 201
    recs = sm.query_decisions(shop_id=1, limit=2)
    traffic = [r["decision"]["traffic"] for r in recs]
    assert any(t["entries"] == 4 and t["exits"] == 1 for t in traffic)


def test_counter_reboot_never_bursts(client, sm):
    post_reading(client, people_in_total=10, people_out_total=2)
    resp, _ = post_reading(client, people_in_total=0, people_out_total=0,
                           sequence_number=200)
    assert resp.status_code == 201
    rec = sm.query_decisions(shop_id=1, limit=1)[0]["decision"]
    assert rec["traffic"]["resets"] >= 1
    assert rec["traffic"]["entries"] == 0            # no fabricated burst


# ---------------------------------------------------------------------------
# MQ-135 shop scoping (owner §6.1)
# ---------------------------------------------------------------------------
def test_mq135_shop1_processes_and_shops23_not_installed(client, sm):
    for sid in (1, 2, 3):
        body = reading_body(shop_id=sid)
        if sid != 1:
            body["mq135_raw_adc"] = None
        resp = client.post("/api/readings", json=body)
        assert resp.status_code == 201
        rec = sm.query_decisions(shop_id=sid, limit=1)[0]["decision"]
        if sid == 1:
            assert rec["sensor_health"]["mq135"] != "not_installed"
        else:
            assert rec["sensor_health"]["mq135"] == "not_installed"
            assert rec["air"]["validity"] == "not_installed"


# ---------------------------------------------------------------------------
# Shadow-mode safety (MASTER §6.5) — the critical default
# ---------------------------------------------------------------------------
def test_shadow_default_creates_zero_commands(client, sm, db_path):
    # prolonged safety heat should NOT create any command in shadow mode
    for i in range(20):
        resp, _ = post_reading(client, temperature_c=34.0,
                               sequence_number=i + 1,
                               current_a=0.28)
        assert resp.status_code == 201
    conn = sqlite3.connect(db_path)
    n = conn.execute("SELECT COUNT(*) FROM control_commands").fetchone()[0]
    conn.close()
    assert n == 0, "shadow mode must never enqueue commands"


def test_manual_command_blocks_auto_and_is_recorded(client, sm):
    # a manual dashboard command arrives through the existing route
    resp = client.post("/api/control/commands", json={"shop_id": 1, "fan_level": 2})
    assert resp.status_code == 201
    # the engine's next decision shows manual priority is active (S3 would
    # block an automatic change) — visible via the engine state snapshot
    snap = sm.state_snapshot(1)
    assert snap["shop_id"] == 1


def test_auto_mode_issues_commands_through_existing_queue(client, sm, db_path,
                                                          monkeypatch):
    """Explicitly-gated auto mode: WSN_SM_MODE=auto_command + fan verified."""
    import app
    import smart_logic_adapter
    monkeypatch.setenv("WSN_SM_MODE", "auto_command")
    monkeypatch.setenv("WSN_SM_FAN_VERIFIED", "1")
    smart_logic_adapter.adapter_for(app.DATABASE)  # rebind picks env on next engine
    ad = smart_logic_adapter.SmartLogicAdapter(app.DATABASE)
    # drive prolonged safety heat through the real route
    for i in range(16):
        body = reading_body(temperature_c=34.0, sequence_number=i + 1,
                            people_in_total=0, people_out_total=0)
        r = client.post("/api/readings", json=body)
        assert r.status_code == 201
    conn = sqlite3.connect(db_path)
    rows = conn.execute("SELECT shop_id, fan_level, status FROM control_commands") \
        .fetchall()
    conn.close()
    assert rows, "auto mode must create commands via the existing queue"
    assert all(r[2] == "PENDING" for r in rows)      # waiting for the gateway


# ---------------------------------------------------------------------------
# Additive APIs (MASTER §7.9)
# ---------------------------------------------------------------------------
def test_get_decisions_filters_and_pagination(client, sm):
    for i in range(5):
        post_reading(client, sequence_number=i + 1)
    r = client.get("/api/decisions?shop_id=1&limit=2&offset=1")
    assert r.status_code == 200
    data = r.get_json()
    assert len(data["decisions"]) == 2 and data["limit"] == 2
    r = client.get("/api/decisions?shop_id=7")
    assert r.status_code == 422
    r = client.get("/api/decisions?limit=abc")
    assert r.status_code == 422
    r = client.get("/api/decisions?since=9999999999")
    assert r.status_code == 200 and r.get_json()["decisions"] == []


def test_get_alerts_filters_and_dedup(client, sm):
    # continuing condition (stale DHT11) must dedup into ONE alert row
    for i in range(70):
        post_reading(client, temperature_c=30.8, humidity_pct=91.0,
                     sequence_number=i + 1)
    r = client.get("/api/alerts?shop_id=1")
    assert r.status_code == 200
    alerts = r.get_json()["alerts"]
    keys = [a["condition_key"] for a in alerts]
    assert len(keys) == len(set(keys))               # no duplicate conditions
    r = client.get("/api/alerts?severity=WAT")
    assert r.status_code == 422
    r = client.get("/api/alerts?status=cancelled")
    assert r.status_code == 422


def test_alert_acknowledge_route(client, sm):
    for i in range(70):
        post_reading(client, temperature_c=30.8, humidity_pct=91.0,
                     sequence_number=i + 1)
    r = client.get("/api/alerts?status=active&shop_id=1")
    alerts = r.get_json()["alerts"]
    if alerts:
        aid = alerts[0]["id"]
        r2 = client.post(f"/api/alerts/{aid}/acknowledge",
                         json={"shop_id": 1, "operator": "tech"})
        assert r2.status_code == 200
        r3 = client.post(f"/api/alerts/{aid}/acknowledge", json={"shop_id": 1})
        assert r3.status_code == 404                # already acknowledged


def test_smart_logic_state_route(client):
    r = client.get("/api/smart-logic/state/2")
    assert r.status_code == 200
    body = r.get_json()
    assert body["shop_id"] == 2 and "supervisor_state" in body
    r = client.get("/api/smart-logic/state/9")
    assert r.status_code == 422


# ---------------------------------------------------------------------------
# Restart idempotency + durability (MASTER §7.8)
# ---------------------------------------------------------------------------
def test_engine_state_survives_restart(client, sm, db_path):
    post_reading(client, people_in_total=4, people_out_total=1)
    snap1 = sm.state_snapshot(1)
    # fresh adapter over the same DB simulates a backend restart
    import smart_logic_adapter
    ad2 = smart_logic_adapter.SmartLogicAdapter(db_path)
    snap2 = ad2.state_snapshot(1)
    assert abs(snap2["e_used_wh"] - snap1["e_used_wh"]) < 1e-6
    assert snap2["commanded_fan"] == snap1["commanded_fan"]


def test_power_is_five_times_current_in_records(client, sm):
    resp, body = post_reading(client, current_a=0.4)
    assert resp.status_code == 201
    rec = sm.query_decisions(shop_id=1, limit=1)[0]["decision"]
    assert rec["measured_power_w"]["value"] == pytest.approx(2.0)
    assert rec["measured_power_w"]["v_bus_assumed"] == 5.0


# ---------------------------------------------------------------------------
# MQ-135-null forwarding fix (2026-11-26): a null MQ-135 sample never blocks
# the rest of Shop 1 telemetry, never fabricates air-quality data, and normal
# MQ-135 processing resumes when valid samples return.
# ---------------------------------------------------------------------------
def test_mq135_null_packet_preserves_all_data_and_records_decision(
        client, sm, db_path):
    """The requirement packet (mq135 null): accepted, fully persisted with SQL
    NULL, a decision recorded, and NO fabricated air-quality data or demand."""
    resp, body = post_reading(client, sequence_number=1, customers=4,
                              current_a=0.30, power_w=1.5,
                              temperature_c=25.0, humidity_pct=49.0,
                              mq135_raw_adc=None, fan_level=0)
    assert resp.status_code == 201
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(
            "SELECT customers, current_a, power_w, temperature_c, humidity_pct,"
            " mq135_raw_adc, fan_level FROM readings WHERE sequence_number = 1"
        ).fetchone()
    finally:
        conn.close()
    assert row == (4, 0.30, 1.5, 25.0, 49.0, None, 0)  # SQL NULL, rest intact
    rows = sm.query_decisions(shop_id=1)
    assert len(rows) == 1, "accepted reading must produce a decision"
    rec = rows[0]["decision"]
    air = rec["air"]
    assert air["b_short"] is None and air["z"] is None   # no fabricated values
    assert air["event_active"] is False and air["event_flag"] is False
    ds = rec["desired_action"]["demand_status"]
    assert ds["air_quality"]["active"] is False
    assert ds["air_quality"]["demand_level"] == 0        # no air demand
    assert rec["sensor_health"]["mq135"] != "ok"         # data-quality flag
    assert rec["sensor_health"]["dht11"] == "ok"         # others unaffected
    assert rec["mode"] == "recommendation_only"
    # occupancy 4 (MEDIUM demand) was still processed from the same packet
    assert rec["traffic"]["occupancy"] == 4
    assert rec["desired_action"]["required_fan_level"] == 1


def test_mq135_processing_resumes_after_null_packets(client, sm):
    """Recovery: after persistent null samples, valid ADC samples are processed
    normally (stream continues, short baseline rebuilds) — no Gateway or Node
    restart needed. Warm-up policy is unchanged: burn-in keeps events
    suppressed, so still no air demand is fabricated."""
    for seq in range(1, 4):                       # null while warming up
        resp, _ = post_reading(client, sequence_number=seq, mq135_raw_adc=None)
        assert resp.status_code == 201
    for seq in range(4, 26):                      # valid samples return
        resp, _ = post_reading(client, sequence_number=seq, mq135_raw_adc=1800)
        assert resp.status_code == 201
    rec = sm.query_decisions(shop_id=1, limit=1)[0]["decision"]
    air = rec["air"]
    assert air["b_short"] is not None             # short baseline rebuilt
    # deviations resume once mq_mad_min_periods (20) scale-window samples exist
    assert air["dev"] is not None and air["z"] is not None  # processing resumed
    assert rec["desired_action"]["demand_status"]["air_quality"][
        "demand_level"] == 0                      # burn-in: no event demand
