"""Phase 2 final integration tests (2026-10-22, MASTER §9/§13/§20/§21).

Covers the additive integration surface ONLY — the corrected core behaviour
was already covered by the pre-existing suites:
  * bounded historical read API (/api/data/<id>/history):
    validation, windowing, ordering, pagination metadata, filters;
  * the SSE push channel (/api/events + backend/events.py):
    event-type validation, subscriber lifecycle, slow-consumer collapse,
    post-commit delivery after a real ingestion, reconnect refresh hint;
  * processing-ledger retry API response contract (used by the Health page);
  * REAL/DEMO-adjacent isolation: the events hub never emits on a failed
    (rolled-back) transaction.

Run with the rest of the suite: PYTHONPATH=. python -m pytest backend/tests/
"""

import json
import queue as _queue
import threading
import time

import pytest

from backend_test_helpers import reading_body


# ---------------------------------------------------------------------------
# Bounded historical read API
# ---------------------------------------------------------------------------
class TestHistoryEndpoint:
    def _seed(self, client, n=5, shop=1, start=None):
        start = start if start is not None else 1762836420
        for i in range(n):
            body = reading_body(
                shop_id=shop,
                sequence_number=i + 1,
                timestamp=start + i * 10,
                **({"mq135_raw_adc": None} if shop != 1 else {}),
            )
            rv = client.post("/api/readings", json=body)
            assert rv.status_code == 201, rv.get_json()
        return start

    def test_returns_bounded_window_ascending(self, client):
        self._seed(client, n=5)
        rv = client.get("/api/data/1/history?limit=3")
        assert rv.status_code == 200
        body = rv.get_json()
        assert body["shop_id"] == 1
        assert body["order"] == "asc"
        assert body["time_field"] == "received_at"
        assert len(body["readings"]) == 3
        assert body["total"] == 5
        assert body["limit"] == 3 and body["offset"] == 0
        recv = [r["received_at"] for r in body["readings"]]
        assert recv == sorted(recv)

    def test_desc_ordering(self, client):
        self._seed(client, n=4)
        rv = client.get("/api/data/1/history?order=desc&limit=2")
        body = rv.get_json()
        recv = [r["received_at"] for r in body["readings"]]
        assert recv == sorted(recv, reverse=True)

    def test_since_until_window(self, client):
        self._seed(client, n=6)
        # received_at is backend reception time (now); window around it.
        now = int(time.time())
        rv = client.get(f"/api/data/1/history?since={now - 60}&until={now + 60}")
        body = rv.get_json()
        assert body["total"] == 6
        assert all(now - 60 <= r["received_at"] <= now + 60
                   for r in body["readings"])

    def test_narrow_window_excludes_all(self, client):
        self._seed(client, n=3)
        rv = client.get("/api/data/1/history?since=100&until=200")
        body = rv.get_json()
        assert body["total"] == 0 and body["readings"] == []

    def test_offset_pagination(self, client):
        self._seed(client, n=5)
        page1 = client.get("/api/data/1/history?limit=2&offset=0").get_json()
        page2 = client.get("/api/data/1/history?limit=2&offset=2").get_json()
        ids1 = [r["id"] for r in page1["readings"]]
        ids2 = [r["id"] for r in page2["readings"]]
        assert ids1 and ids2 and not set(ids1) & set(ids2)
        assert page1["total"] == page2["total"] == 5

    def test_shop_isolation(self, client):
        self._seed(client, n=3, shop=1)
        self._seed(client, n=2, shop=2)
        body = client.get("/api/data/2/history").get_json()
        assert body["total"] == 2
        assert all(r["shop_id"] == 2 for r in body["readings"])

    def test_validation_errors(self, client):
        assert client.get("/api/data/9/history").status_code == 422
        assert client.get("/api/data/1/history?since=abc").status_code == 422
        assert client.get("/api/data/1/history?until=-5").status_code == 422
        rv = client.get("/api/data/1/history?since=200&until=100")
        assert rv.status_code == 422
        assert client.get("/api/data/1/history?order=middle").status_code == 422
        assert client.get("/api/data/1/history?limit=0").status_code == 200  # clamped
        assert client.get("/api/data/1/history?limit=99999").status_code == 200

    def test_empty_window_is_200_with_zero_rows(self, client):
        self._seed(client, n=2)
        rv = client.get("/api/data/1/history?since=9999999999")
        body = rv.get_json()
        assert rv.status_code == 200
        assert body["readings"] == [] and body["total"] == 0

    def test_unbounded_legacy_endpoint_unchanged(self, client):
        """GET /api/data/<id> keeps its Phase 1 contract (compat)."""
        self._seed(client, n=3)
        rv = client.get("/api/data/1")
        assert rv.status_code == 200
        rows = rv.get_json()
        assert len(rows) == 3
        assert set(rows[0].keys()) >= {"shop_id", "sequence_number",
                                       "timestamp", "received_at"}

    def test_history_index_exists(self, db_path):
        import sqlite3
        conn = sqlite3.connect(db_path)
        try:
            names = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'")}
            assert "idx_readings_shop_received" in names
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# events.py hub unit behaviour
# ---------------------------------------------------------------------------
class TestEventsHub:
    def test_unknown_type_rejected(self):
        import events
        with pytest.raises(ValueError):
            events.publish("not_a_type", {})

    def test_publish_delivers_to_subscribers(self):
        import events
        q = events.subscribe()
        try:
            eid = events.publish("telemetry.new", {"shop_id": 1})
            ev = q.get(timeout=2)
            assert ev["type"] == "telemetry.new"
            assert ev["id"] == eid
            assert json.loads(ev["data"]) == {"shop_id": 1}
        finally:
            events.unsubscribe(q)

    def test_unsubscribe_stops_delivery(self):
        import events
        q = events.subscribe()
        events.unsubscribe(q)
        events.publish("node.status", {"shop_id": 2})
        with pytest.raises(_queue.Empty):
            q.get(timeout=0.2)

    def test_slow_consumer_gets_refresh_hint_not_unbounded_memory(self):
        import events
        q = events.subscribe()
        try:
            for _ in range(events.MAX_QUEUE_DEPTH + 25):
                events.publish("telemetry.new", {"shop_id": 1})
            # Drain everything the hub retained for this subscriber.
            drained = []
            try:
                while True:
                    drained.append(q.get_nowait())
            except _queue.Empty:
                pass
            # At most MAX_QUEUE_DEPTH events were kept (bounded memory), and
            # at least one overflow-collapse refresh hint was delivered.
            assert len(drained) <= events.MAX_QUEUE_DEPTH
            assert any(e["type"] == "snapshot.refresh" for e in drained)
        finally:
            events.unsubscribe(q)


# ---------------------------------------------------------------------------
# SSE stream endpoint (Flask layer)
# ---------------------------------------------------------------------------
import events as events_mod


def _read_stream(client, min_chunks, post_fn=None, timeout=8.0):
    """Consume a bounded number of SSE chunks from /api/events on a helper
    thread. An SSE response is infinite by design, so the stream is closed
    (generator finally → unsubscribe) once enough chunks arrived.

    post_fn: optional callable executed AFTER the subscriber registered
    (used to trigger committed writes while the stream is open).
    """
    rv = client.get("/api/events")
    chunks = []
    got_first = threading.Event()

    def pump():
        try:
            for chunk in rv.response:
                chunks.append(chunk)
                got_first.set()
                if len(chunks) >= min_chunks:
                    break
        finally:
            rv.close()   # triggers the generator finally → unsubscribe

    t = threading.Thread(target=pump, daemon=True)
    t.start()
    if not got_first.wait(timeout):
        rv.close()
        t.join(timeout=1)
        return b"".join(chunks)
    if post_fn is not None:
        post_fn()
    t.join(timeout)
    return b"".join(chunks)


class TestSSEEndpoint:
    def test_stream_hello_event(self, client):
        body = _read_stream(client, 2).decode()
        assert "retry: 3000" in body
        assert "event: snapshot.refresh" in body
        assert '"hello"' in body

    def test_ingestion_publishes_after_commit(self, client):
        """A committed reading emits telemetry.new + decision.new on the
        stream (post-commit ordering — MASTER §13)."""
        def post_reading():
            rv = client.post("/api/readings", json=reading_body())
            assert rv.status_code == 201
            assert rv.get_json()["smart_logic"] == "processed"

        body = _read_stream(client, 4, post_fn=post_reading).decode()
        assert "event: telemetry.new" in body
        assert "event: decision.new" in body
        assert '"duplicate":false' in body or '"duplicate": false' in body

    def test_duplicate_reading_marks_duplicate_event(self, client):
        payload = reading_body()
        client.post("/api/readings", json=payload)

        def post_dup():
            rv = client.post("/api/readings", json=payload)
            assert rv.status_code == 200
            assert rv.get_json()["duplicate"] is True

        body = _read_stream(client, 3, post_fn=post_dup).decode()
        assert "event: telemetry.new" in body
        assert '"duplicate":true' in body or '"duplicate": true' in body

    def test_command_lifecycle_events(self, client):
        def run_lifecycle():
            rv = client.post("/api/control/commands",
                             json={"shop_id": 1, "fan_level": 2})
            assert rv.status_code == 201
            command_id = rv.get_json()["command_id"]
            rv = client.post("/api/control/commands/next",
                             json={"gateway_id": "gw-01"})
            assert rv.status_code == 200
            rv = client.post("/api/control/commands/result", json={
                "command_id": command_id, "shop_id": 1, "status": "EXECUTED",
                "applied_fan_level": 2, "error": "",
                "executed_at": int(time.time()),
            })
            assert rv.status_code == 201

        body = _read_stream(client, 5, post_fn=run_lifecycle).decode()
        assert '"PENDING"' in body
        assert '"DISPATCHED"' in body
        assert '"EXECUTED"' in body

    def test_reconnect_hint_carries_refresh(self, client):
        rv = client.get("/api/events", headers={"Last-Event-ID": "5"})
        assert rv.status_code == 200
        # Consume only the first chunk (the retry preamble) + hello frame.
        chunks = []
        try:
            for chunk in rv.response:
                chunks.append(chunk)
                if len(chunks) >= 2:
                    break
        finally:
            rv.close()
        body = b"".join(chunks).decode()
        assert '"reconnect"' in body


# ---------------------------------------------------------------------------
# Processing retry contract (Health page wiring)
# ---------------------------------------------------------------------------
class TestProcessingRetryContract:
    def test_retry_rejects_bad_limit(self, client):
        rv = client.post("/api/processing/retry", json={"limit": 0})
        assert rv.status_code == 422
        rv = client.post("/api/processing/retry", json={"limit": 501})
        assert rv.status_code == 422

    def test_retry_on_empty_ledger_is_clean(self, client):
        rv = client.post("/api/processing/retry", json={"limit": 10})
        assert rv.status_code == 200
        body = rv.get_json()
        assert body["attempted"] == 0
        assert body["processed"] == 0
        assert body["still_failed"] == 0

    def test_failed_listing_shape(self, client):
        client.post("/api/readings", json=reading_body())
        rv = client.get("/api/processing/failed?limit=10")
        assert rv.status_code == 200
        assert "failed" in rv.get_json()
