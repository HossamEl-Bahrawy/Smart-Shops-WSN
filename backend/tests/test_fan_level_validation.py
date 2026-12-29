"""Fan-level validation and three-state dispatch consistency (backend boundary).

The whole control pipeline must treat ``fan_level`` as the executable PWM
level 0..2 (0=OFF, 1=MEDIUM, 2=HIGH) — the Node firmware contract
(ControlContract.h / FanController.h). Invalid values are REJECTED with the
existing error conventions, never silently converted to another state; auto
dispatch must enqueue exactly the level the Smart Logic selected; and
recommendation-only mode must persist decisions while never enqueueing
commands (MASTER §6.5 posture preserved).
"""

import sqlite3

import pytest

from backend_test_helpers import BASE_EPOCH, reading_body

VALID_LEVELS = (0, 1, 2)
# -1 / 3 / 4 out of range; "2" wrong type; None missing; True/False are ints in
# Python but NOT fan levels; floats are not PWM levels either.
INVALID_LEVELS = (-1, 3, 4, "2", None, True, False, 1.5, "high", [2])


@pytest.fixture()
def sm(client):
    """Adapter bound to the current test database (same pattern as
    test_smart_logic_integration.py)."""
    import app
    import smart_logic_adapter
    return smart_logic_adapter.adapter_for(app.DATABASE)


def _command_count(db_path):
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute("SELECT COUNT(*) FROM control_commands").fetchone()[0]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Validation at the command-creation boundary (service + outbox)
# ---------------------------------------------------------------------------
def test_create_fan_command_service_rejects_invalid_levels(client, db_path):
    from control_service import CommandCreationError, create_fan_command

    for bad in INVALID_LEVELS:
        with pytest.raises(CommandCreationError):
            create_fan_command(1, bad)
    # shop_id validation unchanged while we are here
    for bad_shop in (0, 4, None, True, "1"):
        with pytest.raises(CommandCreationError):
            create_fan_command(bad_shop, 2)
    assert _command_count(db_path) == 0, "rejected levels must not be queued"


def test_create_fan_command_service_accepts_all_valid_levels(client, db_path):
    """0..2 enqueue exactly as given; booleans/strings never pass as ints."""
    from control_service import create_fan_command

    for level in VALID_LEVELS:
        cmd = create_fan_command(3, level)
        assert cmd["fan_level"] == level and cmd["status"] == "PENDING"
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT fan_level FROM control_commands ORDER BY id").fetchall()
        state = conn.execute(
            "SELECT last_requested_fan_level FROM shop_fan_state "
            "WHERE shop_id = 3").fetchone()[0]
    finally:
        conn.close()
    assert [r[0] for r in rows] == [0, 1, 2]
    assert state == 2


def test_create_fan_command_on_conn_rejects_invalid_levels(client, db_path):
    """The engine's durable-outbox path enforces the SAME 0..2 contract."""
    from processing import create_fan_command_on_conn

    conn = sqlite3.connect(db_path)
    try:
        for bad in INVALID_LEVELS:
            with pytest.raises(ValueError):
                create_fan_command_on_conn(conn, 1, bad)
        for bad_shop in (0, 4, None, True, "1"):
            with pytest.raises(ValueError):
                create_fan_command_on_conn(conn, bad_shop, 2)
        conn.rollback()
    finally:
        conn.close()
    assert _command_count(db_path) == 0


def test_control_command_api_rejects_invalid_level_matrix(client, db_path):
    """HTTP boundary keeps its 422 convention for every invalid shape."""
    for bad in INVALID_LEVELS:
        r = client.post("/api/control/commands",
                        json={"shop_id": 1, "fan_level": bad})
        assert r.status_code == 422, f"fan_level={bad!r} must be rejected"
    assert _command_count(db_path) == 0


# ---------------------------------------------------------------------------
# Auto-command mode: the queued level is the executable PWM level
# ---------------------------------------------------------------------------
def _drive_auto_mode(client, monkeypatch, temperature_c, n=16, start_seq=1):
    monkeypatch.setenv("WSN_SM_MODE", "auto_command")
    monkeypatch.setenv("WSN_SM_FAN_VERIFIED", "1")
    import app
    import smart_logic_adapter
    smart_logic_adapter.adapter_for(app.DATABASE)   # rebind picks env next engine
    for i in range(start_seq, start_seq + n):
        body = reading_body(temperature_c=temperature_c, sequence_number=i,
                            current_a=0.28, people_in_total=0,
                            people_out_total=0,
                            timestamp=BASE_EPOCH + i * 20)
        r = client.post("/api/readings", json=body)
        assert r.status_code == 201


def _command_rows(db_path):
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(
            "SELECT shop_id, fan_level, status FROM control_commands").fetchall()
    finally:
        conn.close()


def test_auto_mode_safety_heat_enqueues_level_2(client, sm, db_path,
                                                monkeypatch):
    _drive_auto_mode(client, monkeypatch, temperature_c=34.0)
    rows = _command_rows(db_path)
    assert rows, "auto mode must enqueue commands via the existing queue"
    assert all(r[2] == "PENDING" for r in rows), "gateway not polled yet"
    # safety heat -> HIGH (2): dispatched as 2, never collapsed to 1
    assert all(r[1] == 2 for r in rows), \
        f"expected fan_level 2 rows, got {rows}"


def test_auto_mode_thermal_enqueues_medium_level_1(client, sm, db_path,
                                                  monkeypatch):
    _drive_auto_mode(client, monkeypatch, temperature_c=28.5)
    rows = _command_rows(db_path)
    assert rows, "thermal escalation must enqueue a command in auto mode"
    assert all(r[1] == 1 for r in rows), \
        f"MEDIUM level 1 must be dispatched as 1, got {rows}"
    conn = sqlite3.connect(db_path)
    try:
        requested = conn.execute(
            "SELECT last_requested_fan_level FROM shop_fan_state "
            "WHERE shop_id = 1").fetchone()[0]
    finally:
        conn.close()
    assert requested == 1


def test_auto_mode_gate_failure_enqueues_nothing(client, sm, db_path,
                                                 monkeypatch):
    """auto_command WITHOUT WSN_SM_FAN_VERIFIED=1: gate S4 fails -> decisions
    are recorded as BLOCKED_S4 and zero commands appear."""
    monkeypatch.setenv("WSN_SM_MODE", "auto_command")
    monkeypatch.delenv("WSN_SM_FAN_VERIFIED", raising=False)
    import app
    import smart_logic_adapter
    smart_logic_adapter.adapter_for(app.DATABASE)
    for i in range(1, 17):
        body = reading_body(temperature_c=34.0, sequence_number=i,
                            current_a=0.28, people_in_total=0,
                            people_out_total=0,
                            timestamp=BASE_EPOCH + i * 20)
        assert client.post("/api/readings", json=body).status_code == 201
    assert _command_rows(db_path) == []
    recs = sm.query_decisions(shop_id=1, limit=1)
    assert recs and recs[0]["decision"]["feasible_command"]["action"] \
        == "BLOCKED_S4"


# ---------------------------------------------------------------------------
# Recommendation-only mode: persisted decisions, zero commands
# ---------------------------------------------------------------------------
def test_recommendation_only_persists_decisions_never_commands(client, sm,
                                                               db_path):
    for i in range(1, 13):
        body = reading_body(temperature_c=34.0, sequence_number=i,
                            current_a=0.28, people_in_total=0,
                            people_out_total=0,
                            timestamp=BASE_EPOCH + i * 20)
        assert client.post("/api/readings", json=body).status_code == 201
    recs = sm.query_decisions(shop_id=1)
    assert recs, "decisions must be persisted in recommendation-only mode"
    decision = recs[0]["decision"]
    assert decision["mode"] == "recommendation_only"
    # prolonged safety heat evaluates to the executable HIGH level (2)
    assert decision["desired_action"]["fan_level"] == 2
    assert decision["feasible_command"]["target_state"]["fan"] == 2
    assert decision["feasible_command"]["action"] in (
        "RECOMMENDATION", "RECOMMENDATION_ACTIVE")
    assert _command_count(db_path) == 0, \
        "recommendation-only mode must never enqueue fan commands"


# ---------------------------------------------------------------------------
# SSE event contract: the announced fan level is the executable level
# ---------------------------------------------------------------------------
def test_command_changed_sse_carries_executable_level(client, sm, db_path,
                                                      monkeypatch):
    """The outbox SSE event must announce the EXECUTABLE PWM level the
    engine selected (target_state.fan), not the raw desired level."""
    import json as _json
    import queue as _queue

    import events
    monkeypatch.setenv("WSN_SM_MODE", "auto_command")
    monkeypatch.setenv("WSN_SM_FAN_VERIFIED", "1")
    import app
    import smart_logic_adapter
    smart_logic_adapter.adapter_for(app.DATABASE)
    q = events.subscribe()
    seen = []

    def _drain():
        while True:
            try:
                ev = q.get_nowait()
            except _queue.Empty:
                return
            if ev.get("type") == "command.changed":
                seen.append(_json.loads(ev["data"]))

    try:
        # drain after every post: the subscriber queue is bounded (64) and a
        # slow consumer gets its backlog collapsed into a refresh hint
        for i in range(1, 15):
            body = reading_body(temperature_c=34.0, sequence_number=i,
                                current_a=0.28, people_in_total=0,
                                people_out_total=0,
                                timestamp=BASE_EPOCH + i * 20)
            r = client.post("/api/readings", json=body)
            assert r.status_code == 201
            _drain()
        assert seen, "command.changed must be published for issued commands"
        assert all(e["fan_level"] == 2 for e in seen), seen
        assert all(e["source"] == "smart_logic" for e in seen)
        assert all(e["status"] == "PENDING" for e in seen)
    finally:
        events.unsubscribe(q)


# ---------------------------------------------------------------------------
# Supervisor-state consistency across a manual command (0..2 scale)
# ---------------------------------------------------------------------------
def test_manual_command_mirrors_executable_level_in_engine_state(client, sm):
    r = client.post("/api/control/commands",
                    json={"shop_id": 1, "fan_level": 1})
    assert r.status_code == 201
    snap = sm.state_snapshot(1)
    assert snap["commanded_fan"] == 1, \
        "manual MEDIUM must be tracked as level 1"


# ---------------------------------------------------------------------------
# Required vs executable level under an S5 shortfall (end-to-end, 2026-11-25
# review): safety heat active, budget rejects HIGH but accepts MEDIUM.
# Auto mode is enabled per-test via monkeypatched env only — the shipped
# default posture (recommendation_only) is never changed.
# ---------------------------------------------------------------------------
def _engine_need_wh(eng, sid, fan_level, led):
    """S5 system requirement (Wh) for one candidate level, computed with the
    engine's own helpers (mirrors the dispatch budget_check exactly)."""
    from smart_logic import budget as budget_mod
    shops_states = {s: {"env": eng._shop_envelope(s)} for s in eng.shops}
    p_lo, p_hi = budget_mod.system_envelope_for_state(
        shops_states, {sid: (fan_level, led)}, eng.cfg)
    return p_hi * eng.cfg.w_req_h


def _exhaust_between(eng, sid, accept_level, reject_level):
    """Inject e_used so remaining accepts `accept_level` (led=0 variant) and
    rejects every `reject_level` state (led=0 is its cheapest variant)."""
    need_ok = _engine_need_wh(eng, sid, accept_level, 0)
    need_rej = _engine_need_wh(eng, sid, reject_level, 0)
    assert need_rej > need_ok
    eng.shops[sid].budget.e_used_wh = eng.cfg.e_usable_wh - (need_ok + need_rej) / 2.0


def test_shortfall_backend_auto_enqueues_medium_not_high(client, sm, db_path,
                                                         monkeypatch):
    """Safety heat (required 2) + budget rejecting HIGH but accepting MEDIUM:
    the engine enqueues fan_level 1, the persisted decision reports the
    shortfall with the energy-budget reason, and the Dashboard-facing
    recommendation is the executable 1."""
    import app
    import smart_logic_adapter
    monkeypatch.setenv("WSN_SM_MODE", "auto_command")
    monkeypatch.setenv("WSN_SM_FAN_VERIFIED", "1")
    eng = smart_logic_adapter.adapter_for(app.DATABASE).engine
    _exhaust_between(eng, 1, accept_level=1, reject_level=2)

    issued_seq = None
    for i in range(1, 13):
        body = reading_body(temperature_c=34.0, sequence_number=i,
                            current_a=0.28, people_in_total=0,
                            people_out_total=0,
                            timestamp=BASE_EPOCH + i * 20)
        r = client.post("/api/readings", json=body)
        assert r.status_code == 201
        if _command_rows(db_path):
            issued_seq = i
            break   # stop here: further ticks keep integrating energy and a
                    # shrinking budget legitimately steps the level DOWN again
    assert issued_seq is not None, "auto mode must enqueue the affordable level"

    rows = _command_rows(db_path)
    assert all(r[1] == 1 for r in rows), \
        f"budget-blocked HIGH must dispatch MEDIUM (1), got {rows}"
    assert all(r[2] == "PENDING" for r in rows)

    dec = sm.query_decisions(shop_id=1, limit=1)[0]["decision"]
    sec = dec["feasible_command"]
    assert sec["action"] == "ISSUED"
    assert sec["target_state"]["fan"] == 1
    assert sec["executable_fan_level"] == 1
    assert sec["required_fan_level"] == 2
    sf = sec["shortfall"]
    assert sf["type"] == "ventilation"
    assert sf["required_fan_level"] == 2 and sf["executable_fan_level"] == 1
    assert sf["reason"] == "energy_budget" and sf["gate"] == "S5"
    # Dashboard-facing actionable recommendation = executable level
    assert dec["desired_action"]["fan_level"] == 1
    # required level preserved for monitoring
    assert dec["desired_action"]["required_fan_level"] == 2
    # the required HIGH ventilation is NOT described as fully satisfied
    assert sec["violations"][0] != 0
    assert any(c["gate"] == "S5" for c in dec["constraints"])


def test_shortfall_backend_all_nonzero_rejected_blocks(client, sm, db_path,
                                                       monkeypatch):
    """Budget too small for ANY nonzero level under safety heat: explicit
    BLOCKED decision, executable level None, energy-budget shortfall, and
    zero rows in the command queue."""
    import app
    import smart_logic_adapter
    monkeypatch.setenv("WSN_SM_MODE", "auto_command")
    monkeypatch.setenv("WSN_SM_FAN_VERIFIED", "1")
    eng = smart_logic_adapter.adapter_for(app.DATABASE).engine
    need_medium = _engine_need_wh(eng, 1, 1, 0)
    floor_need = _engine_need_wh(eng, 1, 0, 0)
    eng.shops[1].budget.e_used_wh = eng.cfg.e_usable_wh - min(need_medium,
                                                              floor_need) / 2.0

    for i in range(1, 11):
        body = reading_body(temperature_c=34.0, sequence_number=i,
                            current_a=0.28, people_in_total=0,
                            people_out_total=0,
                            timestamp=BASE_EPOCH + i * 20)
        assert client.post("/api/readings", json=body).status_code == 201

    assert _command_rows(db_path) == [], "blocked decision must not enqueue"
    dec = sm.query_decisions(shop_id=1, limit=1)[0]["decision"]
    sec = dec["feasible_command"]
    assert sec["action"] == "BLOCKED"
    assert sec["executable_fan_level"] is None
    assert sec["required_fan_level"] == 2
    assert sec["shortfall"]["reason"] == "energy_budget"
    assert sec["shortfall"]["gate"] == "S5"
    assert sec["shortfall"]["executable_fan_level"] is None
    assert dec["desired_action"]["required_fan_level"] == 2
    assert any(c["gate"] == "S5" for c in dec["constraints"])


# ---------------------------------------------------------------------------
# 2026-11-26 occupancy policy, end-to-end through the backend (§7): current
# customer count drives the Dashboard-facing recommendation; auto mode is
# enabled per-test via monkeypatched env only.
# ---------------------------------------------------------------------------
def test_occupancy_backend_recommendation_levels(client, sm, db_path):
    """Occupancy alone through POST /api/readings (default shadow mode):
    4 -> MEDIUM (1), 8 -> HIGH (2), 0 -> OFF; required/executable/fan_level agree."""
    expectations = ((4, 1), (8, 2), (0, 0))
    for i, (customers, expected) in enumerate(expectations, start=1):
        for t in range(1, 5):
            body = reading_body(sequence_number=t,
                                customers=customers, current_a=0.28,
                                temperature_c=24.0,
                                timestamp=BASE_EPOCH + t * 20 + i * 1000)
            assert client.post("/api/readings", json=body).status_code == 201
        dec = sm.query_decisions(shop_id=1, limit=1)[0]["decision"]
        da, ds = dec["desired_action"], dec["desired_action"]["demand_status"]
        assert ds["occupancy"]["count"] == customers
        assert ds["occupancy"]["demand_level"] == expected
        assert ds["required_fan_level"] == expected
        assert da["required_fan_level"] == expected
        assert da["fan_level"] == expected          # dashboard-facing
        assert da["executable_fan_level"] == expected
        assert da["fan_level_shortfall"] is False
        assert da["dispatchable"] is True
        assert dec["feasible_command"]["executable_fan_level"] == expected


def test_occupancy_backend_null_accepted_and_invalid_refused(
        client, sm, db_path):
    """Wire contract (2026-11-26 §6.3): `customers` stays REQUIRED but a null
    value is ACCEPTED at the boundary — the packet is processed so the valid
    temperature, ACS712 and MQ-135 fields are not lost, and the Smart Logic
    occupancy validator applies its HOLD / derived fallback to the null
    (never zero). Negative values, booleans and strings are still refused
    outright (422) so garbage counts never reach inference."""
    r = client.post("/api/readings", json=reading_body(
        sequence_number=1, customers=None, current_a=0.28,
        temperature_c=24.0, timestamp=BASE_EPOCH + 20))
    assert r.status_code == 201                     # accepted, not rejected
    # the field itself stays REQUIRED in the wire contract (absent -> 400)
    missing = reading_body(sequence_number=5, current_a=0.28,
                           temperature_c=24.0, timestamp=BASE_EPOCH + 100)
    missing.pop("customers")
    resp = client.post("/api/readings", json=missing)
    assert resp.status_code == 400
    assert b"Missing field: customers" in resp.data
    for seq, bad in ((2, -1), (3, True), (4, "8")):
        resp = client.post("/api/readings", json=reading_body(
            sequence_number=seq, customers=bad, current_a=0.28,
            temperature_c=24.0, timestamp=BASE_EPOCH + seq * 20))
        assert resp.status_code == 422
        assert b"non-negative" in resp.data
    decs = sm.query_decisions(shop_id=1)
    assert len(decs) == 1                           # only the accepted packet
    ds = decs[0]["decision"]["desired_action"]["demand_status"]["occupancy"]
    assert ds["validity"] == "unavailable"          # cold start: no anchor yet
    assert ds["count"] is None                      # never fabricated zero
    assert _command_rows(db_path) == []             # recommendation_only


def test_occupancy_backend_null_packet_keeps_baseline_and_processes_sensors(
        client, sm, db_path):
    """Requirements A+B (2026-11-26): a valid baseline (counters 100/92,
    customers=8) followed by customers=null packets — every packet is
    ACCEPTED and fully processed (temperature and ACS712 values persisted,
    decision recorded), the occupancy stays anchored at 8 and tracks the
    derived 9 after one entry, keeping the HIGH occupancy demand active."""
    r1 = client.post("/api/readings", json=reading_body(
        sequence_number=1, customers=8, current_a=0.28, temperature_c=24.0,
        people_in_total=100, people_out_total=92,
        timestamp=BASE_EPOCH + 20))
    assert r1.status_code == 201
    r2 = client.post("/api/readings", json=reading_body(
        sequence_number=2, customers=None, current_a=0.30, temperature_c=25.0,
        people_in_total=100, people_out_total=92,
        timestamp=BASE_EPOCH + 40))
    assert r2.status_code == 201                    # packet accepted, processed
    r3 = client.post("/api/readings", json=reading_body(
        sequence_number=3, customers=None, current_a=0.30, temperature_c=25.0,
        people_in_total=101, people_out_total=92,
        timestamp=BASE_EPOCH + 60))
    assert r3.status_code == 201
    decs = sm.query_decisions(shop_id=1)            # tick_ts DESC: 0 = newest
    assert len(decs) == 3
    assert decs[1]["decision"]["traffic"]["occupancy_derived"] == 8
    ov3 = decs[0]["decision"]["traffic"]
    assert ov3["occupancy_derived"] == 9            # anchor + validated deltas
    occ3 = decs[0]["decision"]["desired_action"]["demand_status"]["occupancy"]
    assert occ3["count"] == 9 and occ3["source"] == "derived"
    assert occ3["demand_level"] == 2                # HIGH occupancy demand
    da3 = decs[0]["decision"]["desired_action"]
    assert da3["required_fan_level"] == 2
    assert da3["executable_fan_level"] == 2
    assert da3["fan_level_shortfall"] is False
    # temperature and ACS712 values of the null packets were fully processed
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT sequence_number, customers, temperature_c, current_a "
            "FROM readings WHERE sequence_number IN (2, 3) "
            "ORDER BY sequence_number").fetchall()
    finally:
        conn.close()
    assert len(rows) == 2
    assert all(r[1] is None for r in rows)          # stored verbatim, not 0
    assert rows[0][2] == 25.0 and rows[0][3] == 0.30
    assert rows[1][2] == 25.0 and rows[1][3] == 0.30


def test_occupancy_backend_hold_expiry_then_unavailable_others_continue(
        client, sm, db_path):
    """Requirement C: after a validated count, persistent missing occupancy
    (customers=null, legacy counters absent) holds the last valid count for
    occ_hold_s and then becomes UNAVAILABLE — never zero — while every packet
    stays accepted and the other sensor fields keep being processed."""
    r1 = client.post("/api/readings", json=reading_body(
        sequence_number=1, customers=6, current_a=0.28, temperature_c=24.0,
        timestamp=BASE_EPOCH + 20))
    assert r1.status_code == 201
    decs = sm.query_decisions(shop_id=1)
    assert decs[0]["decision"]["desired_action"]["demand_status"][
        "occupancy"]["count"] == 6
    for seq, ts in ((2, BASE_EPOCH + 120), (3, BASE_EPOCH + 220),
                    (4, BASE_EPOCH + 321)):         # > occ_hold_s (300 s)
        resp = client.post("/api/readings", json=reading_body(
            sequence_number=seq, customers=None, current_a=0.30,
            temperature_c=25.0, timestamp=ts))
        assert resp.status_code == 201              # still accepted, processed
    decs = sm.query_decisions(shop_id=1)
    assert len(decs) == 4
    mid = decs[2]["decision"]["desired_action"]["demand_status"]["occupancy"]
    assert mid["validity"] == "held" and mid["count"] == 6   # inside window
    last = decs[0]["decision"]
    occ = last["desired_action"]["demand_status"]["occupancy"]
    assert occ["validity"] == "unavailable"
    assert occ["count"] is None                     # expired, never zero
    # other sensors kept processing: the latest row carries the fresh values
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(
            "SELECT customers, temperature_c, current_a FROM readings "
            "WHERE sequence_number = 4").fetchone()
    finally:
        conn.close()
    assert row[0] is None and row[1] == 25.0 and row[2] == 0.30


def test_occupancy_backend_hold_fallback_after_unavailable_reading(
        client, sm, db_path):
    """A previously validated count survives an unavailable reading inside
    the documented hold window (never treated as zero). The HTTP boundary
    refuses invalid values (422, see the boundary test), so the unavailable
    step is driven through the adapter engine's documented entry point."""
    import app
    import smart_logic_adapter
    for t in range(1, 4):
        body = reading_body(sequence_number=t, customers=6, current_a=0.28,
                            temperature_c=24.0,
                            timestamp=BASE_EPOCH + t * 20)
        assert client.post("/api/readings", json=body).status_code == 201
    eng = smart_logic_adapter.adapter_for(app.DATABASE).engine
    rec = eng.process_reading(reading_body(
        sequence_number=4, customers=-1, current_a=0.28,
        temperature_c=24.0, timestamp=BASE_EPOCH + 4 * 20),
        now=BASE_EPOCH + 4 * 20)
    ds = rec["desired_action"]["demand_status"]["occupancy"]
    assert ds["validity"] == "held" and ds["count"] == 6
    assert ds["demand_level"] == 1
    assert rec["desired_action"]["required_fan_level"] == 1


def test_occupancy_backend_auto_dispatches_customer_level(client, sm, db_path,
                                                          monkeypatch):
    """Auto mode + 8 customers: HIGH is required, dispatched and queued."""
    monkeypatch.setenv("WSN_SM_MODE", "auto_command")
    monkeypatch.setenv("WSN_SM_FAN_VERIFIED", "1")
    for t in range(1, 6):
        body = reading_body(sequence_number=t, customers=8, current_a=0.28,
                            temperature_c=24.0,
                            timestamp=BASE_EPOCH + t * 20)
        assert client.post("/api/readings", json=body).status_code == 201
    rows = _command_rows(db_path)
    assert rows and all(r[1] == 2 for r in rows)
    dec = sm.query_decisions(shop_id=1, limit=1)[0]["decision"]
    assert dec["desired_action"]["fan_level"] == 2
    assert dec["feasible_command"]["outcome"] == "OK"


def test_occupancy_backend_energy_shed_dispatches_affordable_level(
        client, sm, db_path, monkeypatch):
    """8 customers (required HIGH) with a budget that only affords MEDIUM:
    ENERGY_SHED outcome, executable 1 dispatched, required 2 preserved, and
    the canonical shortfall fields on the decision."""
    import app
    import smart_logic_adapter
    monkeypatch.setenv("WSN_SM_MODE", "auto_command")
    monkeypatch.setenv("WSN_SM_FAN_VERIFIED", "1")
    eng = smart_logic_adapter.adapter_for(app.DATABASE).engine

    def need(fan):
        from smart_logic import budget as budget_mod
        shops_states = {s: {"env": eng._shop_envelope(s)} for s in eng.shops}
        p_lo, p_hi = budget_mod.system_envelope_for_state(
            shops_states, {1: (fan, 0)}, eng.cfg)
        return p_hi * eng.cfg.w_req_h

    eng.shops[1].budget.e_used_wh = eng.cfg.e_usable_wh - (need(1) + need(2)) / 2.0
    for t in range(1, 6):
        body = reading_body(sequence_number=t, customers=8, current_a=0.28,
                            temperature_c=24.0,
                            timestamp=BASE_EPOCH + t * 20)
        assert client.post("/api/readings", json=body).status_code == 201
    rows = _command_rows(db_path)
    assert rows and all(r[1] == 1 for r in rows), \
        f"shed MEDIUM level 1 dispatched, never the unaffordable HIGH 2: {rows}"
    dec = sm.query_decisions(shop_id=1, limit=1)[0]["decision"]
    da, sec = dec["desired_action"], dec["feasible_command"]
    assert sec["outcome"] == "ENERGY_SHED"
    assert sec["shortfall"]["reason"] == "energy_budget"
    assert sec["required_fan_level"] == 2 and sec["executable_fan_level"] == 1
    assert da["required_fan_level"] == 2
    assert da["fan_level"] == 1              # dashboard-facing executable
    assert da["fan_level_shortfall"] is True
    assert da["shortfall_reason"] == "energy_budget"
    assert da["dispatchable"] is True
