"""Failure-injection tests for lost Smart Logic processing (2026-10-22) —
MASTER prompt §14.

Injects deterministic faults at every stage of the coordinated ingestion
transaction (backend/faults.py) and verifies, for every case, that a retry or
restart either safely completes the outstanding processing or records a
clearly surfaced terminal failure — with NO double-counting of IR totals,
energy, engine transitions, decisions, alerts, or commands.
"""

import json
import sqlite3
import threading
import time

import pytest

import faults  # same top-level module processing.py imports (backend/ is on sys.path)
from backend_test_helpers import BASE_EPOCH, reading_body


@pytest.fixture(autouse=True)
def _clean_faults():
    faults.clear()
    yield
    faults.clear()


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


def _counts(db_path):
    conn = sqlite3.connect(db_path)
    try:
        out = {
            t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            for t in ("readings", "processing_ledger", "smart_logic_decisions",
                      "smart_logic_alerts", "control_commands")
        }
        out["e_used_wh"] = conn.execute(
            "SELECT state_json FROM smart_logic_state WHERE shop_id = 1"
        ).fetchone()
        out["e_used_wh"] = (json.loads(out["e_used_wh"][0])["state"]
                            ["budget"]["e_used_wh"]
                            if out["e_used_wh"] else 0.0)
        return out
    finally:
        conn.close()


def _ledger_row(db_path, msg_key):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute("SELECT * FROM processing_ledger WHERE msg_key = ?",
                            (msg_key,)).fetchone()
    finally:
        conn.close()


def _msg_key(body):
    return (f"reading:{body['shop_id']}:{body['sequence_number']}:"
            f"{body['timestamp']}")


STAGES = ("reading.before_insert", "reading.after_insert", "engine.compute",
          "decision.persist", "alerts.persist", "ledger.complete")


# ---------------------------------------------------------------------------
# Transient faults: full rollback, nothing persisted, retry replays cleanly
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("stage", STAGES)
def test_transient_fault_rolls_back_everything_and_retry_completes(
        client, sm, db_path, stage):
    faults.arm(stage, category="transient")
    resp, body = post_reading(client)
    assert resp.status_code == 500, \
        f"transient fault at {stage} must surface a database error"
    assert "ok" not in resp.get_json(), "never a false success"

    # NOTHING was persisted: no reading, no ledger, no decision, no state.
    counts = _counts(db_path)
    assert counts["readings"] == 0
    assert counts["processing_ledger"] == 0
    assert counts["smart_logic_decisions"] == 0
    assert counts["e_used_wh"] == 0.0

    # Retry (fault disarmed after firing once): full processing completes.
    resp2, _ = post_reading(client)
    assert resp2.status_code == 201
    assert resp2.get_json()["smart_logic"] == "processed"
    counts2 = _counts(db_path)
    assert counts2["readings"] == 1
    assert counts2["smart_logic_decisions"] == 1
    row = _ledger_row(db_path, _msg_key(body))
    assert row["status"] == "PROCESSED"
    assert row["attempts"] == 1


def test_after_commit_fault_response_lost_retry_is_a_duplicate(client, sm,
                                                               db_path):
    """Crash/timeout AFTER the commit but before the HTTP response: the work
    is durable; the caller's retry must be answered from the ledger WITHOUT
    reprocessing (no double counters/energy/decisions/alerts)."""
    faults.arm("reading.after_commit")
    with pytest.raises(faults.FaultInjected):
        # response lost after COMMIT (Flask re-raises under TESTING); in
        # production this is a dropped connection -- the work IS committed.
        post_reading(client)
    counts = _counts(db_path)
    assert counts["readings"] == 1          # ...but everything is committed
    assert counts["smart_logic_decisions"] == 1
    e_after_commit = counts["e_used_wh"]

    resp2, _ = post_reading(client)
    assert resp2.status_code == 200
    assert resp2.get_json()["duplicate"] is True
    counts2 = _counts(db_path)
    assert counts2["smart_logic_decisions"] == 1, "no reprocessing"
    assert counts2["e_used_wh"] == e_after_commit, "no double energy"
    assert counts2["readings"] == 1


# ---------------------------------------------------------------------------
# Permanent faults: reading stored + ledger FAILED, recoverable, bounded
# ---------------------------------------------------------------------------
def test_permanent_engine_fault_stores_reading_and_surfaces_failure(
        client, sm, db_path):
    faults.arm("engine.compute", category="permanent")
    resp, body = post_reading(client)
    assert resp.status_code == 201
    data = resp.get_json()
    assert data["ok"] is True
    assert data["smart_logic"] == "failed", \
        "response must NOT imply Smart Logic completed"
    assert data["error_category"] == "permanent"

    counts = _counts(db_path)
    assert counts["readings"] == 1          # telemetry preserved
    assert counts["smart_logic_decisions"] == 0
    assert counts["e_used_wh"] == 0.0, "no state advanced on failed tick"
    row = _ledger_row(db_path, _msg_key(body))
    assert row["status"] == "FAILED"
    assert row["attempts"] == 1
    assert row["error_category"] == "permanent"

    # diagnostics API exposes the unfinished work
    r = client.get("/api/processing/failed")
    failed = r.get_json()["failed"]
    assert any(f["msg_key"] == _msg_key(body) for f in failed)


def test_duplicate_retry_recovers_outstanding_work_with_no_double_counting(
        client, sm, db_path):
    """The §14 core scenario: a message whose telemetry row already exists
    (stored during the failed attempt) must NOT be permanently excluded —
    the retry completes the processing exactly once."""
    faults.arm("engine.compute", category="permanent")
    resp, body = post_reading(client)
    assert resp.get_json()["smart_logic"] == "failed"

    # clean reference: same payload processed on a healthy engine advances
    # energy by a deterministic amount; measure it after recovery instead:
    resp2, _ = post_reading(client)          # duplicate -> inline recovery
    assert resp2.status_code == 200
    data = resp2.get_json()
    assert data["duplicate"] is True
    assert data["recovered"] is True
    assert data["smart_logic"] == "processed"

    counts = _counts(db_path)
    assert counts["readings"] == 1
    assert counts["smart_logic_decisions"] == 1, "processed exactly once"
    row = _ledger_row(db_path, _msg_key(body))
    assert row["status"] == "PROCESSED"
    assert row["attempts"] == 2              # failed attempt + recovery

    # energy integrated exactly once: a fresh clean DB processing the same
    # single reading must land on the same e_used value
    import tempfile
    import os as _os
    import database as _database
    saved = _database.DATABASE
    tmp_db = tempfile.mkdtemp(prefix="wsn-clean-") + "/c.db"
    _database.DATABASE = tmp_db
    try:
        _database.create_database()
        from processing import ingest_reading
        ingest_reading(body, int(time.time()), db_path=tmp_db)
        clean = _counts(tmp_db)["e_used_wh"]
    finally:
        _database.DATABASE = saved
    assert counts["e_used_wh"] == pytest.approx(clean), \
        "recovered tick must integrate energy exactly once"


def test_bounded_retry_reaches_dead_and_stops(client, sm, db_path):
    """With the fault persisting, attempts are bounded (3): then the row is
    DEAD (terminal), surfaced, and no further processing is attempted."""
    faults.arm("engine.compute", category="permanent", times=10)
    resp, body = post_reading(client)
    assert resp.get_json()["smart_logic"] == "failed"
    key = _msg_key(body)

    # retry 1 (duplicate triggers attempt 2)
    resp2, _ = post_reading(client)
    assert resp2.get_json()["smart_logic"] == "failed"
    # retry 2 -> attempt 3 -> DEAD
    resp3, _ = post_reading(client)
    assert resp3.get_json()["smart_logic"] == "failed"
    row = _ledger_row(db_path, key)
    assert row["status"] == "DEAD"
    assert row["attempts"] == 3

    # further duplicates never reprocess (bounded), surfaced honestly
    faults.clear()
    resp4, _ = post_reading(client)
    assert resp4.status_code == 200
    data = resp4.get_json()
    assert data["smart_logic"] == "failed_terminal"
    assert _ledger_row(db_path, key)["attempts"] == 3
    # decision count still zero: the message never processed successfully
    assert _counts(db_path)["smart_logic_decisions"] == 0


def test_retry_endpoint_completes_outstanding_work(client, sm, db_path):
    faults.arm("engine.compute", category="permanent")
    resp, body = post_reading(client)
    assert resp.get_json()["smart_logic"] == "failed"
    faults.clear()

    r = client.post("/api/processing/retry", json={"limit": 10})
    assert r.status_code == 200
    summary = r.get_json()
    assert summary["attempted"] == 1 and summary["processed"] == 1
    row = _ledger_row(db_path, _msg_key(body))
    assert row["status"] == "PROCESSED"
    assert _counts(db_path)["smart_logic_decisions"] == 1


def test_retry_endpoint_validation(client, sm):
    r = client.post("/api/processing/retry", json={"limit": 0})
    assert r.status_code == 422
    r = client.post("/api/processing/retry", json={"limit": 501})
    assert r.status_code == 422
    r = client.get("/api/processing/status")
    assert r.status_code == 200
    body = r.get_json()
    assert body["ledger"]["PROCESSED"] == 0


# ---------------------------------------------------------------------------
# Stale PROCESSING recovery (crash defence-in-depth) + startup behaviour
# ---------------------------------------------------------------------------
def test_stale_processing_row_is_requeued_and_reprocessed(client, sm, db_path):
    # Healthy first tick so the engine has committed state to build on.
    resp, body = post_reading(client, sequence_number=1)
    assert resp.status_code == 201
    e1 = _counts(db_path)["e_used_wh"]

    # Simulate a crash that left a stale PROCESSING row + its reading row
    # committed (mixed-writer scenario the coordinated txn prevents, but the
    # sweeper must still recover it).
    body2 = reading_body(sequence_number=2,
                         timestamp=BASE_EPOCH + 2 * 20)
    key2 = _msg_key(body2)
    conn = sqlite3.connect(db_path, isolation_level=None)
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("""
        INSERT OR IGNORE INTO readings (shop_id, sequence_number, timestamp,
            customers, current_a, power_w, temperature_c, humidity_pct,
            mq135_raw_adc, fan_level, received_at)
        VALUES (1, 2, ?, 3, 1.234, 14.808, 24.6, 51.2, 1823, NULL, 1)
    """, (body2["timestamp"],))
    conn.execute("""
        INSERT INTO processing_ledger (msg_key, kind, shop_id, status,
            payload_json, received_at, started_at, attempts)
        VALUES (?, 'reading', 1, 'PROCESSING', ?, ?, ?, 1)
    """, (key2, json.dumps(body2), BASE_EPOCH + 45, time.time() - 10_000))
    conn.execute("COMMIT")
    conn.close()

    moved = __import__("processing").recover_stale_processing(db_path)
    assert moved == 1
    row = _ledger_row(db_path, key2)
    assert row["status"] == "RETRY_PENDING"

    summary = __import__("processing").retry_failed_messages(
        limit=5, db_path=db_path)
    assert summary["processed"] == 1
    row = _ledger_row(db_path, key2)
    assert row["status"] == "PROCESSED"
    counts = _counts(db_path)
    assert counts["smart_logic_decisions"] == 2
    assert counts["e_used_wh"] > e1, "recovered tick integrated energy once"


# ---------------------------------------------------------------------------
# Concurrency + node-status paths
# ---------------------------------------------------------------------------
def test_concurrent_duplicate_posts_cause_exactly_one_processing(client, sm,
                                                                 db_path):
    results = []
    barrier = threading.Barrier(2)

    def worker():
        import app as app_mod
        with app_mod.app.test_client() as c:
            barrier.wait()
            body = reading_body(sequence_number=77,
                                timestamp=BASE_EPOCH + 77 * 20)
            r = c.post("/api/readings", json=body)
            results.append((r.status_code, r.get_json()))

    t1, t2 = threading.Thread(target=worker), threading.Thread(target=worker)
    t1.start(); t2.start(); t1.join(); t2.join()

    codes = sorted(code for code, _ in results)
    assert codes == [200, 201], "exactly one fresh accept + one duplicate"
    counts = _counts(db_path)
    assert counts["readings"] == 1
    assert counts["processing_ledger"] == 1
    assert counts["smart_logic_decisions"] == 1
    row = conn = sqlite3.connect(db_path)
    n = conn.execute("SELECT COUNT(*) FROM processing_ledger "
                     "WHERE status='PROCESSED'").fetchone()[0]
    conn.close()
    assert n == 1


def test_node_status_transient_rollback_then_retry(client, sm, db_path):
    faults.arm("node_status.before_insert", category="transient")
    r = client.post("/api/node_status",
                    json={"shop_id": 2, "status": "OFFLINE",
                          "event_at": BASE_EPOCH + 900})
    assert r.status_code == 500
    counts = _counts(db_path)
    assert counts["readings"] == 0
    conn = sqlite3.connect(db_path)
    n = conn.execute("SELECT COUNT(*) FROM node_status").fetchone()[0]
    a = conn.execute("SELECT COUNT(*) FROM smart_logic_alerts").fetchone()[0]
    conn.close()
    assert n == 0 and a == 0, "nothing persisted on transient failure"

    r2 = client.post("/api/node_status",
                     json={"shop_id": 2, "status": "OFFLINE",
                           "event_at": BASE_EPOCH + 900})
    assert r2.status_code == 201
    conn = sqlite3.connect(db_path)
    n = conn.execute("SELECT COUNT(*) FROM node_status").fetchone()[0]
    a = conn.execute(
        "SELECT COUNT(*) FROM smart_logic_alerts WHERE rule_id = 'D10'"
    ).fetchone()[0]
    conn.close()
    assert n == 1 and a == 1, "retry persists the status AND its D10 alert"


def test_node_status_permanent_failure_stored_and_recoverable(client, sm,
                                                              db_path):
    faults.arm("engine.compute", category="permanent")
    r = client.post("/api/node_status",
                    json={"shop_id": 2, "status": "OFFLINE",
                          "event_at": BASE_EPOCH + 950})
    assert r.status_code == 201
    assert r.get_json()["smart_logic"] == "failed"
    conn = sqlite3.connect(db_path)
    n = conn.execute("SELECT COUNT(*) FROM node_status").fetchone()[0]
    a = conn.execute("SELECT COUNT(*) FROM smart_logic_alerts").fetchone()[0]
    conn.close()
    assert n == 1, "status row preserved"
    assert a == 0, "no alert persisted for the failed processing"
    key = f"node_status:2:OFFLINE:{BASE_EPOCH + 950}"
    assert _ledger_row(db_path, key)["status"] == "FAILED"

    faults.clear()
    r2 = client.post("/api/node_status",
                     json={"shop_id": 2, "status": "OFFLINE",
                           "event_at": BASE_EPOCH + 950})
    assert r2.status_code == 200
    assert r2.get_json()["recovered"] is True
    conn = sqlite3.connect(db_path)
    a = conn.execute(
        "SELECT COUNT(*) FROM smart_logic_alerts WHERE rule_id = 'D10'"
    ).fetchone()[0]
    conn.close()
    assert a == 1, "recovery completed the pending offline alert"


# ---------------------------------------------------------------------------
# Auto-mode outbox: retried processing must never double-issue commands
# ---------------------------------------------------------------------------
def test_auto_mode_command_not_duplicated_on_retry(client, sm, db_path,
                                                   monkeypatch):
    monkeypatch.setenv("WSN_SM_MODE", "auto_command")
    monkeypatch.setenv("WSN_SM_FAN_VERIFIED", "1")
    import smart_logic_adapter
    smart_logic_adapter.adapter_for(db_path)   # rebuild singleton w/ env

    # drive prolonged safety heat until a command is issued
    issued_seq = None
    for i in range(1, 17):
        resp, body = post_reading(client, temperature_c=34.0,
                                  sequence_number=i,
                                  people_in_total=0, people_out_total=0)
        assert resp.status_code == 201
        conn = sqlite3.connect(db_path)
        n = conn.execute("SELECT COUNT(*) FROM control_commands").fetchone()[0]
        conn.close()
        if n and issued_seq is None:
            issued_seq = i
    assert issued_seq is not None, "auto mode must issue a command"
    commands_after_issue = n

    # retry the issuing message: the ledger says PROCESSED, so the duplicate
    # is answered WITHOUT reprocessing -> no second command, no double state.
    resp2, _ = post_reading(client, temperature_c=34.0,
                            sequence_number=issued_seq,
                            people_in_total=0, people_out_total=0)
    assert resp2.status_code == 200
    assert resp2.get_json()["duplicate"] is True

    conn = sqlite3.connect(db_path)
    n2 = conn.execute("SELECT COUNT(*) FROM control_commands").fetchone()[0]
    conn.close()
    assert n2 == commands_after_issue, \
        "retried processing must not duplicate the issued command"


def test_outbox_command_rolls_back_with_transaction(client, sm, db_path,
                                                    monkeypatch):
    """A fault after command creation but before commit must roll the command
    back together with the decision (atomic outbox)."""
    monkeypatch.setenv("WSN_SM_MODE", "auto_command")
    monkeypatch.setenv("WSN_SM_FAN_VERIFIED", "1")
    import smart_logic_adapter
    smart_logic_adapter.adapter_for(db_path)

    # get to the issuing tick with faults armed at ledger.complete (fires
    # after the outbox insert, before commit) for the first 2 attempts
    faults.arm("ledger.complete", category="transient", times=1)
    issued = False
    for i in range(1, 20):
        resp, _ = post_reading(client, temperature_c=34.0,
                               sequence_number=i,
                               people_in_total=0, people_out_total=0)
        if resp.status_code == 500:
            counts = _counts(db_path)
            assert counts["control_commands"] == 0, \
                "command must roll back with the transaction"
            assert counts["smart_logic_decisions"] == 0
            continue
        conn = sqlite3.connect(db_path)
        n = conn.execute("SELECT COUNT(*) FROM control_commands").fetchone()[0]
        conn.close()
        if n:
            issued = True
            break
    assert issued, "after the fault is consumed, processing issues a command"
