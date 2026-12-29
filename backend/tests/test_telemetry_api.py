"""Telemetry-plane tests: POST /api/readings and POST /api/node_status.

Every case maps to a contract requirement in
docs/ALAA_TO_HOSSAM_API_CONTRACT.md (§3 schema, §7 responses, §9 idempotency
checklist, §11 validation checklist).
"""

import sqlite3

from backend_test_helpers import (
    BASE_EPOCH,
    reading_body,
    shop2_all_null_body,
    status_body,
)


# ---------------------------------------------------------------------------
# Health / discovery
# ---------------------------------------------------------------------------

def test_health(client):
    resp = client.get("/api/health")
    assert resp.status_code == 200
    assert resp.get_json() == {"status": "ok"}


def test_home(client):
    resp = client.get("/")
    assert resp.status_code == 200
    assert resp.get_json()["message"] == "WSN Backend is running"


# ---------------------------------------------------------------------------
# POST /api/readings -- success paths
# ---------------------------------------------------------------------------

def test_valid_reading_returns_201_with_id(client, db_path):
    resp = client.post("/api/readings", json=reading_body())
    assert resp.status_code == 201
    body = resp.get_json()
    assert body["ok"] is True
    assert isinstance(body["id"], int)


def test_duplicate_reading_returns_200_and_does_not_insert(client, db_path):
    r1 = client.post("/api/readings", json=reading_body())
    r2 = client.post("/api/readings", json=reading_body())
    assert r1.status_code == 201
    assert r2.status_code == 200
    body = r2.get_json()
    assert body["ok"] is True
    assert body["duplicate"] is True
    assert body["id"] == r1.get_json()["id"]

    # Exactly one row persisted for the idempotency identity.
    conn = sqlite3.connect(db_path)
    n = conn.execute(
        "SELECT COUNT(*) FROM readings WHERE shop_id=1 AND sequence_number=42"
    ).fetchone()[0]
    conn.close()
    assert n == 1


def test_shop2_all_null_packet_accepted(client, db_path):
    """Contract §4 example 2: timestamp=0, nulls everywhere allowed."""
    resp = client.post("/api/readings", json=shop2_all_null_body())
    assert resp.status_code == 201

    conn = sqlite3.connect(db_path)
    row = conn.execute(
        "SELECT timestamp, current_a, power_w, temperature_c, humidity_pct,"
        " mq135_raw_adc, fan_level FROM readings WHERE shop_id=2"
    ).fetchone()
    conn.close()
    # null-vs-zero rule: SQL NULL must be stored, never 0.
    assert row == (0, 0.512, None, None, None, None, None)


def test_shop3_accepts_null_mq135(client):
    resp = client.post(
        "/api/readings", json=shop2_all_null_body(shop_id=3, sequence_number=9)
    )
    assert resp.status_code == 201


def test_fan_level_zero_is_a_real_zero(client, db_path):
    """fan_level=0 (fan OFF) is a valid measured value, distinct from null."""
    resp = client.post("/api/readings", json=reading_body(fan_level=0))
    assert resp.status_code == 201
    conn = sqlite3.connect(db_path)
    stored = conn.execute(
        "SELECT fan_level FROM readings WHERE shop_id=1 AND sequence_number=42"
    ).fetchone()[0]
    conn.close()
    assert stored == 0


# ---------------------------------------------------------------------------
# POST /api/readings -- validation failures (contract §7.1, §11)
# ---------------------------------------------------------------------------

def test_invalid_json_body_rejected_400(client):
    resp = client.post(
        "/api/readings", data="{not json", content_type="application/json"
    )
    assert resp.status_code == 400
    assert "error" in resp.get_json()


def test_missing_content_type_rejected_400(client):
    """ESP32 always sends application/json; other types must be rejected."""
    resp = client.post("/api/readings", data="shop_id=1", content_type="text/plain")
    assert resp.status_code == 400


def test_missing_field_rejected_400(client):
    body = reading_body()
    del body["humidity_pct"]
    resp = client.post("/api/readings", json=body)
    assert resp.status_code == 400
    assert "humidity_pct" in resp.get_json()["error"]


def test_shop_id_out_of_range_422(client):
    for bad in (0, 4, -1):
        resp = client.post("/api/readings", json=reading_body(shop_id=bad))
        assert resp.status_code == 422, f"shop_id={bad}"


def test_shop_id_wrong_type_422(client):
    resp = client.post("/api/readings", json=reading_body(shop_id="1"))
    assert resp.status_code == 422


def test_sequence_number_bounds_422(client):
    for bad in (0, 65536, -5):
        resp = client.post(
            "/api/readings", json=reading_body(sequence_number=bad)
        )
        assert resp.status_code == 422, f"sequence_number={bad}"


def test_timestamp_negative_422(client):
    resp = client.post("/api/readings", json=reading_body(timestamp=-1))
    assert resp.status_code == 422


def test_customers_negative_422(client):
    resp = client.post("/api/readings", json=reading_body(customers=-1))
    assert resp.status_code == 422


def test_numeric_field_string_422(client):
    resp = client.post("/api/readings", json=reading_body(current_a="1.234"))
    assert resp.status_code == 422


def test_boolean_is_not_a_number_422(client):
    resp = client.post("/api/readings", json=reading_body(temperature_c=True))
    assert resp.status_code == 422


def test_mq135_on_shop2_rejected_422(client):
    """Contract §9 rule 5: sensor not installed on shops 2/3."""
    resp = client.post(
        "/api/readings", json=shop2_all_null_body(mq135_raw_adc=1500)
    )
    assert resp.status_code == 422


def test_shop1_accepts_null_mq135_201(client, db_path):
    """2026-11-26 MQ-135-null forwarding fix: a warming-up / unavailable MQ-135
    must never block the rest of the packet. Shop 1 accepts null (the Gateway
    serializes an explicit "mq135_raw_adc": null), stored as SQL NULL — never
    zero-converted, never rejected."""
    resp = client.post("/api/readings", json=reading_body(
        sequence_number=1, timestamp=BASE_EPOCH + 10, mq135_raw_adc=None))
    assert resp.status_code == 201
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute("SELECT mq135_raw_adc, temperature_c, current_a "
                           "FROM readings WHERE sequence_number = 1").fetchone()
    finally:
        conn.close()
    assert row[0] is None                      # SQL NULL, not 0
    assert row[1] == 24.6 and row[2] == 1.234  # other fields persisted intact


def test_shop1_mq135_adc_boundaries_accepted(client):
    for seq, adc in ((1, 0), (2, 4095)):
        resp = client.post("/api/readings", json=reading_body(
            sequence_number=seq, timestamp=BASE_EPOCH + seq * 10,
            mq135_raw_adc=adc))
        assert resp.status_code == 201, f"mq135_raw_adc={adc}"


def test_mq135_out_of_adc_range_422(client):
    for bad in (-1, 4096):
        resp = client.post(
            "/api/readings", json=reading_body(mq135_raw_adc=bad)
        )
        assert resp.status_code == 422, f"mq135_raw_adc={bad}"


def test_mq135_invalid_types_422(client):
    """Booleans, strings and floats are not ADC samples (is_integer gate)."""
    for seq, bad in ((1, True), (2, "900"), (3, 1823.5)):
        resp = client.post("/api/readings", json=reading_body(
            sequence_number=seq, timestamp=BASE_EPOCH + seq * 10,
            mq135_raw_adc=bad))
        assert resp.status_code == 422, f"mq135_raw_adc={bad!r}"
        assert b"0 to 4095" in resp.data


def test_shop2_accepts_null_mq135(client):
    resp = client.post("/api/readings", json=shop2_all_null_body())
    assert resp.status_code == 201


def test_mq135_on_shop3_rejected_422(client):
    """Shops 2/3 have no MQ-135 installed: null only."""
    resp = client.post(
        "/api/readings",
        json=shop2_all_null_body(shop_id=3, sequence_number=9,
                                 mq135_raw_adc=1500),
    )
    assert resp.status_code == 422


def test_fan_level_out_of_range_422(client):
    for invalid_level in (3, 4):
        resp = client.post("/api/readings",
                           json=reading_body(fan_level=invalid_level))
        assert resp.status_code == 422


# ---------------------------------------------------------------------------
# POST /api/node_status
# ---------------------------------------------------------------------------

def test_valid_status_returns_201(client):
    resp = client.post("/api/node_status", json=status_body())
    assert resp.status_code == 201
    assert resp.get_json()["ok"] is True


def test_duplicate_status_returns_200(client, db_path):
    r1 = client.post("/api/node_status", json=status_body())
    r2 = client.post("/api/node_status", json=status_body())
    assert r1.status_code == 201
    assert r2.status_code == 200
    assert r2.get_json()["duplicate"] is True

    conn = sqlite3.connect(db_path)
    n = conn.execute("SELECT COUNT(*) FROM node_status").fetchone()[0]
    conn.close()
    assert n == 1


def test_status_invalid_value_422(client):
    resp = client.post(
        "/api/node_status", json=status_body(status="online")
    )
    assert resp.status_code == 422


def test_status_missing_field_400(client):
    body = status_body()
    del body["event_at"]
    resp = client.post("/api/node_status", json=body)
    assert resp.status_code == 400


def test_status_shop_id_bad_422(client):
    resp = client.post("/api/node_status", json=status_body(shop_id=7))
    assert resp.status_code == 422


# ---------------------------------------------------------------------------
# GET query endpoints
# ---------------------------------------------------------------------------

def test_get_all_data_empty_then_filled(client):
    assert client.get("/api/data").get_json() == []
    client.post("/api/readings", json=reading_body())
    client.post("/api/readings", json=shop2_all_null_body())
    rows = client.get("/api/data").get_json()
    assert len(rows) == 2
    # Newest first (id DESC).
    assert rows[0]["shop_id"] == 2


def test_get_shop_data_and_latest(client):
    client.post("/api/readings", json=reading_body(sequence_number=1))
    client.post("/api/readings", json=reading_body(sequence_number=2))

    rows = client.get("/api/data/1").get_json()
    assert len(rows) == 2

    latest = client.get("/api/data/1/latest").get_json()
    assert latest["sequence_number"] == 2

    empty = client.get("/api/data/3/latest")
    assert empty.status_code == 404


def test_get_shop_data_bad_shop_422(client):
    assert client.get("/api/data/9").status_code == 422
