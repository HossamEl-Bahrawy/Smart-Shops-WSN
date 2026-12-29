"""faults.py — deterministic failure-injection points for the ingestion path.

Production code that is INERT unless a fault is explicitly armed. Used by the
failure-injection test suite (backend/tests/test_processing_recovery.py) to
simulate crashes/failures at exact stages of the processing workflow without
monkeypatching internal functions.

Security note: faults can only be armed from in-process Python (tests/scripts).
There is deliberately NO HTTP route that arms faults.

Usage:
    import faults
    faults.arm("alerts.persist")                       # one-shot transient
    faults.arm("engine.compute", category="permanent") # one-shot permanent
    faults.arm("decision.persist", times=3)            # fires 3 times
    ...
    faults.clear()                                     # disarm everything

Fault categories (MASTER prompt §6):
    transient  — infrastructure-style failure (SQLite busy, disk, connection).
                 The ingestion transaction is ROLLED BACK and the API returns
                 500; a client retry replays the whole transaction.
    permanent  — processing-style failure (bug in Smart Logic, bad state).
                 The transaction is rolled back, then the reading and a FAILED
                 ledger row are committed in a dedicated failure transaction;
                 recovery happens through bounded retries, never silently.
"""

from __future__ import annotations

import threading

# Every stage of the coordinated ingestion transaction that a failure can be
# injected into. Order mirrors execution order for the reading path:
#   before_insert -> after_insert -> engine.compute -> decision.persist ->
#   alerts.persist -> outbox.command (auto mode only) -> ledger.complete ->
#   [COMMIT] -> after_commit
# and for the node-status path:
#   node_status.before_insert -> engine.compute -> decision.persist ->
#   alerts.persist -> ledger.complete -> [COMMIT] -> node_status.after_commit
# plus shared recovery stages: failure.record, recover.sweep.
KNOWN_POINTS = (
    "reading.before_insert",
    "reading.after_insert",
    "engine.compute",
    "decision.persist",
    "alerts.persist",
    "outbox.command",
    "ledger.complete",
    "reading.after_commit",
    "node_status.before_insert",
    "node_status.after_commit",
    "failure.record",
    "recover.sweep",
)

CATEGORIES = ("transient", "permanent")


class FaultInjected(Exception):
    """Raised at an armed fault point. Carries the configured category."""

    def __init__(self, point: str, category: str, message: str = ""):
        self.point = point
        self.category = category if category in CATEGORIES else "transient"
        self.message = message or f"injected fault at {point}"
        super().__init__(f"[{self.category}] {self.message}")


_lock = threading.Lock()
_armed: dict[str, dict] = {}


def arm(point: str, category: str = "transient", times: int = 1,
        message: str = "") -> None:
    """Arm a one-or-more-shot fault at `point`."""
    if point not in KNOWN_POINTS:
        raise ValueError(f"unknown fault point: {point} (known: {KNOWN_POINTS})")
    if category not in CATEGORIES:
        raise ValueError(f"category must be one of {CATEGORIES}")
    with _lock:
        _armed[point] = {"category": category, "times": max(1, int(times)),
                         "message": message}


def check(point: str) -> None:
    """Raise FaultInjected if a fault is armed at `point` (one-shot decrement).

    Called inline at the exact injection stages of backend/processing.py.
    """
    with _lock:
        cfg = _armed.get(point)
        if cfg is None:
            return
        cfg["times"] -= 1
        if cfg["times"] <= 0:
            _armed.pop(point, None)
    raise FaultInjected(point, cfg["category"], cfg.get("message", ""))


def armed(point: str | None = None) -> dict:
    """Inspect armed faults (for tests/diagnostics)."""
    with _lock:
        if point is not None:
            cfg = _armed.get(point)
            return dict(cfg) if cfg else {}
        return {p: dict(c) for p, c in _armed.items()}


def clear() -> None:
    """Disarm every fault."""
    with _lock:
        _armed.clear()
