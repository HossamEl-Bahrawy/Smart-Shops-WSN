"""events.py — in-process pub/sub hub for dashboard Server-Sent Events (SSE).

Phase 2 final integration (2026-10-22, MASTER §13). Design decisions:

* IN-PROCESS ONLY. No broker, no extra service (MASTER §13: do not introduce
  Socket.IO or a message broker merely to imitate a reference project). The
  Flask process is the single writer of the SQLite database, so an in-process
  hub sees every committed change that originates here.
* PUBLISH-AFTER-COMMIT. Callers invoke publish() only after the relevant
  SQLite transaction has COMMITTED, so an event can never announce data that
  later rolls back. A crash between commit and publish loses one notification
  (never invents one); clients recover via the periodic safety poll.
* BOUNDED MEMORY. Every subscriber has a bounded queue. A slow consumer that
  falls behind has its queue drained and receives a `snapshot.refresh` hint
  instead of unbounded buffered events (safe slow-consumer policy).
* STABLE EVENT IDS. A process-wide monotonic counter stamps every event;
  browsers see `id:` lines and can detect missed events after reconnect.
* EVENT-TYPE VALIDATION. publish() rejects unknown event types so a typo in a
  hook cannot inject an undefined stream into clients.

Event contract (JSON payloads, all times unix seconds):
  telemetry.new       {shop_id, reading_id, received_at, duplicate}
  decision.new        {shop_id, decision_id, tick_ts}
  alert.changed       {shop_id, alert_id, status, severity, rule_id}
  node.status         {shop_id, status, event_at}
  command.changed     {shop_id, command_id, status, fan_level}
  processing.changed  {}   (ledger counts may have changed; UI re-polls status)
  occupancy.changed   {shop_id, traffic_status, current_occupancy,           
                       peak_transition}  (additive 2026-12-04, Module A)
  fanlogic.changed    {shop_id, decision_status, matched_rule,               
                       recommended_fan_level, recommended_pwm,               
                       execution_mode}  (additive 2026-12-04, Module B)
  ormax.changed       {shop_id, prediction_status, ormax_fan_level,
                       baseline_fan_level, agreement, execution_mode}
                       (additive 2026-12-04, OrMax Shadow Engine)
  power.changed       {shop_id, verdict, active_anomalies,                   
                       measured_wh_total}                                    
                       (additive 2026-12-04, Module 3 power intelligence)
  snapshot.refresh    {}   (reconnect hint / slow-consumer fallback hint)
"""

from __future__ import annotations

import json
import queue
import threading

EVENT_TYPES = (
    "telemetry.new",
    "decision.new",
    "alert.changed",
    "node.status",
    "command.changed",
    "processing.changed",
    "occupancy.changed",   # additive 2026-12-04 (Occupancy Intelligence)
    "fanlogic.changed",   # additive 2026-12-04 (Rule-Based Fan Logic)
    "ormax.changed",      # additive 2026-12-04 (OrMax Shadow Engine)
    "power.changed",      # additive 2026-12-04 (Module 3 power intelligence)
    "snapshot.refresh",
)

# Per-subscriber bound. A dashboard that cannot keep up (suspended tab,
# stalled network) gets its backlog collapsed into a single refresh hint
# rather than buffering unbounded memory in the server process.
MAX_QUEUE_DEPTH = 64

_lock = threading.Lock()
_subscribers: list["queue.Queue[dict]"] = []
_seq = 0


def publish(event_type: str, payload: dict | None = None) -> int:
    """Publish one event to all current subscribers (non-blocking).

    Returns the assigned sequence id. Unknown event types raise ValueError —
    a programming error that must surface in tests, never reach the stream.
    This function never blocks on a slow subscriber and never raises on a
    full queue (the slow-consumer policy handles that internally).
    """
    if event_type not in EVENT_TYPES:
        raise ValueError(f"unknown event type: {event_type!r}")
    global _seq
    body = json.dumps(payload or {}, separators=(",", ":"))
    with _lock:
        _seq += 1
        event = {"id": _seq, "type": event_type, "data": body}
        dead: list[queue.Queue] = []
        for q in _subscribers:
            try:
                q.put_nowait(event)
            except queue.Full:
                # Slow consumer: drop the backlog, keep the subscriber, and
                # append a refresh hint so the client re-syncs via snapshot.
                try:
                    while True:
                        q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait({"id": event["id"], "type": "snapshot.refresh",
                                  "data": "{}"})
                except queue.Full:  # pragma: no cover - queue was just drained
                    dead.append(q)
            except Exception:  # pragma: no cover - defensive
                dead.append(q)
        for q in dead:
            try:
                _subscribers.remove(q)
            except ValueError:
                pass
    return event["id"]


def subscribe() -> queue.Queue:
    """Register a new subscriber queue (SSE handler calls this)."""
    q: queue.Queue = queue.Queue(maxsize=MAX_QUEUE_DEPTH)
    with _lock:
        _subscribers.append(q)
    return q


def unsubscribe(q: queue.Queue) -> None:
    """Remove a subscriber queue (client disconnected)."""
    with _lock:
        try:
            _subscribers.remove(q)
        except ValueError:
            pass


def subscriber_count() -> int:
    with _lock:
        return len(_subscribers)


def last_event_id() -> int:
    with _lock:
        return _seq
