
from flask import Flask, Response, request, jsonify
from database import (
    create_database,
    get_all_data,
    get_shop_data,
    get_latest_data,
    get_shop_history,
    DATABASE,
    control_write_lock
)
import os
import sqlite3
import sys
import threading
import time
import math

# Smart Logic integration (2026-10-21): make the smart_logic package importable
# (it lives at the project root, one level above backend/).
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

import smart_logic_adapter
import processing
import events  # Phase 2 final integration: SSE push channel (MASTER §13)
import faults  # noqa: F401  (inert failure-injection registry; see faults.py)

# Stale-DISPATCHED sweeper (addendum §7.5): commands whose gateway result
# never arrived (e.g., gateway reboot or lost result POST) must eventually
# leave DISPATCHED. See sweep_stale_dispatched() below.
SWEEP_INTERVAL_S = int(os.environ.get("WSN_SWEEP_INTERVAL_S", "15"))
STALE_DISPATCHED_S = int(os.environ.get("WSN_STALE_DISPATCHED_S", "60"))

app = Flask(__name__)

# Additive dashboard UI/read-model routes; existing root and API contracts stay intact.
from dashboard_routes import dashboard_bp
app.register_blueprint(dashboard_bp)

# Additive intelligence read APIs (2026-12-04): Occupancy Intelligence
# (Module A) + Rule-Based Fan Logic (Module B, configurable/fail-closed).
# Existing routes and contracts are untouched.
from intelligence_routes import intelligence_bp
app.register_blueprint(intelligence_bp)

# INTEGRATION NOTE (2026-10-10):
# 1. DATABASE now comes from database.py, which resolves it relative to this
#    file's directory instead of the process CWD. The old hardcoded
#    DATABASE = "wsn.db" here meant the route handlers and create_database()
#    could operate on two DIFFERENT files when the app was started outside
#    backend/ (data would silently go to a second empty database).
# 2. The control-plane routes below (POST /api/control/commands,
#    POST /api/control/commands/next, POST /api/control/commands/result,
#    GET /api/control/commands, GET /api/control/state/<shop_id>) are NEW.
#    They implement docs/ALAA_TO_HOSSAM_API_CONTRACT_ADDENDUM_CONTROL.md.
#    The CentralGateway firmware polls /api/control/commands/next every 5 s
#    and posts results to /api/control/commands/result; without these routes
#    the gateway logged a 404 on every poll and the fan-control feature was
#    non-functional end to end.
# 3. The existing telemetry routes are UNCHANGED (addendum §1 requirement).

# Make sure the database tables exist
create_database()

# Crash recovery (2026-10-22, MASTER §6): requeue any PROCESSING ledger rows
# abandoned by a previous process. The coordinated transaction makes this a
# no-op for the normal path; it is defence in depth for upgrades/mixed writes.
try:
    processing.recover_stale_processing(logger=app.logger)
except Exception:
    app.logger.exception("Startup ledger recovery failed (non-fatal)")


def is_integer(value):
    return isinstance(value, int) and not isinstance(value, bool)


def is_number_or_null(value):
    return (
        value is None
        or (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
        )
    )


def validate_reading(data):
    required_fields = [
        "shop_id",
        "sequence_number",
        "timestamp",
        "customers",
        "current_a",
        "power_w",
        "temperature_c",
        "humidity_pct",
        "mq135_raw_adc",
        "fan_level"
    ]

    for field in required_fields:
        if field not in data:
            return f"Missing field: {field}", 400

    shop_id = data["shop_id"]
    sequence_number = data["sequence_number"]
    timestamp = data["timestamp"]
    customers = data["customers"]

    if not is_integer(shop_id) or shop_id not in (1, 2, 3):
        return "shop_id must be 1, 2, or 3", 422

    if (
        not is_integer(sequence_number)
        or not 1 <= sequence_number <= 65535
    ):
        return "sequence_number must be an integer from 1 to 65535", 422

    if not is_integer(timestamp) or timestamp < 0:
        return "timestamp must be a non-negative Unix timestamp", 422

    # 2026-11-26 §6.3 integration fix: `customers` stays REQUIRED in the wire
    # contract (the field must be present, exactly as the gateway firmware
    # serializes it) but its VALUE may be null — a missing or invalid
    # occupancy reading must not reject the whole packet, or the valid
    # temperature, ACS712 and MQ-135 fields on it would be lost. Null passes
    # to the Smart Logic Engine unconverted (never zero); the engine's
    # occupancy validator applies its HOLD / derived-occupancy fallback.
    # Negative values, booleans, strings and other invalid numeric types are
    # still refused here (422) so garbage counts never reach inference.
    if customers is not None and (not is_integer(customers) or customers < 0):
        return "customers must be a non-negative integer or null", 422

    # Nullable sensor measurements
    for field in (
        "current_a",
        "power_w",
        "temperature_c",
        "humidity_pct"
    ):
        if not is_number_or_null(data[field]):
            return f"{field} must be a number or null", 422

    # Smart Logic integration (§6.3): optional cumulative IR counters. When
    # present they must be non-negative integers; absence is the legacy
    # contract (NULL in the DB, activity LIMITED downstream — never 0).
    for counter_field in ("people_in_total", "people_out_total"):
        if counter_field in data and data[counter_field] is not None:
            v = data[counter_field]
            if not is_integer(v) or v < 0 or v > 4294967295:
                return f"{counter_field} must be an integer in 0..4294967295", 422

    # ACS712-20A plausibility gate (2026-10-22 hardware correction). The
    # installed sensor is the ±20 A variant (100 mV/A). Values beyond nominal
    # range + 5 % tolerance cannot originate from this measurement path and
    # indicate misconfiguration or ADC saturation: REJECTED (never clamped).
    # Sign is preserved: negative currents are accepted here and handled by
    # the engine's documented C5 invalid-current rule (health INVALID), not
    # silently flipped or dropped.
    current_a = data["current_a"]
    if current_a is not None and \
            abs(float(current_a)) > processing.ACS712_20A_PLAUSIBLE_MAX_A:
        return (f"current_a outside the plausible ACS712-20A range "
                f"(±{processing.ACS712_20A_PLAUSIBLE_MAX_A:.1f} A); sensor "
                f"misconfiguration or saturation suspected", 422)

    # MQ-135 is installed only in Shop 1. Contract (2026-11-26 MQ-135-null
    # forwarding fix): Shop 1 accepts an integer ADC sample in 0..4095 OR null
    # — a missing/invalid sample must never block the rest of the packet (the
    # valid temperature, humidity, ACS712 and occupancy fields). Null passes
    # to the Smart Logic Engine unconverted (never zero) and is stored as SQL
    # NULL. Booleans, strings, floats and out-of-range values are refused.
    mq135 = data["mq135_raw_adc"]

    if shop_id == 1:
        if mq135 is not None:
            if not is_integer(mq135) or not 0 <= mq135 <= 4095:
                return "Shop 1 requires mq135_raw_adc from 0 to 4095 or null", 422
    elif mq135 is not None:
        return "mq135_raw_adc must be null for Shops 2 and 3", 422

    # Fan level: 0=off, 1=medium, 2=high
    fan_level = data["fan_level"]

    if fan_level is not None:
        if not is_integer(fan_level) or fan_level not in (0, 1, 2):
            return "fan_level must be 0, 1, or 2, or null", 422

    return None, None


@app.route("/")
def home():
    return jsonify({
        "message": "WSN Backend is running"
    }), 200


@app.route("/api/health", methods=["GET"])
def health():
    return jsonify({
        "status": "ok"
    }), 200


# ---------------------------------------------------------------------------
# Server-Sent Events stream (Phase 2 final integration, MASTER §13).
# Additive push channel over the SAME Flask process. Events are published
# ONLY after the relevant database transaction commits (see processing.py
# / control routes below). The dashboard keeps its polling loop as the
# correctness fallback; SSE just makes updates timely.
#
# Delivery semantics:
#   * `id:` lines carry a process-wide monotonic sequence; browsers re-send
#     it as Last-Event-ID on reconnect.
#   * On (re)connect the stream immediately emits a `snapshot.refresh` hint
#     so the client re-syncs anything missed while disconnected.
#   * A `:hb` comment heartbeat every SSE_HEARTBEAT_S keeps proxies from
#     closing the idle connection and gives the client a liveness signal.
#   * Client disconnect is detected by the write/heartbeat failure and the
#     subscriber queue is ALWAYS unsubscribed (no leaked queues).
# ---------------------------------------------------------------------------
SSE_HEARTBEAT_S = int(os.environ.get("WSN_SSE_HEARTBEAT_S", "15"))


def _sse_stream(last_event_id: int):
    import json as _json
    import queue as _queue

    q = events.subscribe()

    def gen():
        try:
            # Initial retry hint + re-sync hint. If the client reconnected
            # after missing events (Last-Event-ID present), the refresh hint
            # is how missed events are recovered without a replay buffer.
            yield "retry: 3000\n\n"
            reconnect = last_event_id > 0 and last_event_id < events.last_event_id()
            yield _format_sse("snapshot.refresh", {
                "reason": "reconnect" if reconnect else "hello",
                "last_event_id": last_event_id,
            })
            while True:
                try:
                    ev = q.get(timeout=SSE_HEARTBEAT_S)
                except _queue.Empty:
                    yield ":hb\n\n"          # comment frame — clients ignore it
                    continue
                yield _format_sse(ev["type"], _json.loads(ev["data"]),
                                  ev_id=ev["id"])
        finally:
            events.unsubscribe(q)

    resp = Response(gen(), mimetype="text/event-stream")
    resp.headers["Cache-Control"] = "no-cache"
    resp.headers["X-Accel-Buffering"] = "no"   # disable proxy buffering
    resp.headers["Connection"] = "keep-alive"
    return resp


def _format_sse(event_type: str, payload: dict, ev_id: int | None = None) -> str:
    import json as _json
    lines = [f"event: {event_type}"]
    if ev_id is not None:
        lines.append(f"id: {ev_id}")
    lines.append(f"data: {_json.dumps(payload, separators=(',', ':'))}")
    return "\n".join(lines) + "\n\n"


@app.route("/api/events", methods=["GET"])
def sse_events():
    last_event_id = 0
    raw = request.headers.get("Last-Event-ID")
    if raw:
        try:
            last_event_id = int(raw)
        except (TypeError, ValueError):
            last_event_id = 0
    return _sse_stream(last_event_id)


# Receive a sensor reading from the ESP32 Gateway
#
# Durable processing (2026-10-22, MASTER §5/§6): validation -> coordinated
# transaction in processing.ingest_reading() which atomically commits the
# reading row, the processing-ledger row, engine state, the decision record,
# the alert lifecycle changes, and any engine-issued command (outbox).
# A 500 means NOTHING was committed and the gateway may retry safely; a 201
# with smart_logic="failed" means the reading is stored but its Smart Logic
# processing failed permanently and is recoverable via /api/processing/retry.
@app.route("/api/readings", methods=["POST"])
def receive_reading():
    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return jsonify({
            "error": "Invalid JSON body"
        }), 400

    error, status_code = validate_reading(data)

    if error:
        return jsonify({
            "error": error
        }), status_code

    received_at = int(time.time())
    body, status = processing.ingest_reading(data, received_at,
                                             logger=app.logger)
    return jsonify(body), status


# Receive ONLINE/OFFLINE transitions from the Gateway
#
# Durable processing (2026-10-22, MASTER §3-F): the status row, the OFFLINE
# decision AND its D10 alert persist in ONE transaction (or the ONLINE
# transition resolves the D10 incident). Repeated OFFLINE notifications
# refresh the same incident instead of creating duplicates.
@app.route("/api/node_status", methods=["POST"])
def receive_node_status():
    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return jsonify({
            "error": "Invalid JSON body"
        }), 400

    required_fields = ["shop_id", "status", "event_at"]

    for field in required_fields:
        if field not in data:
            return jsonify({
                "error": f"Missing field: {field}"
            }), 400

    shop_id = data["shop_id"]
    status = data["status"]
    event_at = data["event_at"]

    if not is_integer(shop_id) or shop_id not in (1, 2, 3):
        return jsonify({
            "error": "shop_id must be 1, 2, or 3"
        }), 422

    if status not in ("ONLINE", "OFFLINE"):
        return jsonify({
            "error": "status must be ONLINE or OFFLINE"
        }), 422

    if not is_integer(event_at) or event_at < 0:
        return jsonify({
            "error": "event_at must be a non-negative Unix timestamp"
        }), 422

    stored_at = int(time.time())
    body, resp_status = processing.ingest_node_status(
        shop_id, status, event_at, stored_at, logger=app.logger)
    return jsonify(body), resp_status


# ============================================================================
# CONTROL-PLANE ROUTES (addendum: ALAA_TO_HOSSAM_API_CONTRACT_ADDENDUM_CONTROL)
# ============================================================================
# Command lifecycle:
#   PENDING -> DISPATCHED -> (ACCEPTED, informational) -> EXECUTED / FAILED
#   PENDING/DISPATCHED -> TIMEOUT (gateway exhausted bounded retries)
#
# Idempotency identity: command_id (UNIQUE in control_commands and in
# control_results). A duplicate CMD_RESULT returns 200 and does not
# overwrite the first result.
# ============================================================================

CONTROL_COMMAND_TYPES = ("SET_FAN_LEVEL",)
CONTROL_RESULT_STATUSES = ("EXECUTED", "FAILED", "TIMEOUT")


def _next_command_id(cursor):
    # Zero-padded sequence based on the max existing numeric suffix. Using
    # COUNT(*) alone breaks if a command row is ever deleted; MAX(id) alone
    # breaks if non-numeric ids are ever inserted. This is defensive.
    cursor.execute("SELECT COUNT(*) FROM control_commands")
    n = cursor.fetchone()[0] + 1
    candidate = f"cmd-{n:06d}"
    cursor.execute(
        "SELECT 1 FROM control_commands WHERE command_id = ?", (candidate,)
    )
    while cursor.fetchone():
        n += 1
        candidate = f"cmd-{n:06d}"
        cursor.execute(
            "SELECT 1 FROM control_commands WHERE command_id = ?", (candidate,)
        )
    return candidate


# Dashboard creates a fan-control command (out of scope for the gateway
# contract; provided so the dashboard/test sequence can create commands).
@app.route("/api/control/commands", methods=["POST"])
def create_control_command():
    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return jsonify({"error": "Invalid JSON body"}), 400

    for field in ("shop_id", "fan_level"):
        if field not in data:
            return jsonify({"error": f"Missing field: {field}"}), 400

    shop_id = data["shop_id"]
    fan_level = data["fan_level"]
    command_type = data.get("command_type", "SET_FAN_LEVEL")

    if not is_integer(shop_id) or shop_id not in (1, 2, 3):
        return jsonify({"error": "shop_id must be 1, 2, or 3"}), 422

    if not is_integer(fan_level) or fan_level not in (0, 1, 2):
        return jsonify({"error": "fan_level must be 0, 1, or 2"}), 422

    if command_type not in CONTROL_COMMAND_TYPES:
        return jsonify({"error": "command_type must be SET_FAN_LEVEL"}), 422

    issued_at = int(time.time())
    created_at = issued_at

    with control_write_lock:
        conn = sqlite3.connect(DATABASE)
        conn.row_factory = sqlite3.Row
        try:
            cursor = conn.cursor()
            command_id = _next_command_id(cursor)
            cursor.execute("""
                INSERT INTO control_commands (
                    command_id, shop_id, command_type, fan_level,
                    protocol_version, issued_at, status, created_at
                )
                VALUES (?, ?, ?, ?, 1, ?, 'PENDING', ?)
            """, (command_id, shop_id, command_type, fan_level,
                  issued_at, created_at))

            cursor.execute("""
                UPDATE shop_fan_state
                SET last_requested_fan_level = ?,
                    last_requested_at = ?,
                    last_command_id = ?
                WHERE shop_id = ?
            """, (fan_level, issued_at, command_id, shop_id))

            conn.commit()
        except sqlite3.Error:
            conn.rollback()
            app.logger.exception("Database error while creating control command")
            return jsonify({"error": "Database error"}), 500
        finally:
            conn.close()

    # Smart Logic: any command created through the API is an operator/external
    # action — the engine records manual priority (gate S3) and mirrors the
    # commanded state. This reuses the SAME lifecycle; no parallel protocol.
    smart_logic_adapter.adapter_for(DATABASE).notify_manual_command(
        shop_id, fan_level)

    # SSE push (post-commit): the command lifecycle changed for this shop.
    events.publish("command.changed", {
        "shop_id": shop_id, "command_id": command_id,
        "status": "PENDING", "fan_level": fan_level,
    })

    return jsonify({
        "command_id": command_id,
        "shop_id": shop_id,
        "command_type": command_type,
        "fan_level": fan_level,
        "protocol_version": 1,
        "issued_at": issued_at,
        "status": "PENDING"
    }), 201


# Gateway polls for the next pending command every CONTROL_POLL_INTERVAL_MS.
@app.route("/api/control/commands/next", methods=["POST"])
def next_control_command():
    data = request.get_json(silent=True)

    # The gateway always sends {"gateway_id":"gw-01"}. Be tolerant of an
    # absent body (treated as the default gateway), but reject non-dict,
    # non-JSON bodies that are not empty.
    if data is None:
        data = {}
    if not isinstance(data, dict):
        return jsonify({"error": "Invalid JSON body"}), 400

    gateway_id = data.get("gateway_id", "gw-01")
    if not isinstance(gateway_id, str) or not gateway_id.strip():
        return jsonify({"error": "gateway_id must be a non-empty string"}), 422

    now_ts = int(time.time())

    # Atomic PENDING -> DISPATCHED transition (addendum §4: two concurrent
    # polls must never receive the same command). The conditional UPDATE
    # ... WHERE status='PENDING' plus rowcount check is the atomicity
    # mechanism; the lock prevents two threads interleaving between the
    # SELECT and the UPDATE inside this process.
    with control_write_lock:
        conn = sqlite3.connect(DATABASE)
        conn.row_factory = sqlite3.Row
        try:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT * FROM control_commands
                WHERE status = 'PENDING'
                ORDER BY created_at ASC, id ASC
                LIMIT 1
            """)
            row = cursor.fetchone()

            if row is None:
                conn.commit()
                return "", 204

            cursor.execute("""
                UPDATE control_commands
                SET status = 'DISPATCHED', gateway_id = ?, dispatched_at = ?
                WHERE id = ? AND status = 'PENDING'
            """, (gateway_id, now_ts, row["id"]))

            if cursor.rowcount == 0:
                # Raced with another dispatcher; treat as nothing pending.
                conn.commit()
                return "", 204

            conn.commit()
        except sqlite3.Error:
            conn.rollback()
            app.logger.exception("Database error while dispatching control command")
            return jsonify({"error": "Database error"}), 500
        finally:
            conn.close()

    # SSE push (post-commit): gateway picked the command up (DISPATCHED).
    # ACCEPTED is intentionally never published as a terminal state — the
    # dashboard treats it as informational radio acceptance only.
    events.publish("command.changed", {
        "shop_id": row["shop_id"], "command_id": row["command_id"],
        "status": "DISPATCHED", "fan_level": row["fan_level"],
        "gateway_id": gateway_id,
    })

    return jsonify({
        "command": {
            "command_id": row["command_id"],
            "shop_id": row["shop_id"],
            "command_type": row["command_type"],
            "fan_level": row["fan_level"],
            "protocol_version": row["protocol_version"],
            "issued_at": row["issued_at"]
        }
    }), 200


# Gateway posts the CMD_RESULT here after the node executes (or fails to
# execute) a command.
@app.route("/api/control/commands/result", methods=["POST"])
def receive_control_result():
    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return jsonify({"error": "Invalid JSON body"}), 400

    required_fields = [
        "command_id",
        "shop_id",
        "status",
        "applied_fan_level",
        "error",
        "executed_at"
    ]

    for field in required_fields:
        if field not in data:
            return jsonify({"error": f"Missing field: {field}"}), 400

    command_id = data["command_id"]
    shop_id = data["shop_id"]
    status = data["status"]
    applied_fan_level = data["applied_fan_level"]
    error = data["error"]
    executed_at = data["executed_at"]

    if not isinstance(command_id, str) or not command_id:
        return jsonify({"error": "command_id must be a non-empty string"}), 422
    if len(command_id) > 31:
        return jsonify({"error": "command_id must be at most 31 characters"}), 422

    if not is_integer(shop_id) or shop_id not in (1, 2, 3):
        return jsonify({"error": "shop_id must be 1, 2, or 3"}), 422

    if status not in CONTROL_RESULT_STATUSES:
        return jsonify({
            "error": "status must be EXECUTED, FAILED, or TIMEOUT"
        }), 422

    # applied_fan_level: 0..2 when EXECUTED, null when FAILED/TIMEOUT.
    if applied_fan_level is not None:
        if not is_integer(applied_fan_level) or applied_fan_level not in (0, 1, 2):
            return jsonify({
                "error": "applied_fan_level must be 0, 1, or 2, or null"
            }), 422
    if status == "EXECUTED" and applied_fan_level is None:
        return jsonify({
            "error": "EXECUTED results require a non-null applied_fan_level"
        }), 422

    if not isinstance(error, str):
        return jsonify({"error": "error must be a string"}), 422

    if not is_integer(executed_at) or executed_at < 0:
        return jsonify({
            "error": "executed_at must be a non-negative Unix timestamp"
        }), 422

    received_at = int(time.time())

    with control_write_lock:
        conn = sqlite3.connect(DATABASE)
        conn.row_factory = sqlite3.Row
        try:
            cursor = conn.cursor()

            cursor.execute(
                "SELECT * FROM control_commands WHERE command_id = ?",
                (command_id,)
            )
            cmd = cursor.fetchone()

            if cmd is None:
                conn.commit()
                return jsonify({"error": "command_id not found"}), 404

            if cmd["shop_id"] != shop_id:
                conn.commit()
                return jsonify({
                    "error": "shop_id in result does not match command"
                }), 422

            # Idempotency: a result already stored for this command_id
            # returns 200 and is NOT overwritten (addendum §5 rule 4).
            cursor.execute(
                "SELECT id FROM control_results WHERE command_id = ?",
                (command_id,)
            )
            existing = cursor.fetchone()
            if existing is not None:
                conn.commit()
                return jsonify({
                    "ok": True,
                    "duplicate": True,
                    "id": existing["id"]
                }), 200

            cursor.execute("""
                INSERT INTO control_results (
                    command_id, shop_id, status, applied_fan_level,
                    error, executed_at, received_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (command_id, shop_id, status, applied_fan_level,
                  error, executed_at, received_at))
            result_id = cursor.lastrowid

            cursor.execute("""
                UPDATE control_commands
                SET status = ?, completed_at = ?, applied_fan_level = ?, error = ?
                WHERE command_id = ?
            """, (status, received_at, applied_fan_level, error, command_id))

            if status == "EXECUTED" and applied_fan_level is not None:
                cursor.execute("""
                    UPDATE shop_fan_state
                    SET last_confirmed_fan_level = ?, last_confirmed_at = ?
                    WHERE shop_id = ?
                """, (applied_fan_level, received_at, shop_id))

            conn.commit()
        except sqlite3.Error:
            conn.rollback()
            app.logger.exception("Database error while saving control result")
            return jsonify({"error": "Database error"}), 500
        finally:
            conn.close()

    # Smart Logic: the engine tracks its own commands' verification; the device
    # CMD_RESULT is evidence (never proof of physical operation by itself).
    smart_logic_adapter.adapter_for(DATABASE).notify_command_result(
        shop_id, command_id, status, applied_fan_level)

    # SSE push (post-commit): terminal lifecycle transition for this command.
    events.publish("command.changed", {
        "shop_id": shop_id, "command_id": command_id, "status": status,
        "fan_level": cmd["fan_level"], "applied_fan_level": applied_fan_level,
        "error": error,
    })

    return jsonify({"ok": True, "id": result_id}), 201


# ---------------------------------------------------------------------------
# Stale-DISPATCHED sweeper (ALAA_TO_HOSSAM_API_CONTRACT_ADDENDUM_CONTROL §7.5).
#
# "If the gateway reboots, in-flight commands are LOST (RAM-only on the
#  gateway). They will remain in DISPATCHED state forever from Flask's
#  perspective. Implement a periodic sweeper that transitions commands stuck
#  in DISPATCHED for > 60 seconds back to PENDING for re-dispatch."
#
# Implemented choice (SLA): re-dispatch. A command that still completes later
# cannot double-execute -- the node dedups by command_id and the backend
# dedups CMD_RESULTs -- so returning stale DISPATCHED rows to PENDING is the
# safer recovery for a lost result POST. The gateway's own in-flight retry
# (3 s x 3 attempts) and TIMEOUT result usually land well before 60 s.
# ---------------------------------------------------------------------------
def sweep_stale_dispatched(max_age_s: int = STALE_DISPATCHED_S) -> int:
    cutoff = int(time.time()) - max_age_s
    with control_write_lock:
        conn = sqlite3.connect(DATABASE)
        try:
            cursor = conn.cursor()
            cursor.execute("""
                UPDATE control_commands
                SET status = 'PENDING', gateway_id = NULL, dispatched_at = NULL
                WHERE status = 'DISPATCHED'
                  AND (dispatched_at IS NULL OR dispatched_at < ?)
            """, (cutoff,))
            moved = cursor.rowcount
            conn.commit()
        except sqlite3.Error:
            conn.rollback()
            app.logger.exception("Sweeper failed to reset stale DISPATCHED commands")
            return 0
        finally:
            conn.close()
    if moved:
        app.logger.warning("Sweeper returned %d stale DISPATCHED command(s) to PENDING", moved)
        # SSE push (post-commit): re-queued commands are visible again.
        try:
            events.publish("command.changed", {
                "shop_id": None, "command_id": None,
                "status": "PENDING", "requeued": moved, "source": "sweeper",
            })
        except Exception:
            app.logger.exception("SSE publish failed after sweeper requeue")
    return moved


def _sweeper_loop():
    while True:
        time.sleep(SWEEP_INTERVAL_S)
        try:
            sweep_stale_dispatched()
        except Exception:  # never let the sweeper thread die silently
            app.logger.exception("Unexpected sweeper error")


# Dashboard helper: list recent commands (newest first).
@app.route("/api/control/commands", methods=["GET"])
def list_control_commands():
    conn = sqlite3.connect(DATABASE)
    conn.row_factory = sqlite3.Row
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT command_id, shop_id, command_type, fan_level, status,
                   applied_fan_level, error, issued_at, created_at,
                   completed_at, gateway_id, dispatched_at
            FROM control_commands
            ORDER BY id DESC
            LIMIT 50
        """)
        rows = cursor.fetchall()
    finally:
        conn.close()

    return jsonify({"commands": [dict(row) for row in rows]}), 200


# Dashboard helper: last-confirmed and last-requested fan state for a shop.
@app.route("/api/control/state/<int:shop_id>", methods=["GET"])
def get_control_state(shop_id):
    if shop_id not in (1, 2, 3):
        return jsonify({"error": "shop_id must be 1, 2, or 3"}), 422

    conn = sqlite3.connect(DATABASE)
    conn.row_factory = sqlite3.Row
    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT * FROM shop_fan_state WHERE shop_id = ?", (shop_id,)
        )
        row = cursor.fetchone()
    finally:
        conn.close()

    if row is None:
        # Seeded at create_database(); reaching this means the row was
        # manually deleted. Return the empty shape rather than 500.
        return jsonify({
            "shop_id": shop_id,
            "last_confirmed_fan_level": None,
            "last_confirmed_at": None,
            "last_requested_fan_level": None,
            "last_requested_at": None,
            "last_command_id": None
        }), 200

    return jsonify(dict(row)), 200


# Get all readings
@app.route("/api/data", methods=["GET"])
def get_data():
    rows = get_all_data()
    return jsonify([dict(row) for row in rows]), 200


# Get historical readings for a specific shop
@app.route("/api/data/<int:shop_id>", methods=["GET"])
def get_shop_readings(shop_id):
    if shop_id not in (1, 2, 3):
        return jsonify({
            "error": "shop_id must be 1, 2, or 3"
        }), 422

    rows = get_shop_data(shop_id)
    return jsonify([dict(row) for row in rows]), 200


# Get the latest reading for a specific shop
@app.route("/api/data/<int:shop_id>/latest", methods=["GET"])
def get_latest_reading(shop_id):
    if shop_id not in (1, 2, 3):
        return jsonify({
            "error": "shop_id must be 1, 2, or 3"
        }), 422

    row = get_latest_data(shop_id)

    if row is None:
        return jsonify({
            "error": "No data found for this shop"
        }), 404

    return jsonify(dict(row)), 200


# ---------------------------------------------------------------------------
# Bounded historical read API (Phase 2 final integration, MASTER §9).
# The existing GET /api/data/<id> remains UNCHANGED for compatibility (the
# legacy dashboard uses it), but it is unbounded; new dashboard pages use
# THIS endpoint with server-side windowing + pagination metadata instead of
# fetching the whole table and truncating client-side.
#
#   GET /api/data/<shop_id>/history?since=<unix>&until=<unix>
#                                   &limit=<n>&offset=<n>&order=asc|desc
#
# Windowing uses received_at (backend reception time — the reliable clock;
# device `timestamp` is returned per row but the ESP32 clock is not
# guaranteed synchronized). Order is deterministic: received_at, then id.
# ---------------------------------------------------------------------------
@app.route("/api/data/<int:shop_id>/history", methods=["GET"])
def get_shop_history_route(shop_id):
    if shop_id not in (1, 2, 3):
        return jsonify({"error": "shop_id must be 1, 2, or 3"}), 422

    since, err = _int_arg("since")
    if err:
        return jsonify({"error": err}), 422
    if since is not None and since < 0:
        return jsonify({"error": "since must be a non-negative unix timestamp"}), 422
    until, err = _int_arg("until")
    if err:
        return jsonify({"error": err}), 422
    if until is not None and until < 0:
        return jsonify({"error": "until must be a non-negative unix timestamp"}), 422
    if since is not None and until is not None and since > until:
        return jsonify({"error": "since must be <= until"}), 422

    limit, err = _int_arg("limit")
    if err:
        return jsonify({"error": err}), 422
    limit = 300 if limit is None else max(1, min(1000, limit))
    offset, err = _int_arg("offset")
    if err:
        return jsonify({"error": err}), 422
    offset = 0 if offset is None else max(0, offset)

    order = (request.args.get("order") or "asc").lower()
    if order not in ("asc", "desc"):
        return jsonify({"error": "order must be asc or desc"}), 422

    rows, total = get_shop_history(shop_id, since=since, until=until,
                                   limit=limit, offset=offset, order=order)
    return jsonify({
        "shop_id": shop_id,
        "readings": [dict(r) for r in rows],
        "limit": limit,
        "offset": offset,
        "total": total,
        "since": since,
        "until": until,
        "order": order,
        "time_field": "received_at",
    }), 200


# ============================================================================
# Smart Logic additive APIs (2026-10-21; MASTER §7.9). Read-only query routes
# plus a validated acknowledge action. Existing routes are UNCHANGED.
# ============================================================================

_SM_ALERT_SEVERITIES = ("INFO", "WARN", "CRITICAL", "DATA_QUALITY")
_SM_ALERT_STATUSES = ("active", "acknowledged", "resolved")


def _int_arg(name):
    raw = request.args.get(name)
    if raw is None:
        return None, None
    try:
        return int(raw), None
    except (TypeError, ValueError):
        return None, f"{name} must be an integer"


@app.route("/api/decisions", methods=["GET"])
def list_decisions():
    """Persisted decision records (USL Listing P11 schema), newest first.

    Filters: shop_id, since, until (unix seconds), limit (1..500, default 100),
    offset. Unknown filters are ignored; invalid values are rejected.
    """
    shop_id, err = _int_arg("shop_id")
    if err:
        return jsonify({"error": err}), 422
    if shop_id is not None and shop_id not in (1, 2, 3):
        return jsonify({"error": "shop_id must be 1, 2, or 3"}), 422
    since, err = _int_arg("since")
    if err:
        return jsonify({"error": err}), 422
    until, err = _int_arg("until")
    if err:
        return jsonify({"error": err}), 422
    limit, err = _int_arg("limit")
    if err:
        return jsonify({"error": err}), 422
    limit = 100 if limit is None else max(1, min(500, limit))
    offset, err = _int_arg("offset")
    if err:
        return jsonify({"error": err}), 422
    offset = 0 if offset is None else max(0, offset)

    rows = smart_logic_adapter.adapter_for(DATABASE).query_decisions(
        shop_id=shop_id, since=since, until=until, limit=limit, offset=offset)
    return jsonify({"decisions": rows, "limit": limit, "offset": offset}), 200


@app.route("/api/alerts", methods=["GET"])
def list_alerts():
    """Persisted alerts with shop/severity/status/since/until filters +
    pagination. Severities follow the USL fusion families; statuses follow the
    alert lifecycle (active / acknowledged / resolved). `since`/`until` filter
    on last_seen_ts (unix seconds; `since` semantics unchanged). The response
    additionally carries the total match count (additive field) and the full
    lifecycle metadata (ack/resolution/occurrence fields). Read-only: this
    endpoint NEVER mutates alert state."""
    shop_id, err = _int_arg("shop_id")
    if err:
        return jsonify({"error": err}), 422
    if shop_id is not None and shop_id not in (1, 2, 3):
        return jsonify({"error": "shop_id must be 1, 2, or 3"}), 422
    severity = request.args.get("severity")
    if severity is not None and severity not in _SM_ALERT_SEVERITIES:
        return jsonify({"error": "severity must be one of "
                        + ", ".join(_SM_ALERT_SEVERITIES)}), 422
    status = request.args.get("status")
    if status is not None and status not in _SM_ALERT_STATUSES:
        return jsonify({"error": "status must be one of "
                        + ", ".join(_SM_ALERT_STATUSES)}), 422
    since, err = _int_arg("since")
    if err:
        return jsonify({"error": err}), 422
    until, err = _int_arg("until")
    if err:
        return jsonify({"error": err}), 422
    limit, err = _int_arg("limit")
    if err:
        return jsonify({"error": err}), 422
    limit = 100 if limit is None else max(1, min(500, limit))
    offset, err = _int_arg("offset")
    if err:
        return jsonify({"error": err}), 422
    offset = 0 if offset is None else max(0, offset)

    rows, total = smart_logic_adapter.adapter_for(DATABASE).query_alerts(
        shop_id=shop_id, severity=severity, status=status, since=since,
        until=until, limit=limit, offset=offset, with_total=True)
    return jsonify({"alerts": rows, "limit": limit, "offset": offset,
                    "total": total}), 200


@app.route("/api/alerts/<int:alert_id>/acknowledge", methods=["POST"])
def acknowledge_alert(alert_id):
    """State-changing acknowledgement (validated + persisted; read endpoints
    never mutate state). Body: {"shop_id": 1..3, "operator": optional str}."""
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"error": "Invalid JSON body"}), 400
    shop_id = data.get("shop_id")
    if not is_integer(shop_id) or shop_id not in (1, 2, 3):
        return jsonify({"error": "shop_id must be 1, 2, or 3"}), 422
    operator = data.get("operator", "operator")
    if not isinstance(operator, str) or not operator.strip():
        return jsonify({"error": "operator must be a non-empty string"}), 422
    ok = smart_logic_adapter.adapter_for(DATABASE).acknowledge_alert(
        shop_id, alert_id, operator.strip())
    if not ok:
        return jsonify({"error": "alert not found or not active"}), 404
    return jsonify({"ok": True, "alert_id": alert_id,
                    "status": "acknowledged"}), 200


@app.route("/api/alerts/<int:alert_id>/resolve", methods=["POST"])
def resolve_alert(alert_id):
    """Manual operator resolution (validated + persisted; read endpoints never
    mutate state). Body: {"shop_id": 1..3, "operator": optional str,
    "note": optional str}. Only active/acknowledged alerts can be resolved;
    resolving an already-resolved alert returns 404. Manual resolution is
    recorded with resolved_by='manual:<operator>' and the provided note."""
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"error": "Invalid JSON body"}), 400
    shop_id = data.get("shop_id")
    if not is_integer(shop_id) or shop_id not in (1, 2, 3):
        return jsonify({"error": "shop_id must be 1, 2, or 3"}), 422
    operator = data.get("operator", "operator")
    if not isinstance(operator, str) or not operator.strip():
        return jsonify({"error": "operator must be a non-empty string"}), 422
    note = data.get("note", "")
    if not isinstance(note, str):
        return jsonify({"error": "note must be a string"}), 422
    ok = processing.resolve_alert_manual(alert_id, shop_id, operator.strip(),
                                         note.strip(), db_path=DATABASE)
    if not ok:
        return jsonify({"error": "alert not found or already resolved"}), 404
    return jsonify({"ok": True, "alert_id": alert_id,
                    "status": "resolved"}), 200


# ---------------------------------------------------------------------------
# Processing-ledger diagnostics + recovery (2026-10-22, MASTER §6):
# expose the durable processing states so nothing fails silently.
# ---------------------------------------------------------------------------
@app.route("/api/processing/status", methods=["GET"])
def processing_status_route():
    """Ledger state counts + alert lifecycle counts + active tunables."""
    return jsonify(processing.processing_status(db_path=DATABASE)), 200


@app.route("/api/processing/failed", methods=["GET"])
def processing_failed_route():
    """Recent unfinished work (FAILED / RETRY_PENDING / DEAD / stale rows)
    with attempt counts, error text, category, and next-retry times."""
    limit, err = _int_arg("limit")
    if err:
        return jsonify({"error": err}), 422
    limit = 50 if limit is None else max(1, min(500, limit))
    return jsonify(processing.failed_messages(limit=limit, db_path=DATABASE)), 200


@app.route("/api/processing/retry", methods=["POST"])
def processing_retry_route():
    """Operator-triggered bounded reprocessing of unfinished ledger rows.
    Body (optional): {"limit": 1..500}. Overrides backoff windows (manual
    action); never reprocesses DEAD rows (bounded-retry budget exhausted)."""
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"error": "Invalid JSON body"}), 400
    limit = data.get("limit", 50)
    if not is_integer(limit) or not 1 <= limit <= 500:
        return jsonify({"error": "limit must be an integer in 1..500"}), 422
    summary = processing.retry_failed_messages(limit=limit, db_path=DATABASE,
                                               logger=app.logger,
                                               respect_backoff=False)
    return jsonify(summary), 200


@app.route("/api/smart-logic/acknowledge-alarm/<int:shop_id>", methods=["POST"])
def acknowledge_supervisor_alarm(shop_id):
    """Operator acknowledgement releasing ALARM_LATCH (operator-only by USL
    Table 10-7; no automatic release exists)."""
    if shop_id not in (1, 2, 3):
        return jsonify({"error": "shop_id must be 1, 2, or 3"}), 422
    data = request.get_json(silent=True) or {}
    operator = data.get("operator", "operator") if isinstance(data, dict) \
        else "operator"
    ok = smart_logic_adapter.adapter_for(DATABASE).acknowledge_alarm(
        shop_id, operator=str(operator))
    if not ok:
        return jsonify({"error": "no latched alarm for this shop"}), 404
    return jsonify({"ok": True, "shop_id": shop_id}), 200


@app.route("/api/smart-logic/state/<int:shop_id>", methods=["GET"])
def smart_logic_state(shop_id):
    """Compact engine state view for the dashboard (read-only)."""
    if shop_id not in (1, 2, 3):
        return jsonify({"error": "shop_id must be 1, 2, or 3"}), 422
    snap = smart_logic_adapter.adapter_for(DATABASE).state_snapshot(shop_id)
    return jsonify(snap), 200


if __name__ == "__main__":
    # INTEGRATION FIX (2026-10-10):
    # - host stays 0.0.0.0 so the ESP32 gateway on the Wi-Fi LAN can reach the
    #   API. Binding 127.0.0.1 would make the backend unreachable from any
    #   physical device (see docs/INTEGRATION_CONTRACT.md §Network).
    # - port and debug are now configurable via environment variables so the
    #   same code can run behind a different port without edits. debug=True
    #   enables the Werkzeug reloader, which starts a second process and can
    #   double-execute module-level code; the default for a LAN-facing
    #   service is now off and can be re-enabled explicitly for development.
    host = os.environ.get("WSN_HOST", "0.0.0.0")
    port = int(os.environ.get("WSN_PORT", "5000"))
    debug = os.environ.get("WSN_DEBUG", "0").lower() in ("1", "true", "yes")
    if os.environ.get("WSN_SWEEPER", "1").lower() not in ("0", "false", "no"):
        threading.Thread(target=_sweeper_loop, daemon=True,
                         name="stale-dispatched-sweeper").start()
    app.run(host=host, port=port, debug=debug)
