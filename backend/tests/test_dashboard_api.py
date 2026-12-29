"""Regression checks for additive dashboard routes and their read semantics."""

import sqlite3
import time

from backend_test_helpers import reading_body, shop2_all_null_body, status_body


def test_dashboard_page_is_served_by_existing_flask_app(client):
    """Phase 1 dashboard upgrade (2026-10-22): /dashboard now serves the
    upgraded six-page app; the pre-upgrade single page remains available at
    the additive /dashboard/legacy route for comparison/regression."""
    response = client.get("/dashboard")
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "Global Overview" in body                 # six-page nav present
    assert "dashboard/app.js" in body                # upgraded module entry
    assert "DEMO MODE" in body                       # persistent demo banner
    assert client.get("/").get_json() == {"message": "WSN Backend is running"}


def test_dashboard_legacy_page_still_served(client):
    response = client.get("/dashboard/legacy")
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "Network Operations Center" in body
    assert "dashboard_legacy.js" in body


def test_summary_is_empty_without_telemetry_and_does_not_seed_data(client):
    response = client.get("/api/dashboard/summary?shop_id=1")
    assert response.status_code == 200
    body = response.get_json()
    assert body["selected_shop_id"] == 1
    assert body["fresh_reading_threshold_seconds"] == 30
    assert body["node_offline_timeout_seconds"] == 60
    assert [shop["data_state"] for shop in body["shops"]] == ["NO_DATA"] * 3
    assert [shop["node_online"] for shop in body["shops"]] == [None] * 3
    assert all("latest_reading" not in shop for shop in body["shops"])
    assert "history" not in body and "commands" not in body


def test_summary_maps_real_readings_nulls_and_shop_specific_sensor(client):
    assert client.post("/api/readings", json=reading_body(fan_level=2)).status_code == 201
    assert client.post("/api/readings", json=shop2_all_null_body()).status_code == 201

    shop1 = client.get("/api/dashboard/summary?shop_id=1").get_json()
    shop2 = client.get("/api/dashboard/summary?shop_id=2").get_json()
    latest1 = client.get("/api/data/1/latest").get_json()
    latest2 = client.get("/api/data/2/latest").get_json()
    history1 = client.get("/api/data/1").get_json()
    history2 = client.get("/api/data/2").get_json()
    assert latest1["fan_level"] == 2
    assert latest1["mq135_raw_adc"] == 1823
    assert latest2["timestamp"] == 0
    assert latest2["temperature_c"] is None
    assert latest2["mq135_raw_adc"] is None
    assert history1[0]["shop_id"] == 1
    assert history2[0]["shop_id"] == 2
    assert shop1["shops"][0]["data_state"] == "RECENT"


def test_summary_stale_state_is_freshness_not_offline_claim(client, db_path):
    response = client.post("/api/readings", json=reading_body())
    assert response.status_code == 201
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE readings SET received_at = ? WHERE shop_id = 1", (int(time.time()) - 120,))
    body = client.get("/api/dashboard/summary?shop_id=1").get_json()
    assert body["shops"][0]["data_state"] == "STALE"
    assert body["shops"][0]["reading_age_seconds"] >= 120


def test_summary_includes_gateway_status_report_and_command_state(client):
    assert client.post("/api/node_status", json=status_body(status="OFFLINE")).status_code == 201
    created = client.post("/api/control/commands", json={"shop_id": 1, "fan_level": 2}).get_json()
    body = client.get("/api/dashboard/summary?shop_id=1").get_json()
    shop = body["shops"][0]
    assert shop["last_node_status_report"]["status"] == "OFFLINE"
    fan_state = client.get("/api/control/state/1").get_json()
    commands = client.get("/api/control/commands").get_json()["commands"]
    assert fan_state["last_requested_fan_level"] == 2
    assert commands[0]["command_id"] == created["command_id"]
    assert commands[0]["status"] == "PENDING"


def test_summary_validates_query_parameters_without_changing_legacy_routes(client):
    assert client.get("/api/dashboard/summary?shop_id=4").status_code == 422
    assert client.get("/api/dashboard/summary?shop_id=nope").status_code == 422
    assert client.get("/api/data/1/latest").status_code == 404
    assert client.get("/api/health").get_json() == {"status": "ok"}


def test_node_is_offline_after_60_seconds_without_telemetry(client, db_path):
    """A stale ONLINE transition must not keep a silent shop online."""
    now = int(time.time())
    assert client.post(
        "/api/readings", json=reading_body()
    ).status_code == 201
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE readings SET received_at = ? WHERE shop_id = 1",
            (now - 50,),
        )

    at_59_seconds = client.get("/api/dashboard/summary").get_json()
    assert at_59_seconds["shops"][0]["node_online"] is True
    assert at_59_seconds["shops"][0]["last_seen_age_seconds"] <= 51

    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE readings SET received_at = ? WHERE shop_id = 1",
            (now - 60,),
        )
    at_60_seconds = client.get("/api/dashboard/summary").get_json()
    assert at_60_seconds["shops"][0]["node_online"] is False


def test_online_status_without_first_packet_expires_after_60_seconds(client, db_path):
    now = int(time.time())
    assert client.post(
        "/api/node_status", json=status_body(status="ONLINE")
    ).status_code in (200, 201)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE node_status SET stored_at = ? WHERE shop_id = 1",
            (now - 61,),
        )

    body = client.get("/api/dashboard/summary").get_json()
    assert body["shops"][0]["node_online"] is False
    assert body["shops"][0]["node_status_source"] == "gateway_status"


def test_newer_gateway_offline_transition_takes_effect_immediately(client, db_path):
    now = int(time.time())
    assert client.post(
        "/api/readings", json=reading_body()
    ).status_code == 201
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE readings SET received_at = ? WHERE shop_id = 1",
            (now - 2,),
        )
    assert client.post(
        "/api/node_status",
        json=status_body(status="OFFLINE", event_at=now),
    ).status_code in (200, 201)

    body = client.get("/api/dashboard/summary").get_json()
    assert body["shops"][0]["node_online"] is False
    assert body["shops"][0]["node_status_source"] == "gateway_status"


def test_shop_with_no_packets_becomes_offline_after_backend_startup_timeout(client, monkeypatch):
    import dashboard_routes

    monkeypatch.setattr(dashboard_routes, "BACKEND_STARTED_AT", int(time.time()) - 61)
    body = client.get("/api/dashboard/summary").get_json()
    assert body["shops"][0]["node_online"] is False
    assert body["shops"][0]["last_seen_age_seconds"] >= 60
    assert body["shops"][0]["node_status_source"] == "backend_startup"
