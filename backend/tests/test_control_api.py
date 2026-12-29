"""Control-plane tests.

Every case maps to a requirement in
docs/ALAA_TO_HOSSAM_API_CONTRACT_ADDENDUM_CONTROL.md:
  §4  POST /api/control/commands/next   (atomic PENDING -> DISPATCHED)
  §5  POST /api/control/commands/result (idempotent by command_id)
  §3  lifecycle states
  §7  idempotency rules
"""

import sqlite3
import threading

from backend_test_helpers import epoch_now


# ---------------------------------------------------------------------------
# Command creation (dashboard-facing; needed to seed the queue)
# ---------------------------------------------------------------------------

def test_create_command_201(client):
    resp = client.post(
        "/api/control/commands",
        json={"shop_id": 1, "command_type": "SET_FAN_LEVEL", "fan_level": 2},
    )
    assert resp.status_code == 201
    body = resp.get_json()
    assert body["command_id"] == "cmd-000001"
    assert body["status"] == "PENDING"
    assert body["protocol_version"] == 1
    assert isinstance(body["issued_at"], int)


def test_create_command_defaults_to_set_fan_level(client):
    resp = client.post(
        "/api/control/commands", json={"shop_id": 2, "fan_level": 0}
    )
    assert resp.status_code == 201
    assert resp.get_json()["command_type"] == "SET_FAN_LEVEL"


def test_create_command_validation(client):
    base = {"shop_id": 1, "fan_level": 1}

    assert (
        client.post("/api/control/commands", json={"fan_level": 1}).status_code
        == 400
    )  # missing shop_id
    assert (
        client.post("/api/control/commands", json={"shop_id": 1}).status_code
        == 400
    )  # missing fan_level
    assert (
        client.post(
            "/api/control/commands", json={**base, "shop_id": 9}
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/control/commands", json={**base, "fan_level": 4}
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/control/commands", json={**base, "fan_level": 3}
        ).status_code
        == 422
    )  # retired four-state HIGH value is no longer valid
    assert (
        client.post(
            "/api/control/commands", json={**base, "fan_level": True}
        ).status_code
        == 422
    )  # bool is not a valid level
    assert (
        client.post(
            "/api/control/commands", json={**base, "command_type": "REBOOT"}
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/control/commands", data="bad",
            content_type="application/json",
        ).status_code
        == 400
    )


def test_create_command_updates_requested_state(client):
    client.post(
        "/api/control/commands",
        json={"shop_id": 1, "fan_level": 2},
    )
    state = client.get("/api/control/state/1").get_json()
    assert state["last_requested_fan_level"] == 2
    assert state["last_command_id"] == "cmd-000001"
    assert state["last_confirmed_fan_level"] is None


def test_command_ids_monotonic(client):
    for _ in range(3):
        client.post("/api/control/commands", json={"shop_id": 3, "fan_level": 1})
    listing = client.get("/api/control/commands").get_json()["commands"]
    ids = [c["command_id"] for c in listing]
    assert ids == ["cmd-000003", "cmd-000002", "cmd-000001"]


# ---------------------------------------------------------------------------
# POST /api/control/commands/next (gateway poll; addendum §4)
# ---------------------------------------------------------------------------

def test_next_with_no_commands_returns_204(client):
    resp = client.post("/api/control/commands/next", json={"gateway_id": "gw-01"})
    assert resp.status_code == 204
    assert resp.data == b""


def test_next_returns_command_and_marks_dispatched(client, db_path):
    created = client.post(
        "/api/control/commands",
        json={"shop_id": 1, "fan_level": 2},
    ).get_json()

    resp = client.post(
        "/api/control/commands/next", json={"gateway_id": "gw-01"}
    )
    assert resp.status_code == 200
    cmd = resp.get_json()["command"]
    assert cmd["command_id"] == created["command_id"]
    assert cmd["shop_id"] == 1
    assert cmd["command_type"] == "SET_FAN_LEVEL"
    assert cmd["fan_level"] == 2
    assert cmd["protocol_version"] == 1
    assert cmd["issued_at"] == created["issued_at"]

    conn = sqlite3.connect(db_path)
    row = conn.execute(
        "SELECT status, gateway_id FROM control_commands WHERE command_id=?",
        (created["command_id"],),
    ).fetchone()
    conn.close()
    assert row[0] == "DISPATCHED"
    assert row[1] == "gw-01"


def test_next_is_never_returned_twice(client):
    """Addendum §7 rule 2: two polls must not return the same command."""
    client.post("/api/control/commands", json={"shop_id": 2, "fan_level": 1})

    r1 = client.post("/api/control/commands/next", json={"gateway_id": "gw-01"})
    r2 = client.post("/api/control/commands/next", json={"gateway_id": "gw-01"})

    assert r1.status_code == 200
    assert r2.status_code == 204  # command already DISPATCHED, queue empty


def test_next_fifo_order(client):
    for level in (1, 2, 3):
        client.post(
            "/api/control/commands", json={"shop_id": 1, "fan_level": level}
        )
    first = client.post(
        "/api/control/commands/next", json={"gateway_id": "gw-01"}
    ).get_json()["command"]
    assert first["fan_level"] == 1  # oldest PENDING first


def test_next_rejects_bad_gateway_id(client):
    resp = client.post(
        "/api/control/commands/next", json={"gateway_id": 123}
    )
    assert resp.status_code == 422


def test_next_concurrent_polls_no_duplicates(client, db_path):
    """Stress the atomicity claim with real threads.

    Flask test clients are thread-local (contextvars), so each thread gets
    its own client bound to the same app + database.
    """
    import app as app_module

    n_cmds = 12
    for i in range(n_cmds):
        client.post(
            "/api/control/commands",
            json={"shop_id": (i % 3) + 1, "fan_level": i % 3},
        )

    results = []
    lock = threading.Lock()

    def poll():
        with app_module.app.test_client() as thread_client:
            r = thread_client.post(
                "/api/control/commands/next", json={"gateway_id": "gw-01"}
            )
        if r.status_code == 200:
            with lock:
                results.append(r.get_json()["command"]["command_id"])

    threads = [threading.Thread(target=poll) for _ in range(n_cmds * 2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(results) == n_cmds
    assert len(set(results)) == n_cmds  # no command handed out twice


# ---------------------------------------------------------------------------
# POST /api/control/commands/result (addendum §5)
# ---------------------------------------------------------------------------

def _dispatch_one(client, shop_id=1, fan_level=2):
    created = client.post(
        "/api/control/commands",
        json={"shop_id": shop_id, "fan_level": fan_level},
    ).get_json()
    poll = client.post(
        "/api/control/commands/next", json={"gateway_id": "gw-01"}
    )
    assert poll.status_code == 200
    return created["command_id"]


def test_result_executed_201(client, db_path):
    command_id = _dispatch_one(client)

    resp = client.post(
        "/api/control/commands/result",
        json={
            "command_id": command_id,
            "shop_id": 1,
            "status": "EXECUTED",
            "applied_fan_level": 2,
            "error": "",
            "executed_at": epoch_now(),
        },
    )
    assert resp.status_code == 201
    assert resp.get_json()["ok"] is True

    conn = sqlite3.connect(db_path)
    status = conn.execute(
        "SELECT status FROM control_commands WHERE command_id=?",
        (command_id,),
    ).fetchone()[0]
    confirmed = conn.execute(
        "SELECT last_confirmed_fan_level FROM shop_fan_state WHERE shop_id=1"
    ).fetchone()[0]
    conn.close()
    assert status == "EXECUTED"
    assert confirmed == 2


def test_result_duplicate_returns_200_and_preserves_first(client, db_path):
    command_id = _dispatch_one(client)
    body = {
        "command_id": command_id,
        "shop_id": 1,
        "status": "EXECUTED",
        "applied_fan_level": 2,
        "error": "",
        "executed_at": epoch_now(),
    }

    r1 = client.post("/api/control/commands/result", json=body)
    # A stale gateway retry reports a DIFFERENT outcome -- must not overwrite.
    r2 = client.post(
        "/api/control/commands/result",
        json={**body, "status": "FAILED", "error": "INVALID_LEVEL"},
    )

    assert r1.status_code == 201
    assert r2.status_code == 200
    assert r2.get_json()["duplicate"] is True
    assert r2.get_json()["id"] == r1.get_json()["id"]

    conn = sqlite3.connect(db_path)
    n_results = conn.execute(
        "SELECT COUNT(*) FROM control_results WHERE command_id=?",
        (command_id,),
    ).fetchone()[0]
    cmd_status = conn.execute(
        "SELECT status FROM control_commands WHERE command_id=?",
        (command_id,),
    ).fetchone()[0]
    conn.close()
    assert n_results == 1
    assert cmd_status == "EXECUTED"  # first result wins


def test_result_unknown_command_404(client):
    resp = client.post(
        "/api/control/commands/result",
        json={
            "command_id": "cmd-does-not-exist",
            "shop_id": 1,
            "status": "FAILED",
            "applied_fan_level": None,
            "error": "INVALID_LEVEL",
            "executed_at": epoch_now(),
        },
    )
    assert resp.status_code == 404


def test_result_shop_mismatch_422(client):
    command_id = _dispatch_one(client, shop_id=1)
    resp = client.post(
        "/api/control/commands/result",
        json={
            "command_id": command_id,
            "shop_id": 2,  # wrong shop
            "status": "EXECUTED",
            "applied_fan_level": 2,
            "error": "",
            "executed_at": epoch_now(),
        },
    )
    assert resp.status_code == 422


def test_result_bad_status_422(client):
    command_id = _dispatch_one(client)
    resp = client.post(
        "/api/control/commands/result",
        json={
            "command_id": command_id,
            "shop_id": 1,
            "status": "ACCEPTED",  # not a terminal result status
            "applied_fan_level": None,
            "error": "",
            "executed_at": epoch_now(),
        },
    )
    assert resp.status_code == 422


def test_result_executed_requires_applied_level_422(client):
    command_id = _dispatch_one(client)
    resp = client.post(
        "/api/control/commands/result",
        json={
            "command_id": command_id,
            "shop_id": 1,
            "status": "EXECUTED",
            "applied_fan_level": None,  # EXECUTED must report the level
            "error": "",
            "executed_at": epoch_now(),
        },
    )
    assert resp.status_code == 422


def test_result_timeout_flow(client, db_path):
    """Gateway exhaustion path: status=TIMEOUT, applied level null."""
    command_id = _dispatch_one(client, shop_id=3)
    resp = client.post(
        "/api/control/commands/result",
        json={
            "command_id": command_id,
            "shop_id": 3,
            "status": "TIMEOUT",
            "applied_fan_level": None,
            "error": "NO_RESULT_FROM_NODE",
            "executed_at": 0,  # node clock unsynced convention
        },
    )
    assert resp.status_code == 201

    conn = sqlite3.connect(db_path)
    status = conn.execute(
        "SELECT status FROM control_commands WHERE command_id=?",
        (command_id,),
    ).fetchone()[0]
    confirmed = conn.execute(
        "SELECT last_confirmed_fan_level FROM shop_fan_state WHERE shop_id=3"
    ).fetchone()[0]
    conn.close()
    assert status == "TIMEOUT"
    assert confirmed is None  # TIMEOUT must NOT update confirmed state


def test_result_missing_field_400(client):
    command_id = _dispatch_one(client)
    body = {
        "command_id": command_id,
        "shop_id": 1,
        "status": "EXECUTED",
        "applied_fan_level": 2,
        "error": "",
        "executed_at": epoch_now(),
    }
    del body["executed_at"]
    resp = client.post("/api/control/commands/result", json=body)
    assert resp.status_code == 400


def test_result_invalid_json_400(client):
    resp = client.post(
        "/api/control/commands/result",
        data="not json", content_type="application/json",
    )
    assert resp.status_code == 400


# ---------------------------------------------------------------------------
# Stale-DISPATCHED sweeper (addendum §7.5)
# ---------------------------------------------------------------------------

def test_sweeper_returns_stale_dispatched_to_pending(client, db_path):
    import time as _time

    import app as app_module

    command_id = _dispatch_one(client)  # now DISPATCHED
    # Backdate dispatched_at beyond the stale threshold directly in SQLite.
    conn = sqlite3.connect(db_path)
    conn.execute(
        "UPDATE control_commands SET dispatched_at = ? WHERE command_id = ?",
        (int(_time.time()) - 120, command_id),
    )
    conn.commit()
    conn.close()

    moved = app_module.sweep_stale_dispatched(max_age_s=60)
    assert moved == 1

    conn = sqlite3.connect(db_path)
    status, gw = conn.execute(
        "SELECT status, gateway_id FROM control_commands WHERE command_id = ?",
        (command_id,),
    ).fetchone()
    conn.close()
    assert status == "PENDING"
    assert gw is None

    # The re-claimed command can be dispatched again and completed normally.
    r = client.post(
        "/api/control/commands/next", json={"gateway_id": "gw-01"}
    )
    assert r.status_code == 200
    assert r.get_json()["command"]["command_id"] == command_id


def test_sweeper_leaves_fresh_dispatched_alone(client, db_path):
    import app as app_module

    _dispatch_one(client)  # DISPATCHED just now

    moved = app_module.sweep_stale_dispatched(max_age_s=60)
    assert moved == 0

    conn = sqlite3.connect(db_path)
    status = conn.execute(
        "SELECT status FROM control_commands WHERE command_id IS NOT NULL LIMIT 1"
    ).fetchone()[0]
    conn.close()
    assert status == "DISPATCHED"


def test_sweeper_ignores_terminal_states(client, db_path):
    import app as app_module

    command_id = _dispatch_one(client)
    client.post(
        "/api/control/commands/result",
        json={
            "command_id": command_id,
            "shop_id": 1,
            "status": "EXECUTED",
            "applied_fan_level": 2,
            "error": "",
            "executed_at": epoch_now(),
        },
    )
    moved = app_module.sweep_stale_dispatched(max_age_s=0)
    assert moved == 0  # EXECUTED is terminal; never swept


# ---------------------------------------------------------------------------
# GET /api/control/state and GET /api/control/commands
# ---------------------------------------------------------------------------

def test_control_state_bad_shop_422(client):
    assert client.get("/api/control/state/9").status_code == 422


def test_full_lifecycle_end_to_end(client, db_path):
    """Full command lifecycle in contract order."""
    created = client.post(
        "/api/control/commands",
        json={"shop_id": 1, "fan_level": 1},
    ).get_json()
    assert created["status"] == "PENDING"

    poll = client.post(
        "/api/control/commands/next", json={"gateway_id": "gw-01"}
    )
    assert poll.status_code == 200

    client.post(
        "/api/control/commands/result",
        json={
            "command_id": created["command_id"],
            "shop_id": 1,
            "status": "EXECUTED",
            "applied_fan_level": 1,
            "error": "",
            "executed_at": epoch_now(),
        },
    )

    listing = client.get("/api/control/commands").get_json()["commands"]
    assert listing[0]["command_id"] == created["command_id"]
    assert listing[0]["status"] == "EXECUTED"
    assert listing[0]["applied_fan_level"] == 1

    state = client.get("/api/control/state/1").get_json()
    assert state["last_confirmed_fan_level"] == 1
    assert state["last_requested_fan_level"] == 1
