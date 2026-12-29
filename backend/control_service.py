"""control_service.py — reusable backend service for the EXISTING fan command
lifecycle (Smart Logic integration, 2026-10-21).

The creation logic is extracted verbatim from app.py's dashboard route so the
Smart Logic engine and the HTTP route share ONE command path (MASTER §7.10:
"reuse the actual command queue and control interfaces; do not duplicate
command semantics"). Lifecycle and idempotency semantics are unchanged:
PENDING -> DISPATCHED -> EXECUTED/FAILED/TIMEOUT, command_id UNIQUE,
results idempotent (addendum §5 rule 4).
"""

import sqlite3
import time

import database


class CommandCreationError(Exception):
    def __init__(self, message, status=422):
        super().__init__(message)
        self.status = status


def _next_command_id(cursor):
    # Zero-padded sequence based on the max existing numeric suffix (defensive,
    # identical to the original app.py implementation).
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


def create_fan_command(shop_id: int, fan_level: int,
                       command_type: str = "SET_FAN_LEVEL",
                       source: str = "manual") -> dict:
    """Create a PENDING command through the existing schema/queue.

    Returns the command dict. Raises CommandCreationError on validation or
    database failure. `source` is recorded in the command row via the error
    column prefix? No — the existing schema has no source column; the source is
    carried by the caller's audit trail (decision records / HTTP logs) and the
    engine's own verification tracking. This keeps the wire contract unchanged.
    """
    if not isinstance(shop_id, int) or isinstance(shop_id, bool) \
            or shop_id not in (1, 2, 3):
        raise CommandCreationError("shop_id must be 1, 2, or 3")
    if not isinstance(fan_level, int) or isinstance(fan_level, bool) \
            or fan_level not in (0, 1, 2):
        raise CommandCreationError("fan_level must be 0, 1, or 2")
    if command_type != "SET_FAN_LEVEL":
        raise CommandCreationError("command_type must be SET_FAN_LEVEL")

    issued_at = int(time.time())
    created_at = issued_at

    with database.control_write_lock:
        conn = sqlite3.connect(database.DATABASE)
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
            raise CommandCreationError("Database error", status=500)
        finally:
            conn.close()

    return {
        "command_id": command_id,
        "shop_id": shop_id,
        "command_type": command_type,
        "fan_level": fan_level,
        "protocol_version": 1,
        "issued_at": issued_at,
        "status": "PENDING",
    }
