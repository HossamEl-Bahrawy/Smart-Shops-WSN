"""test_intelligence_api.py — additive REST API contract tests for the
Occupancy Intelligence and Fan Logic endpoints, plus end-to-end ingestion
integration through POST /api/readings (savepoint isolation, duplicate
idempotency, per-shop isolation, shadow guarantees).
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

from backend_test_helpers import reading_body  # noqa: E402


@pytest.fixture()
def client(tmp_path):
    db_path = str(tmp_path / "api_test.db")
    database.DATABASE = db_path

    import app as app_module
    app_module.DATABASE = db_path
    import occupancy_intelligence as oi
    import fan_logic
    database.create_database()
    oi.reset_cache()
    fan_logic.reset_cache()

    app_module.app.config["TESTING"] = True
    with app_module.app.test_client() as test_client:
        yield test_client
    oi.reset_cache()
    fan_logic.reset_cache()


NOW = None


def post_reading(client, **overrides):
    global NOW
    if NOW is None:
        NOW = int(time.time())
    body = reading_body(**overrides)
    return client.post("/api/readings", json=body)


def ramp(client, shop_id, sequence, start=None, dt=20, counters=True,
         temperature=24.0):
    """Feed an occupancy sequence through the REAL ingestion endpoint."""
    if start is None:
        global NOW
        NOW = NOW or int(time.time())
        start = NOW - (len(sequence) + 2) * dt
    pin = pout = 0
    prev = None
    for i, occ in enumerate(sequence):
        if counters:
            if prev is not None:
                delta = occ - prev
                if delta > 0:
                    pin += delta
                elif delta < 0:
                    pout += -delta
        prev = occ
        body = reading_body(
            shop_id=shop_id, sequence_number=i + 1,
            timestamp=start + i * dt, customers=occ,
            temperature_c=temperature, current_a=1.2, power_w=6.0,
            mq135_raw_adc=1500 if shop_id == 1 else None, fan_level=None,
            people_in_total=pin if counters else None,
            people_out_total=pout if counters else None)
        r = client.post("/api/readings", json=body)
        assert r.status_code in (200, 201), r.get_json()


# ---------------------------------------------------------------------------
# Occupancy analytics endpoints
# ---------------------------------------------------------------------------
def test_occupancy_overview_shape(client):
    ramp(client, 1, [4] * 12)
    r = client.get("/api/occupancy-analytics/overview")
    assert r.status_code == 200
    body = r.get_json()
    assert len(body["shops"]) == 3
    assert set(body["config"]["traffic_bands"]) == {"QUIET", "MODERATE", "BUSY"}
    assert body["config"]["peak_rules"]["consecutive"] == 3
    # configured capacity is metadata only (never a clip)
    assert body["config"]["configured_capacity"] == 30


def test_occupancy_shop_metrics(client):
    ramp(client, 1, [8] * 13)
    r = client.get("/api/occupancy-analytics/shops/1")
    assert r.status_code == 200
    body = r.get_json()
    assert body["shop_id"] == 1
    m = body["metrics"]
    assert m["current_occupancy"] == 8
    assert m["traffic_status"] == "BUSY"
    assert m["occupancy_avg_5m"] == pytest.approx(8.0)
    assert m["trend"]["direction"] in ("STABLE", "UNAVAILABLE")
    assert m["active_peak"] is not None and m["active_peak"]["active"] is True


def test_occupancy_shop_no_data_is_explicit(client):
    r = client.get("/api/occupancy-analytics/shops/3")
    assert r.status_code == 200
    body = r.get_json()
    assert body["data_status"] == "NO_DATA"
    assert body["metrics"] == {}


def test_occupancy_invalid_shop_rejected(client):
    r = client.get("/api/occupancy-analytics/shops/9")
    assert r.status_code == 422
    assert "shop_id" in r.get_json()["error"]


def test_occupancy_history_bounded_and_validated(client):
    ramp(client, 1, [2, 4, 6, 2, 4, 6, 2, 4, 6, 2, 4, 6])
    global NOW
    r = client.get(
        f"/api/occupancy-analytics/shops/1/history?since={NOW - 3600}&limit=6")
    assert r.status_code == 200
    body = r.get_json()
    assert len(body["history"]) <= 6
    assert body["time_field"] == "received_at"
    assert body["total"] >= len(body["history"])
    for row in body["history"]:
        assert set(row) == {"received_at", "device_timestamp", "occupancy"}
    # invalid params
    r2 = client.get("/api/occupancy-analytics/shops/1/history?limit=abc")
    assert r2.status_code == 422
    r3 = client.get(
        "/api/occupancy-analytics/shops/1/history?since=200&until=100")
    assert r3.status_code == 422


def test_occupancy_peaks_filters_and_empty_state(client):
    ramp(client, 1, [9] * 13 + [0] * 12)     # one full peak cycle
    r = client.get("/api/occupancy-analytics/peaks")
    assert r.status_code == 200
    body = r.get_json()
    assert body["total"] == 1
    pk = body["peaks"][0]
    assert pk["status"] == "COMPLETED"
    assert pk["max_occupancy"] == 9
    # filters
    r2 = client.get("/api/occupancy-analytics/peaks?status=ACTIVE")
    assert r2.get_json()["total"] == 0            # explicit empty state
    r3 = client.get("/api/occupancy-analytics/peaks?shop_id=2")
    assert r3.get_json()["total"] == 0            # shop isolation
    r4 = client.get("/api/occupancy-analytics/peaks?status=WEIRD")
    assert r4.status_code == 422


def test_occupancy_hourly_endpoint(client):
    ramp(client, 1, [4] * 12, counters=False)
    r = client.get("/api/occupancy-analytics/hourly?shop_id=1")
    assert r.status_code == 200
    body = r.get_json()
    assert len(body["hourly"]) == 1
    h = body["hourly"][0]
    assert h["samples"] == 12
    assert h["avg_occupancy"] == pytest.approx(4.0)
    assert body["timezone"] in ("UTC", "UTC+0")
    assert "busiest_occupancy_hour" in body["definitions"]


def test_occupancy_profile_contract(client):
    ramp(client, 1, [5] * 12)
    r = client.get("/api/occupancy-analytics/shops/1/profile")
    assert r.status_code == 200
    p = r.get_json()
    assert p["available"] is True
    assert p["recurring_pattern"] == "INSUFFICIENT_DAILY_HISTORY"
    assert "INSUFFICIENT" in p["profile_label"]
    assert p["observed_days"] >= 1


# ---------------------------------------------------------------------------
# Fan logic endpoints
# ---------------------------------------------------------------------------
def test_fan_logic_overview_and_shop(client):
    ramp(client, 1, [7] * 12, temperature=31.0)      # HIGH by both
    ramp(client, 2, [1] * 12, temperature=24.0)      # OFF
    r = client.get("/api/fan-logic/overview")
    assert r.status_code == 200
    ov = r.get_json()
    assert len(ov["shops"]) == 3
    assert ov["config"]["execution_mode"] == "RECOMMENDATION_ONLY"
    assert ov["config"]["hysteresis"]["enabled"] is False
    assert ov["config"]["fan_scale"]["levels"] == [0, 1, 2]
    assert "level 3 does not exist" in ov["config"]["fan_scale"]["level_3"]

    r1 = client.get("/api/fan-logic/shops/1")
    d1 = r1.get_json()["latest_decision"]
    assert d1["matched_rule"] == "HIGH"
    assert d1["recommended_fan_level"] == 2
    assert d1["recommended_pwm"] == 1023
    assert d1["execution_mode"] == "RECOMMENDATION_ONLY"
    assert d1["data_source"] == "REAL"
    assert "both" in d1["reason"].lower()

    r2 = client.get("/api/fan-logic/shops/2")
    d2 = r2.get_json()["latest_decision"]
    assert d2["matched_rule"] == "OFF"
    assert d2["recommended_fan_level"] == 0
    assert d2["recommended_pwm"] == 0


def test_fan_logic_history_pagination(client):
    ramp(client, 1, [3] * 12)
    r = client.get("/api/fan-logic/shops/1/history?limit=5&offset=0")
    assert r.status_code == 200
    body = r.get_json()
    assert len(body["decisions"]) <= 5
    assert body["total"] >= len(body["decisions"])
    assert body["execution_mode"] == "RECOMMENDATION_ONLY"
    r2 = client.get("/api/fan-logic/shops/1/history?limit=0")
    assert r2.status_code == 422


def test_fan_logic_unavailable_temperature(client):
    ramp(client, 1, [3] * 5, temperature=None)
    r = client.get("/api/fan-logic/shops/1")
    d = r.get_json()["latest_decision"]
    assert d["decision_status"] == "UNAVAILABLE"
    assert d["recommended_fan_level"] is None
    assert "temperature" in d["unavailable_reason"].lower()


# ---------------------------------------------------------------------------
# Cross-module guarantees
# ---------------------------------------------------------------------------
def test_shadow_mode_creates_no_commands(client):
    ramp(client, 1, [9] * 12, temperature=31.0)
    ramp(client, 2, [0] * 12, temperature=24.0)
    conn = sqlite3.connect(database.DATABASE)
    try:
        cmds = conn.execute("SELECT COUNT(*) FROM control_commands").fetchone()[0]
        state = conn.execute(
            "SELECT last_requested_fan_level, last_confirmed_fan_level "
            "FROM shop_fan_state").fetchall()
    finally:
        conn.close()
    assert cmds == 0
    assert all(row[0] is None and row[1] is None for row in state)


def test_duplicate_reading_is_fully_idempotent(client):
    body = reading_body(shop_id=1, sequence_number=77,
                        timestamp=int(time.time()), customers=6,
                        temperature_c=30.0, mq135_raw_adc=100)
    r1 = client.post("/api/readings", json=body)
    assert r1.status_code == 201
    r2 = client.post("/api/readings", json=body)
    assert r2.status_code == 200
    assert r2.get_json()["duplicate"] is True

    conn = sqlite3.connect(database.DATABASE)
    try:
        readings = conn.execute(
            "SELECT COUNT(*) FROM readings WHERE sequence_number = 77"
        ).fetchone()[0]
        decisions = conn.execute(
            "SELECT COUNT(*) FROM fan_logic_decisions WHERE occupancy = 6"
        ).fetchone()[0]
        hourly = conn.execute(
            "SELECT samples FROM occupancy_hourly WHERE shop_id = 1"
        ).fetchone()
    finally:
        conn.close()
    assert readings == 1
    assert decisions == 1                       # processed exactly once
    assert hourly[0] == 1                       # no double-counted aggregate


def test_module_failure_does_not_discard_reading(client, monkeypatch):
    """A crash inside ONE module's savepoint must not affect the reading,
    the engine decision, or the OTHER module."""
    import occupancy_intelligence as oi
    import fan_logic

    calls = {"fan": 0}

    def occ_boom(*args, **kwargs):
        raise RuntimeError("simulated Module A crash")

    def fan_spy(*args, **kwargs):
        calls["fan"] += 1
        return fan_logic._orig_process(*args, **kwargs) if hasattr(
            fan_logic, "_orig_process") else None

    monkeypatch.setattr(oi, "process_reading", occ_boom)
    body = reading_body(shop_id=1, sequence_number=91,
                        timestamp=int(time.time()), customers=3,
                        temperature_c=26.0, mq135_raw_adc=100)
    r = client.post("/api/readings", json=body)
    assert r.status_code == 201                  # reading accepted
    assert r.get_json()["smart_logic"] == "processed"

    conn = sqlite3.connect(database.DATABASE)
    try:
        reading = conn.execute(
            "SELECT COUNT(*) FROM readings WHERE sequence_number = 91"
        ).fetchone()[0]
        fan_rows = conn.execute(
            "SELECT COUNT(*) FROM fan_logic_decisions").fetchone()[0]
        occ_hourly = conn.execute(
            "SELECT COUNT(*) FROM occupancy_hourly").fetchone()[0]
    finally:
        conn.close()
    assert reading == 1                          # reading preserved
    assert fan_rows >= 1                         # Module B unaffected
    assert occ_hourly == 0                       # Module A rolled back cleanly


def test_fan_logic_failure_does_not_stop_occupancy_intelligence(client, monkeypatch):
    """Mirror of the Module-A-crash test: a crash inside Module B's savepoint
    must not affect the reading, the engine, or Module A's analytics."""
    import fan_logic
    import occupancy_intelligence as oi

    def fan_boom(*args, **kwargs):
        raise RuntimeError("simulated Module B crash")

    monkeypatch.setattr(fan_logic, "process_reading", fan_boom)
    body = reading_body(shop_id=2, sequence_number=92,
                        timestamp=int(time.time()), customers=4,
                        temperature_c=26.0, mq135_raw_adc=None)
    r = client.post("/api/readings", json=body)
    assert r.status_code == 201
    assert r.get_json()["smart_logic"] == "processed"

    conn = sqlite3.connect(database.DATABASE)
    try:
        reading = conn.execute(
            "SELECT COUNT(*) FROM readings WHERE sequence_number = 92"
        ).fetchone()[0]
        occ_rows = conn.execute(
            "SELECT samples FROM occupancy_hourly WHERE shop_id = 2"
        ).fetchone()
        fan_rows = conn.execute(
            "SELECT COUNT(*) FROM fan_logic_decisions").fetchone()[0]
    finally:
        conn.close()
    assert reading == 1                          # reading preserved
    assert occ_rows is not None and occ_rows[0] >= 1   # Module A unaffected
    assert fan_rows == 0                         # Module B rolled back cleanly


def test_ingestion_response_shape_unchanged(client):
    body = reading_body(shop_id=3, sequence_number=55,
                        timestamp=int(time.time()), customers=2,
                        temperature_c=24.0, mq135_raw_adc=None)
    r = client.post("/api/readings", json=body)
    assert r.status_code == 201
    b = r.get_json()
    for key in ("ok", "id", "smart_logic"):
        assert key in b
    assert b["smart_logic"] == "processed"


def test_preexisting_apis_still_work(client):
    # spot-check the contracts the dashboard relies on
    ramp(client, 1, [4] * 3)
    assert client.get("/api/health").status_code == 200
    assert client.get("/api/data").status_code == 200
    assert client.get("/api/data/1/latest").status_code == 200
    r = client.get("/api/dashboard/summary")
    assert r.status_code == 200
    s = r.get_json()["shops"][0]
    for key in ("node_online", "last_seen_age_seconds", "node_status_source",
                "last_node_status_report", "reading_age_seconds", "data_state"):
        assert key in s
    assert client.get("/api/control/commands").status_code == 200
    assert client.get("/api/decisions?limit=5").status_code == 200
    assert client.get("/api/alerts?limit=5").status_code == 200
    assert client.get("/api/processing/status").status_code == 200
