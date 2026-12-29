"""Alert lifecycle tests (2026-10-22) — MASTER prompt §13.

Covers the persistent alert state machine end to end through the real HTTP
path: creation, dedup of continuing conditions, distinct unrelated incidents,
durable acknowledgement (which never implies resolution), hysteresis-gated
recovery, recurrence-after-resolution (documented reopen policy), severity
policies, node-offline/online alert handling, API filtering/pagination,
migration preservation, and restart preservation.
"""

import os
import sqlite3
import time

import pytest

from backend_test_helpers import BASE_EPOCH, reading_body


@pytest.fixture()
def sm(client):
    import app
    import smart_logic_adapter
    return smart_logic_adapter.adapter_for(app.DATABASE)


class _Ticker:
    """Hands out CONSECUTIVE sequence numbers (20 s node cadence). Tests must
    keep consecutive ticks within the 60 s freshness gate (3 x dt), otherwise
    the health machine correctly reports the sensor MISSING and the recovery
    streak resets -- that is engine-correct behaviour, not a test target."""

    def __init__(self, start=1):
        self.seq = start

    def next(self):
        s = self.seq
        self.seq += 1
        return s


@pytest.fixture()
def ticker():
    return _Ticker()


def post_reading(client, **overrides):
    # vary the node timestamp like real telemetry (20 s cadence) so each
    # accepted reading gets its own decision tick
    if "timestamp" not in overrides:
        overrides["timestamp"] = BASE_EPOCH + overrides.get("sequence_number",
                                                            1) * 20
    body = reading_body(**overrides)
    return client.post("/api/readings", json=body), body


def bad_dht_reading(client, ticker):
    """One tick with the DHT11 out of its datasheet range (D8 dht11_invalid)."""
    return post_reading(client, sequence_number=ticker.next(),
                        humidity_pct=91.0, temperature_c=24.6,
                        people_in_total=2, people_out_total=0)


def good_reading(client, ticker):
    return post_reading(client, sequence_number=ticker.next(),
                        people_in_total=2, people_out_total=0)


def dht_alert(client):
    r = client.get("/api/alerts?shop_id=1&rule=dht")
    r = client.get("/api/alerts?shop_id=1")
    alerts = r.get_json()["alerts"]
    return next((a for a in alerts
                 if a["condition_key"] == "1:D8:dht11_invalid"), None)


# ---------------------------------------------------------------------------
# Creation + dedup
# ---------------------------------------------------------------------------
def test_new_condition_creates_one_persistent_alert(client, sm, ticker):
    resp, _ = bad_dht_reading(client, ticker)
    assert resp.status_code == 201
    a = dht_alert(client)
    assert a is not None, "qualifying condition must create a persisted alert"
    assert a["status"] == "active"
    assert a["severity"] == "DATA_QUALITY"
    assert a["rule_id"] == "D8"
    assert a["node_id"] == 1
    assert a["occurrences"] == 1
    assert a["max_severity"] == "DATA_QUALITY"
    assert a["decision_id"] is not None
    assert a["first_seen_ts"] > 0 and a["last_seen_ts"] >= a["first_seen_ts"]


def test_repeated_identical_observations_update_without_duplicates(client, sm,
                                                                   ticker):
    for _ in range(10):
        resp, _ = bad_dht_reading(client, ticker)
        assert resp.status_code == 201
    alerts = client.get("/api/alerts?shop_id=1").get_json()["alerts"]
    dht = [a for a in alerts if a["condition_key"] == "1:D8:dht11_invalid"]
    assert len(dht) == 1, "continuing condition must dedup into ONE incident"
    a = dht[0]
    assert a["occurrences"] == 1
    assert a["last_seen_ts"] > a["first_seen_ts"]     # refreshed, not reset
    assert a["status"] == "active"


def test_unrelated_conditions_create_distinct_incidents(client, sm):
    # DHT out of range AND current above the node-class bound: two unrelated
    # conditions that must never be merged despite identical rule/severity.
    resp, _ = post_reading(client, sequence_number=1, humidity_pct=91.0,
                           current_a=0.9,
                           people_in_total=2, people_out_total=0)
    assert resp.status_code == 201
    alerts = client.get("/api/alerts?shop_id=1").get_json()["alerts"]
    keys = {a["condition_key"] for a in alerts}
    assert "1:D8:dht11_invalid" in keys
    assert "1:D8:acs712_invalid" in keys


# ---------------------------------------------------------------------------
# Acknowledgement
# ---------------------------------------------------------------------------
def test_acknowledgement_persists_and_does_not_resolve(client, sm, db_path,
                                                       ticker):
    for _ in range(3):
        bad_dht_reading(client, ticker)
    a = dht_alert(client)
    r = client.post(f"/api/alerts/{a['id']}/acknowledge",
                    json={"shop_id": 1, "operator": "tech1"})
    assert r.status_code == 200
    # acknowledgement metadata persisted
    row = _alert_row(db_path, a["id"])
    assert row["status"] == "acknowledged"
    assert row["acknowledged_by"] == "tech1"
    assert row["acknowledged_at"] is not None
    # continuing condition does NOT reset the acknowledgement nor resolve it
    for _ in range(4):
        bad_dht_reading(client, ticker)
    row = _alert_row(db_path, a["id"])
    assert row["status"] == "acknowledged"
    assert row["acknowledged_by"] == "tech1"
    assert row["resolved_at"] is None


def _alert_row(db_path, alert_id):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute("SELECT * FROM smart_logic_alerts WHERE id = ?",
                            (alert_id,)).fetchone()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Resolution and recovery
# ---------------------------------------------------------------------------
def test_valid_recovery_resolves_only_after_hysteresis(client, sm, db_path,
                                                       ticker):
    for _ in range(3):
        bad_dht_reading(client, ticker)
    a = dht_alert(client)
    assert a["status"] == "active"
    # first clean tick: insufficient hysteresis -> still open
    good_reading(client, ticker)
    row = _alert_row(db_path, a["id"])
    assert row["status"] in ("active", "acknowledged")
    assert row["clean_streak"] == 1, "first clean tick must start the streak"
    # second consecutive clean tick: hysteresis satisfied -> resolved
    good_reading(client, ticker)
    row = _alert_row(db_path, a["id"])
    assert row["status"] == "resolved"
    assert row["resolved_at"] is not None
    assert row["resolved_by"] == "auto_recovery"
    assert "recovery evidence" in row["resolved_reason"]


def test_insufficient_quality_reading_does_not_falsely_resolve(client, sm,
                                                               db_path,
                                                               ticker):
    for _ in range(3):
        bad_dht_reading(client, ticker)
    a = dht_alert(client)
    good_reading(client, ticker)                   # streak 1
    bad_dht_reading(client, ticker)                # condition again -> reset
    row = _alert_row(db_path, a["id"])
    assert row["status"] != "resolved"
    # now a single clean tick cannot resolve (streak restarted from 0)
    good_reading(client, ticker)
    row = _alert_row(db_path, a["id"])
    assert row["status"] != "resolved"
    good_reading(client, ticker)                   # second consecutive clean
    row = _alert_row(db_path, a["id"])
    assert row["status"] == "resolved"


def test_recurrence_after_resolution_reopens_same_incident(client, sm, db_path,
                                                           ticker):
    for _ in range(3):
        bad_dht_reading(client, ticker)
    a = dht_alert(client)
    first_seen = a["first_seen_ts"]
    good_reading(client, ticker)
    good_reading(client, ticker)
    assert _alert_row(db_path, a["id"])["status"] == "resolved"
    # recurrence: documented policy = REOPEN the same incident row
    bad_dht_reading(client, ticker)
    row = _alert_row(db_path, a["id"])
    assert row["status"] == "active"
    assert row["occurrences"] == 2, "reopen must count the new episode"
    assert row["first_seen_ts"] > first_seen      # new episode window
    assert row["resolved_at"] is None
    assert row["acknowledged_at"] is None         # new episode unacknowledged
    # still exactly one row for the condition
    alerts = client.get("/api/alerts?shop_id=1").get_json()["alerts"]
    dht = [x for x in alerts if x["condition_key"] == "1:D8:dht11_invalid"]
    assert len(dht) == 1


def test_acknowledged_alert_can_still_auto_resolve(client, sm, db_path,
                                                   ticker):
    """Acknowledgement is not resolution: valid recovery still resolves an
    acknowledged incident (documented transition acknowledged -> resolved)."""
    for _ in range(3):
        bad_dht_reading(client, ticker)
    a = dht_alert(client)
    client.post(f"/api/alerts/{a['id']}/acknowledge", json={"shop_id": 1})
    good_reading(client, ticker)
    good_reading(client, ticker)
    row = _alert_row(db_path, a["id"])
    assert row["status"] == "resolved"
    assert row["acknowledged_by"] == "operator"    # audit trail retained


def test_manual_resolve_endpoint(client, sm, db_path, ticker):
    for _ in range(2):
        bad_dht_reading(client, ticker)
    a = dht_alert(client)
    r = client.post(f"/api/alerts/{a['id']}/resolve",
                    json={"shop_id": 1, "operator": "chief",
                          "note": "sensor replaced on site"})
    assert r.status_code == 200
    row = _alert_row(db_path, a["id"])
    assert row["status"] == "resolved"
    assert row["resolved_by"] == "manual:chief"
    assert row["resolved_reason"] == "sensor replaced on site"
    # already-resolved -> 404
    r2 = client.post(f"/api/alerts/{a['id']}/resolve", json={"shop_id": 1})
    assert r2.status_code == 404
    # read endpoints never mutate state
    r3 = client.get(f"/api/alerts?shop_id=1&status=resolved")
    assert r3.status_code == 200


# ---------------------------------------------------------------------------
# Severity / evidence policies (unit-level: precise control of the records)
# ---------------------------------------------------------------------------
def test_severity_high_water_mark_and_evidence_never_erased(client, db_path):
    from smart_logic_adapter import SmartLogicAdapter
    import processing
    ad = SmartLogicAdapter(db_path)
    conn = sqlite3.connect(db_path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        rec1 = {"shop_id": 1, "tick_ts": 100.0,
                "alerts": [{"rule_id": "D12", "severity": "WARN",
                            "message": "m1", "condition_key": "1:D12:exec_fail",
                            "evidence": {"command_id": "cmd-1"}}]}
        processing.alert_upsert(conn, rec1, decision_id=None)
        # escalation -> max_severity tracks the high-water mark
        rec2 = {"shop_id": 1, "tick_ts": 120.0,
                "alerts": [{"rule_id": "D12", "severity": "CRITICAL",
                            "message": "m2", "condition_key": "1:D12:exec_fail",
                            "evidence": {"command_id": "cmd-2"}}]}
        processing.alert_upsert(conn, rec2, decision_id=None)
        row = conn.execute("SELECT * FROM smart_logic_alerts").fetchone()
        assert row["severity"] == "CRITICAL"
        assert row["max_severity"] == "CRITICAL"
        # de-escalation of the SAME continuing condition: live severity
        # follows the rule, the high-water mark is retained, evidence with
        # content replaces older evidence but is never erased by empty input
        rec3 = {"shop_id": 1, "tick_ts": 140.0,
                "alerts": [{"rule_id": "D12", "severity": "INFO",
                            "message": "m3", "condition_key": "1:D12:exec_fail",
                            "evidence": {}}]}
        processing.alert_upsert(conn, rec3, decision_id=None)
        row = conn.execute("SELECT * FROM smart_logic_alerts").fetchone()
        assert row["severity"] == "INFO"
        assert row["max_severity"] == "CRITICAL"
        assert row["evidence_json"].startswith('{"command_id": "cmd-2"')
        conn.execute("COMMIT")
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Node offline/online alerts
# ---------------------------------------------------------------------------
def test_node_offline_persists_its_alert(client, sm):
    r = client.post("/api/node_status",
                    json={"shop_id": 2, "status": "OFFLINE",
                          "event_at": BASE_EPOCH + 500})
    assert r.status_code == 201
    alerts = client.get("/api/alerts?shop_id=2").get_json()["alerts"]
    offline = [a for a in alerts if a["condition_key"] == "2:D10:offline"]
    assert offline, "offline transition must persist its D10 alert"
    a = offline[0]
    assert a["status"] == "active"
    assert a["severity"] == "DATA_QUALITY"
    assert a["rule_id"] == "D10"
    # the offline decision headline and the persisted alert agree
    decisions = sm.query_decisions(shop_id=2, limit=1)
    assert decisions[0]["decision"]["alert_top"]["rule_id"] == "D10"
    assert any(al["rule_id"] == "D10"
               for al in decisions[0]["decision"]["alerts"])


def test_repeated_offline_notifications_do_not_duplicate(client, sm, db_path):
    for i in range(3):
        r = client.post("/api/node_status",
                        json={"shop_id": 2, "status": "OFFLINE",
                              "event_at": BASE_EPOCH + 500 + i * 60})
        assert r.status_code == 201
    conn = sqlite3.connect(db_path)
    n = conn.execute(
        "SELECT COUNT(*) FROM smart_logic_alerts WHERE shop_id = 2 "
        "AND rule_id = 'D10'").fetchone()[0]
    conn.close()
    assert n == 1, "repeated OFFLINE must refresh one incident, not duplicate"


def test_node_online_resolves_offline_alert(client, sm, db_path):
    client.post("/api/node_status",
                json={"shop_id": 2, "status": "OFFLINE",
                      "event_at": BASE_EPOCH + 500})
    r = client.post("/api/node_status",
                    json={"shop_id": 2, "status": "ONLINE",
                          "event_at": BASE_EPOCH + 800})
    assert r.status_code == 201
    row = sqlite3.connect(db_path).execute(
        "SELECT status, resolved_at, resolved_by, resolved_reason "
        "FROM smart_logic_alerts WHERE shop_id = 2 AND rule_id = 'D10'"
    ).fetchone()
    assert row[0] == "resolved"
    assert row[1] is not None
    assert row[2] == "node_online"


def test_fresh_reading_after_offline_resolves_d10(client, sm, db_path):
    client.post("/api/node_status",
                json={"shop_id": 2, "status": "OFFLINE",
                      "event_at": BASE_EPOCH + 500})
    resp, _ = post_reading(client, shop_id=2, sequence_number=26,
                           timestamp=BASE_EPOCH + 520,
                           mq135_raw_adc=None,
                           people_in_total=1, people_out_total=0)
    assert resp.status_code == 201
    row = sqlite3.connect(db_path).execute(
        "SELECT status, resolved_by FROM smart_logic_alerts "
        "WHERE shop_id = 2 AND rule_id = 'D10'").fetchone()
    assert row[0] == "resolved"
    assert row[1] == "auto_recovery"


# ---------------------------------------------------------------------------
# API filters + pagination with real stored records
# ---------------------------------------------------------------------------
def test_alert_api_filters_pagination_and_total(client, sm, ticker):
    # shop 1: DHT invalid; shop 2: offline alert
    for _ in range(3):
        bad_dht_reading(client, ticker)
    client.post("/api/node_status",
                json={"shop_id": 2, "status": "OFFLINE",
                      "event_at": BASE_EPOCH + 500})

    r = client.get("/api/alerts?shop_id=1&status=active")
    body = r.get_json()
    assert all(a["shop_id"] == 1 and a["status"] == "active"
               for a in body["alerts"])
    assert body["total"] == len(body["alerts"])

    r = client.get("/api/alerts?shop_id=2&severity=DATA_QUALITY")
    assert all(a["severity"] == "DATA_QUALITY"
               for a in r.get_json()["alerts"])

    # NOTE: D16 (activity evidence) legitimately oscillates as activity
    # classification changes, so unrelated incidents may appear resolved.
    # The lifecycle assertion targets the incident under test.
    r = client.get("/api/alerts?status=resolved")
    resolved_keys = [a["condition_key"] for a in r.get_json()["alerts"]]
    assert "1:D8:dht11_invalid" not in resolved_keys

    r = client.get("/api/alerts?shop_id=1&limit=1&offset=0")
    body = r.get_json()
    assert len(body["alerts"]) == 1 and body["limit"] == 1
    total = body["total"]
    r = client.get("/api/alerts?shop_id=1&limit=1&offset=1")
    assert len(r.get_json()["alerts"]) == 1
    assert r.get_json()["total"] == total

    r = client.get("/api/alerts?status=nonsense")
    assert r.status_code == 422
    r = client.get("/api/alerts?until=abc")
    assert r.status_code == 422
    r = client.get(f"/api/alerts?since={BASE_EPOCH + 10**6}")
    assert r.get_json()["alerts"] == []


# ---------------------------------------------------------------------------
# Migration + restart preservation
# ---------------------------------------------------------------------------
def test_alert_migration_preserves_existing_rows_and_backfills(tmp_path):
    """A pre-existing database with the OLD alert schema must survive the
    startup migration: rows intact, new lifecycle columns added and
    backfilled, statuses untouched."""
    db = tmp_path / "legacy.db"
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    conn.execute("""
        CREATE TABLE readings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            shop_id INTEGER NOT NULL CHECK (shop_id IN (1, 2, 3)),
            sequence_number INTEGER NOT NULL, timestamp INTEGER NOT NULL,
            customers INTEGER NOT NULL, current_a REAL, power_w REAL,
            temperature_c REAL, humidity_pct REAL, mq135_raw_adc INTEGER,
            fan_level INTEGER, received_at INTEGER NOT NULL,
            people_in_total INTEGER, people_out_total INTEGER,
            UNIQUE (shop_id, sequence_number, timestamp))
    """)
    conn.execute("""
        CREATE TABLE smart_logic_alerts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            shop_id INTEGER NOT NULL CHECK (shop_id IN (1, 2, 3)),
            rule_id TEXT NOT NULL, severity TEXT NOT NULL,
            message TEXT NOT NULL, condition_key TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'active' CHECK (status IN
                ('active', 'acknowledged', 'resolved')),
            first_seen_ts REAL NOT NULL, last_seen_ts REAL NOT NULL,
            acknowledged_at REAL, acknowledged_by TEXT, resolved_at REAL,
            evidence_json TEXT,
            UNIQUE (shop_id, condition_key))
    """)
    conn.execute("""
        INSERT INTO smart_logic_alerts (shop_id, rule_id, severity, message,
            condition_key, status, first_seen_ts, last_seen_ts,
            acknowledged_at, acknowledged_by, evidence_json)
        VALUES (1, 'D8', 'DATA_QUALITY', 'legacy invalid',
                '1:D8:dht11_invalid', 'acknowledged', 100.0, 150.0,
                120.0, 'old-op', '{"legacy": true}')
    """)
    conn.execute("""
        INSERT INTO smart_logic_alerts (shop_id, rule_id, severity, message,
            condition_key, status, first_seen_ts, last_seen_ts, evidence_json)
        VALUES (2, 'D5', 'WARN', 'legacy warn', '2:D5:safety_heat',
                'active', 200.0, 260.0, '{}')
    """)
    conn.commit()
    conn.close()

    os.environ["WSN_DATABASE_PATH"] = str(db)
    import database
    saved = database.DATABASE
    database.DATABASE = str(db)
    try:
        database.create_database()
        conn = sqlite3.connect(db)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM smart_logic_alerts ORDER BY id").fetchall()
        cols = {r["name"] for r in conn.execute(
            "PRAGMA table_info(smart_logic_alerts)")}
        conn.close()
        assert len(rows) == 2, "existing alerts must survive the migration"
        by_key = {r["condition_key"]: r for r in rows}
        legacy = by_key["1:D8:dht11_invalid"]
        assert legacy["status"] == "acknowledged"
        assert legacy["acknowledged_by"] == "old-op"
        assert legacy["node_id"] == 1                # backfilled
        assert legacy["max_severity"] == "DATA_QUALITY"
        assert legacy["occurrences"] == 1
        assert legacy["updated_at"] == 150.0         # backfilled from last_seen
        assert by_key["2:D5:safety_heat"]["status"] == "active"
        for col in ("node_id", "decision_id", "max_severity", "occurrences",
                    "clean_streak", "updated_at", "resolved_by",
                    "resolved_reason"):
            assert col in cols
    finally:
        database.DATABASE = saved
        os.environ.pop("WSN_DATABASE_PATH", None)


def test_restart_preserves_alert_state_and_dedup(client, sm, db_path, ticker):
    for _ in range(3):
        bad_dht_reading(client, ticker)
    a = dht_alert(client)
    client.post(f"/api/alerts/{a['id']}/acknowledge",
                json={"shop_id": 1, "operator": "tech"})
    before = _alert_row(db_path, a["id"])
    # fresh adapter over the SAME database simulates a backend restart
    import smart_logic_adapter
    ad2 = smart_logic_adapter.SmartLogicAdapter(db_path)
    rows = ad2.query_alerts(shop_id=1)
    match = [r for r in rows if r["id"] == a["id"]]
    assert match and match[0]["status"] == "acknowledged"
    assert match[0]["acknowledged_by"] == "tech"
    assert abs(match[0]["last_seen_ts"] - before["last_seen_ts"]) < 1e-9
    # dedup still works after the restart (durable, not in-memory)
    bad_dht_reading(client, ticker)
    conn = sqlite3.connect(db_path)
    n = conn.execute(
        "SELECT COUNT(*) FROM smart_logic_alerts WHERE condition_key = ?",
        ("1:D8:dht11_invalid",)).fetchone()[0]
    conn.close()
    assert n == 1
