
import os
import json
import sqlite3
import threading
import time

# INTEGRATION FIX (2026-10-10): resolve the database path relative to THIS file
# instead of the current working directory. Previously DATABASE = "wsn.db", so
# the app only worked when launched from the backend/ directory (e.g.
# `python app.py` from backend/). Starting it from any other directory (or via
# a service manager with a different CWD) silently created a second, empty
# database elsewhere. Behavior when launched from backend/ is unchanged.
#
# MERGE ADDITION (2026-10-11, ported from Archive A): WSN_DATABASE_PATH env
# override -- lets deployment and tests relocate the database without code
# edits. When the variable is unset the resolved path is IDENTICAL to the
# 2026-10-10 baseline (file next to app.py), so existing behavior is
# preserved byte-for-byte.
DATABASE = os.environ.get("WSN_DATABASE_PATH") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "wsn.db"
)

# Control-plane write serialization.
#
# Flask's built-in server runs threaded by default. The telemetry routes rely
# on SQLite's INSERT OR IGNORE for idempotency, which is safe under
# concurrency, but the control-plane PENDING -> DISPATCHED transition must be
# a read-modify-write so that two concurrent gateway polls can never receive
# the same command (addendum §7 rule 2). A process-wide lock serializes
# control-plane writes; it does not touch the telemetry routes.
control_write_lock = threading.Lock()


def _migrate_reading_identity(conn: sqlite3.Connection) -> None:
    """MERGE FIX (2026-10-11, ported verbatim from Archive A, tested there and
    re-tested here): replace the legacy (shop_id, sequence_number) uniqueness
    with a timestamped key, preserving rows and the AUTOINCREMENT high-water
    mark.

    The firmware sequence is uint16 and intentionally wraps 65535 -> 1. The
    legacy unique key would permanently reject every later cycle after wrap
    (~7.6 days of continuous 10 s telemetry). The packet timestamp is part of
    the existing wire contract and remains stable across HTTP retries, so
    (shop_id, sequence_number, timestamp) stays idempotent for retried
    requests while permitting normal sequence rollover.
    """
    for index in conn.execute("PRAGMA index_list(readings)").fetchall():
        if not index["unique"]:
            continue
        escaped_name = index["name"].replace('"', '""')
        columns = [
            row["name"]
            for row in conn.execute(f'PRAGMA index_info("{escaped_name}")').fetchall()
        ]
        if columns != ["shop_id", "sequence_number"]:
            continue

        prior_seq_row = conn.execute(
            "SELECT seq FROM sqlite_sequence WHERE name = 'readings'"
        ).fetchone()
        prior_sequence = prior_seq_row["seq"] if prior_seq_row is not None else 0
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("""
                CREATE TABLE readings_v2 (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    shop_id INTEGER NOT NULL CHECK (shop_id IN (1, 2, 3)),
                    sequence_number INTEGER NOT NULL,
                    timestamp INTEGER NOT NULL,
                    customers INTEGER,
                    current_a REAL,
                    power_w REAL,
                    temperature_c REAL,
                    humidity_pct REAL,
                    mq135_raw_adc INTEGER,
                    fan_level INTEGER,
                    received_at INTEGER NOT NULL,
                    UNIQUE (shop_id, sequence_number, timestamp)
                )
            """)
            conn.execute("""
                INSERT INTO readings_v2
                    (id, shop_id, sequence_number, timestamp, customers, current_a,
                     power_w, temperature_c, humidity_pct, mq135_raw_adc, fan_level, received_at)
                SELECT id, shop_id, sequence_number, timestamp, customers, current_a,
                       power_w, temperature_c, humidity_pct, mq135_raw_adc, fan_level, received_at
                FROM readings
            """)
            conn.execute("DROP TABLE readings")
            conn.execute("ALTER TABLE readings_v2 RENAME TO readings")
            # Preserve the old AUTOINCREMENT high-water mark even if the
            # highest historical row had already been deleted.
            current_seq = conn.execute(
                "SELECT seq FROM sqlite_sequence WHERE name = 'readings'"
            ).fetchone()
            if current_seq is None:
                conn.execute(
                    "INSERT INTO sqlite_sequence(name, seq) VALUES ('readings', ?)",
                    (prior_sequence,),
                )
            elif prior_sequence > current_seq["seq"]:
                conn.execute(
                    "UPDATE sqlite_sequence SET seq = ? WHERE name = 'readings'",
                    (prior_sequence,),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        return


def _make_customers_nullable(conn: sqlite3.Connection) -> None:
    """Occupancy-null fix (2026-11-26, §6.3): the readings table must accept
    a NULL customers value. The wire contract keeps the field REQUIRED
    (present), but the API now permits null so a missing/invalid occupancy
    reading no longer rejects the whole packet; NULL is stored verbatim and
    the Smart Logic occupancy validator applies HOLD / derived fallback.

    SQLite cannot drop a NOT NULL constraint in place, so databases still
    carrying the old constraint are rebuilt with the same
    preserve-rows-and-identity pattern used by _migrate_reading_identity.
    No-op on fresh databases (already created nullable) and on databases
    migrated by a previous startup. Must run AFTER the additive
    people_in_total / people_out_total ALTERs so the rebuild carries them.
    """
    cust = next(
        (r for r in conn.execute("PRAGMA table_info(readings)").fetchall()
         if r["name"] == "customers"), None)
    if cust is None or not cust["notnull"]:
        return

    prior_seq_row = conn.execute(
        "SELECT seq FROM sqlite_sequence WHERE name = 'readings'").fetchone()
    prior_sequence = prior_seq_row["seq"] if prior_seq_row is not None else 0
    # Participate in the caller's transaction when one is already open
    # (migration test harnesses reuse a connection mid-transaction); only
    # own the transaction when we started it.
    owns_txn = not conn.in_transaction
    if owns_txn:
        conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("""
            CREATE TABLE readings_nullable (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                shop_id INTEGER NOT NULL CHECK (shop_id IN (1, 2, 3)),
                sequence_number INTEGER NOT NULL,
                timestamp INTEGER NOT NULL,
                customers INTEGER,
                current_a REAL,
                power_w REAL,
                temperature_c REAL,
                humidity_pct REAL,
                mq135_raw_adc INTEGER,
                fan_level INTEGER,
                received_at INTEGER NOT NULL,
                people_in_total INTEGER,
                people_out_total INTEGER,
                UNIQUE (shop_id, sequence_number, timestamp)
            )
        """)
        conn.execute("""
            INSERT INTO readings_nullable
                (id, shop_id, sequence_number, timestamp, customers, current_a,
                 power_w, temperature_c, humidity_pct, mq135_raw_adc, fan_level,
                 received_at, people_in_total, people_out_total)
            SELECT id, shop_id, sequence_number, timestamp, customers, current_a,
                   power_w, temperature_c, humidity_pct, mq135_raw_adc, fan_level,
                   received_at, people_in_total, people_out_total
            FROM readings
        """)
        conn.execute("DROP TABLE readings")
        conn.execute("ALTER TABLE readings_nullable RENAME TO readings")
        # Preserve the old AUTOINCREMENT high-water mark even if the highest
        # historical row had already been deleted (same policy as the
        # identity migration above).
        current_seq = conn.execute(
            "SELECT seq FROM sqlite_sequence WHERE name = 'readings'"
        ).fetchone()
        if current_seq is None:
            conn.execute(
                "INSERT INTO sqlite_sequence(name, seq) VALUES ('readings', ?)",
                (prior_sequence,),
            )
        elif prior_sequence > current_seq["seq"]:
            conn.execute(
                "UPDATE sqlite_sequence SET seq = ? WHERE name = 'readings'",
                (prior_sequence,),
            )
        if owns_txn:
            conn.commit()
    except Exception:
        if owns_txn:
            conn.rollback()
        raise


def _additive_smart_logic_migrations(conn: sqlite3.Connection) -> None:
    """Smart Logic integration (2026-10-21): additive, non-destructive migrations.

    1. readings gains two NULLABLE columns (people_in_total / people_out_total)
       for the cumulative IR counters (MASTER prompt §6.3). Legacy rows keep
       NULL = 'counters absent' — never zero-converted.
    2. smart_logic_decisions / smart_logic_alerts store the engine's decision
       records and alert lifecycle (USL Listing P11). Existing tables and rows
       are untouched; every statement is IF NOT EXISTS / guarded ALTER.
    """
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(readings)")}
    if "people_in_total" not in cols:
        conn.execute("ALTER TABLE readings ADD COLUMN people_in_total INTEGER")
    if "people_out_total" not in cols:
        conn.execute("ALTER TABLE readings ADD COLUMN people_out_total INTEGER")

    # Occupancy-null fix (2026-11-26): after the counter columns exist, make
    # the customers column nullable on databases created before this fix.
    _make_customers_nullable(conn)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS smart_logic_decisions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            shop_id INTEGER NOT NULL CHECK (shop_id IN (1, 2, 3)),
            tick_ts REAL NOT NULL,
            created_at INTEGER NOT NULL,
            payload_json TEXT NOT NULL,
            UNIQUE (shop_id, tick_ts)
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_sld_shop_ts "
        "ON smart_logic_decisions(shop_id, tick_ts)")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS smart_logic_alerts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            shop_id INTEGER NOT NULL CHECK (shop_id IN (1, 2, 3)),
            rule_id TEXT NOT NULL,
            severity TEXT NOT NULL,
            message TEXT NOT NULL,
            condition_key TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'active'
                CHECK (status IN ('active', 'acknowledged', 'resolved')),
            first_seen_ts REAL NOT NULL,
            last_seen_ts REAL NOT NULL,
            acknowledged_at REAL,
            acknowledged_by TEXT,
            resolved_at REAL,
            evidence_json TEXT,
            UNIQUE (shop_id, condition_key)
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_sla_shop_sev "
        "ON smart_logic_alerts(shop_id, severity, status)")

    # -------------------------------------------------------------------
    # Alert-lifecycle completion migration (2026-10-22, MASTER §3/§4).
    # ADDITIVE ONLY: nullable columns / columns with defaults; existing rows
    # are preserved and backfilled below. Columns:
    #   node_id          node identity (== shop_id in this one-node-per-shop
    #                    deployment; explicit per alert-schema requirement)
    #   decision_id      id of the smart_logic_decisions row that last
    #                    observed/updated this incident (traceability)
    #   max_severity     high-water severity mark (never lowered; policy:
    #                    downgrades of the live severity are allowed only for
    #                    the SAME continuing condition, the high-water mark is
    #                    retained for audit)
    #   occurrences      number of distinct episodes (reopen after resolve -> +1)
    #   clean_streak     consecutive recovery-evidence ticks WITHOUT the
    #                    condition (resolution hysteresis, see processing.py)
    #   updated_at       last lifecycle update time (unix seconds)
    #   resolved_by      'auto_recovery' | 'node_online' | 'manual' (who/what
    #                    resolved the incident)
    #   resolved_reason  free-text reason/note recorded with the resolution
    # -------------------------------------------------------------------
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(smart_logic_alerts)")}
    alert_col_defs = (
        ("node_id", "INTEGER"),
        ("decision_id", "INTEGER"),
        ("max_severity", "TEXT"),
        ("occurrences", "INTEGER NOT NULL DEFAULT 1"),
        ("clean_streak", "INTEGER NOT NULL DEFAULT 0"),
        ("updated_at", "REAL"),
        ("resolved_by", "TEXT"),
        ("resolved_reason", "TEXT"),
    )
    for name, decl in alert_col_defs:
        if name not in cols:
            conn.execute(f"ALTER TABLE smart_logic_alerts ADD COLUMN {name} {decl}")
    # Backfill (idempotent): existing incidents get node identity, a severity
    # high-water mark and an updated_at of their last_seen.
    conn.execute("""
        UPDATE smart_logic_alerts SET node_id = shop_id WHERE node_id IS NULL
    """)
    conn.execute("""
        UPDATE smart_logic_alerts SET max_severity = severity
        WHERE max_severity IS NULL
    """)
    conn.execute("""
        UPDATE smart_logic_alerts SET updated_at = last_seen_ts
        WHERE updated_at IS NULL
    """)
    # Query-supporting indexes for the alert API (status + recency ordering).
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_sla_status_seen "
        "ON smart_logic_alerts(status, last_seen_ts)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_sla_shop_status "
        "ON smart_logic_alerts(shop_id, status)")

    # -------------------------------------------------------------------
    # Phase 2 final integration (2026-10-22, MASTER §9): bounded historical
    # queries filter/window on received_at (backend reception time), so the
    # readings table gains a shop+received_at index. ADDITIVE and idempotent.
    # -------------------------------------------------------------------
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_readings_shop_received "
        "ON readings(shop_id, received_at)")

    # -------------------------------------------------------------------
    # Durable processing ledger (2026-10-22, MASTER §6): inbox record for
    # every accepted telemetry/status message. Enables (a) restart-safe
    # duplicate detection, (b) explicit processing states, (c) bounded retry,
    # (d) failure diagnostics, (e) recovery of interrupted work.
    # msg_key mirrors the durable dedup identities of the backing tables:
    #   reading     -> "reading:{shop_id}:{sequence_number}:{timestamp}"
    #   node_status -> "node_status:{shop_id}:{status}:{event_at}"
    # A timestamp ALONE is never used as identity (collisions possible).
    # States: PENDING -> PROCESSING -> PROCESSED
    #              |            \-> FAILED -> (retry) -> PROCESSED | DEAD
    # --------------------------------------------------------------
    conn.execute("""
        CREATE TABLE IF NOT EXISTS processing_ledger (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            msg_key TEXT NOT NULL UNIQUE,
            kind TEXT NOT NULL CHECK (kind IN
                ('reading', 'node_status')),
            shop_id INTEGER,
            status TEXT NOT NULL DEFAULT 'PENDING'
                CHECK (status IN ('PENDING', 'PROCESSING', 'PROCESSED',
                                  'FAILED', 'RETRY_PENDING', 'DEAD')),
            attempts INTEGER NOT NULL DEFAULT 0,
            last_error TEXT,
            error_category TEXT CHECK (error_category IN
                ('transient', 'permanent', 'validation')),
            payload_json TEXT NOT NULL,
            received_at INTEGER NOT NULL,
            next_retry_at REAL,
            started_at REAL,
            completed_at REAL,
            decision_id INTEGER,
            UNIQUE (msg_key)
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_pl_status "
        "ON processing_ledger(status, next_retry_at)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_pl_shop_kind "
        "ON processing_ledger(shop_id, kind, status)")



_FAN_LEVEL_FIELDS = {
    "fan_level", "applied_fan_level", "last_confirmed_fan_level",
    "last_requested_fan_level", "required_fan_level", "executable_fan_level",
    "desired_fan_level", "commanded_fan", "target_fan", "demand_level",
    "thermal_demand_level", "air_demand_level", "base_required_level",
    "required_level", "occupancy_demand",
}


def _remap_fan_levels_in_json(value, key=None):
    """Convert persisted decision/state payloads from the retired 0..3 scale.

    Old meanings were OFF=0, LOW=1, MEDIUM=2, HIGH=3. New meanings are
    OFF=0, MEDIUM=1, HIGH=2; therefore old LOW and MEDIUM both become MEDIUM.
    Only fields that represent fan levels are touched. Generic numeric values
    and unrelated text such as LOW activity/severity are left unchanged.
    """
    if isinstance(value, dict):
        return {k: _remap_fan_levels_in_json(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [_remap_fan_levels_in_json(item, key) for item in value]
    if key in _FAN_LEVEL_FIELDS or key == "fan":
        if isinstance(value, int) and not isinstance(value, bool):
            return {0: 0, 1: 1, 2: 1, 3: 2}.get(value, value)
        if key == "fan" and isinstance(value, str):
            return {"OFF": "OFF", "LOW": "MEDIUM", "MEDIUM": "MEDIUM",
                    "HIGH": "HIGH"}.get(value.upper(), value)
    return value


def _migrate_fan_level_scale(conn: sqlite3.Connection) -> None:
    """Migrate persisted fan-level values/schema from 4 states to 3 states.

    The legacy levels were OFF=0, LOW=1, MEDIUM=2, HIGH=3. The current
    contract is OFF=0, MEDIUM=1, HIGH=2. Existing historical LOW and MEDIUM
    records are both represented as MEDIUM after this one-time migration.
    This function is guarded by the old CHECK clause and is idempotent.
    """
    table = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='control_commands'"
    ).fetchone()
    if table is None or not table["sql"]:
        return
    import re
    has_legacy_check = bool(re.search(
        r"IN\s*\(\s*0\s*,\s*1\s*,\s*2\s*,\s*3\s*\)",
        table["sql"], re.IGNORECASE))
    if not has_legacy_check:
        return

    owns_txn = not conn.in_transaction
    if owns_txn:
        conn.execute("BEGIN IMMEDIATE")
    try:
        old_seq_row = conn.execute(
            "SELECT seq FROM sqlite_sequence WHERE name='control_commands'"
        ).fetchone()
        old_seq = old_seq_row["seq"] if old_seq_row else 0

        conn.execute("""
            CREATE TABLE control_commands_v2 (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                command_id TEXT NOT NULL UNIQUE,
                shop_id INTEGER NOT NULL CHECK (shop_id IN (1, 2, 3)),
                command_type TEXT NOT NULL,
                fan_level INTEGER NOT NULL CHECK (fan_level IN (0, 1, 2)),
                protocol_version INTEGER NOT NULL DEFAULT 1,
                issued_at INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'PENDING'
                    CHECK (status IN ('PENDING', 'DISPATCHED', 'ACCEPTED',
                                      'EXECUTED', 'FAILED', 'TIMEOUT')),
                created_at INTEGER NOT NULL,
                gateway_id TEXT,
                dispatched_at INTEGER,
                completed_at INTEGER,
                applied_fan_level INTEGER
                    CHECK (applied_fan_level IS NULL OR applied_fan_level IN (0, 1, 2)),
                error TEXT
            )
        """)
        conn.execute("""
            INSERT INTO control_commands_v2 (
                id, command_id, shop_id, command_type, fan_level,
                protocol_version, issued_at, status, created_at, gateway_id,
                dispatched_at, completed_at, applied_fan_level, error
            )
            SELECT id, command_id, shop_id, command_type,
                   CASE fan_level WHEN 0 THEN 0 WHEN 1 THEN 1
                        WHEN 2 THEN 1 WHEN 3 THEN 2 END,
                   protocol_version, issued_at, status, created_at, gateway_id,
                   dispatched_at, completed_at,
                   CASE applied_fan_level WHEN 0 THEN 0 WHEN 1 THEN 1
                        WHEN 2 THEN 1 WHEN 3 THEN 2 ELSE NULL END,
                   error
            FROM control_commands
        """)
        conn.execute("DROP TABLE control_commands")
        conn.execute("ALTER TABLE control_commands_v2 RENAME TO control_commands")
        current_seq = conn.execute(
            "SELECT seq FROM sqlite_sequence WHERE name='control_commands'"
        ).fetchone()
        if current_seq is None:
            conn.execute(
                "INSERT INTO sqlite_sequence(name, seq) VALUES ('control_commands', ?)",
                (old_seq,))
        elif old_seq > current_seq["seq"]:
            conn.execute(
                "UPDATE sqlite_sequence SET seq=? WHERE name='control_commands'",
                (old_seq,))

        # Historical telemetry and lifecycle rows are kept, with their values
        # translated to the new meanings rather than left as invalid level 3.
        for table_name, column in (
            ("readings", "fan_level"),
            ("control_results", "applied_fan_level"),
            ("shop_fan_state", "last_confirmed_fan_level"),
            ("shop_fan_state", "last_requested_fan_level"),
        ):
            cols = {r["name"] for r in conn.execute(
                f'PRAGMA table_info("{table_name}")').fetchall()}
            if column in cols:
                conn.execute(f"""
                    UPDATE "{table_name}"
                    SET "{column}" = CASE "{column}"
                        WHEN 0 THEN 0 WHEN 1 THEN 1 WHEN 2 THEN 1 WHEN 3 THEN 2
                        ELSE "{column}" END
                    WHERE "{column}" IN (1, 2, 3)
                """)

        # Remap only documented fan-level keys within stored Smart Logic JSON.
        for table_name, column in (
            ("smart_logic_decisions", "payload_json"),
            ("smart_logic_state", "state_json"),
        ):
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (table_name,)).fetchone()
            if not exists:
                continue
            for row in conn.execute(
                    f'SELECT rowid AS _rowid, "{column}" FROM "{table_name}"').fetchall():
                try:
                    payload = json.loads(row[column])
                    converted = _remap_fan_levels_in_json(payload)
                    conn.execute(
                        f'UPDATE "{table_name}" SET "{column}"=? WHERE rowid=?',
                        (json.dumps(converted, separators=(",", ":")), row["_rowid"]))
                except (TypeError, ValueError, json.JSONDecodeError):
                    # Preserve an unparsable legacy payload; runtime readers
                    # already handle corrupt state as degraded state.
                    continue

        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_cc_status ON control_commands(status)")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_cc_gateway "
            "ON control_commands(gateway_id, status)")
        if owns_txn:
            conn.commit()
    except Exception:
        if owns_txn:
            conn.rollback()
        raise

def _additive_intelligence_migrations(conn: sqlite3.Connection) -> None:
    """Occupancy Intelligence (Module A) + Rule-Based Fan Logic (Module B)
    additive migrations (2026-12-04). CREATE TABLE IF NOT EXISTS / guarded
    ALTER only — safe on an existing wsn.db, no legacy table or row is
    touched, and the migration is idempotent across restarts.

    occupancy_peak_events   peak history (hysteresis state machine; ACTIVE
                            rows carry NULL ended_at/duration by contract)
    occupancy_hourly        per-shop hourly aggregates (incremental upserts;
                            sum/count form keeps O(1) average updates)
    occupancy_shop_profiles per-shop cumulative behaviour profile
    occupancy_engine_state  per-shop bounded rolling-state snapshot for
                            restart recovery (windows themselves rebuild from
                            the EXISTING readings table — the raw source)
    fan_logic_decisions     Module B decisions + command-outbox trace
    """
    conn.execute("""
        CREATE TABLE IF NOT EXISTS occupancy_peak_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            shop_id INTEGER NOT NULL CHECK (shop_id IN (1, 2, 3)),
            started_at REAL NOT NULL,
            ended_at REAL,
            max_occupancy INTEGER,
            avg_occupancy REAL,
            duration_s REAL,
            status TEXT NOT NULL DEFAULT 'ACTIVE'
                CHECK (status IN ('ACTIVE', 'COMPLETED')),
            samples INTEGER NOT NULL DEFAULT 0,
            UNIQUE (shop_id, started_at)
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ope_shop_start "
        "ON occupancy_peak_events(shop_id, started_at)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ope_status "
        "ON occupancy_peak_events(status, started_at)")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS occupancy_hourly (
            shop_id INTEGER NOT NULL CHECK (shop_id IN (1, 2, 3)),
            hour_bucket INTEGER NOT NULL,
            sum_occupancy REAL NOT NULL DEFAULT 0,
            samples INTEGER NOT NULL DEFAULT 0,
            min_occupancy INTEGER,
            max_occupancy INTEGER,
            entries INTEGER NOT NULL DEFAULT 0,
            exits INTEGER NOT NULL DEFAULT 0,
            busy_seconds REAL NOT NULL DEFAULT 0,
            peak_events INTEGER NOT NULL DEFAULT 0,
            updated_at INTEGER NOT NULL,
            PRIMARY KEY (shop_id, hour_bucket)
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_oh_bucket "
        "ON occupancy_hourly(hour_bucket, shop_id)")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS occupancy_shop_profiles (
            shop_id INTEGER PRIMARY KEY CHECK (shop_id IN (1, 2, 3)),
            sum_occupancy REAL NOT NULL DEFAULT 0,
            samples INTEGER NOT NULL DEFAULT 0,
            min_occupancy INTEGER,
            max_occupancy INTEGER,
            total_entries INTEGER,
            total_exits INTEGER,
            counters_known INTEGER NOT NULL DEFAULT 0,
            peak_count INTEGER NOT NULL DEFAULT 0,
            busy_seconds REAL NOT NULL DEFAULT 0,
            peak_duration_sum REAL NOT NULL DEFAULT 0,
            peak_duration_n INTEGER NOT NULL DEFAULT 0,
            first_seen_ts REAL,
            last_seen_ts REAL,
            updated_at INTEGER NOT NULL
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS occupancy_engine_state (
            shop_id INTEGER PRIMARY KEY CHECK (shop_id IN (1, 2, 3)),
            state_json TEXT NOT NULL,
            algorithm_version TEXT NOT NULL,
            updated_at INTEGER NOT NULL
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS fan_logic_decisions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            shop_id INTEGER NOT NULL CHECK (shop_id IN (1, 2, 3)),
            tick_ts REAL NOT NULL,
            created_at INTEGER NOT NULL,
            source_timestamp INTEGER,
            temperature_c REAL,
            temperature_validity TEXT
                CHECK (temperature_validity IN
                       ('valid', 'invalid', 'missing')),
            temperature_age_seconds REAL,
            occupancy INTEGER,
            occupancy_validity TEXT,
            occupancy_source TEXT,
            occupancy_hold_reason TEXT,
            matched_rule TEXT
                CHECK (matched_rule IS NULL OR
                       matched_rule IN ('HIGH', 'OFF', 'MEDIUM')),
            baseline_rule TEXT
                CHECK (baseline_rule IS NULL OR
                       baseline_rule IN ('HIGH', 'OFF', 'MEDIUM')),
            recommended_fan_level INTEGER
                CHECK (recommended_fan_level IS NULL OR
                       recommended_fan_level IN (0, 1, 2)),
            recommended_pwm INTEGER
                CHECK (recommended_pwm IS NULL OR
                       recommended_pwm IN (0, 675, 1023)),
            reason TEXT NOT NULL,
            decision_status TEXT NOT NULL
                CHECK (decision_status IN ('VALID', 'UNAVAILABLE', 'STALE')),
            unavailable_reason TEXT,
            execution_mode TEXT NOT NULL DEFAULT 'RECOMMENDATION_ONLY',
            command_id TEXT,
            command_status TEXT NOT NULL DEFAULT 'NOT_ISSUED',
            hysteresis_enabled INTEGER NOT NULL DEFAULT 0,
            hysteresis_applied INTEGER NOT NULL DEFAULT 0,
            config_version TEXT NOT NULL,
            data_source TEXT NOT NULL DEFAULT 'REAL',
            UNIQUE (shop_id, tick_ts)
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_fld_shop_ts "
        "ON fan_logic_decisions(shop_id, tick_ts)")
    # Additive command-trace columns: older Module-B databases are migrated
    # in place without dropping decision history.
    fld_columns = {r[1] for r in conn.execute(
        "PRAGMA table_info(fan_logic_decisions)").fetchall()}
    if "command_id" not in fld_columns:
        conn.execute("ALTER TABLE fan_logic_decisions ADD COLUMN command_id TEXT")
    if "command_status" not in fld_columns:
        conn.execute(
            "ALTER TABLE fan_logic_decisions ADD COLUMN command_status TEXT "
            "NOT NULL DEFAULT 'NOT_ISSUED'")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_fld_status "
        "ON fan_logic_decisions(decision_status, tick_ts)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_fld_command_id "
        "ON fan_logic_decisions(command_id)")


def _additive_ormax_module3_migrations(conn: sqlite3.Connection) -> None:
    """OrMax Shadow Engine + Module 3 (Hardware-Aware Power & Energy)
    additive migrations (2026-12-04). CREATE TABLE IF NOT EXISTS only —
    safe on an existing wsn.db, no legacy table or row is touched,
    idempotent across restarts.

    ormax_shadow_decisions   OrMax shadow/primary inference records (one row
                             per accepted reading; baseline comparison and
                             agreement persisted alongside; NEVER a command)
    power_calibration        per-shop per-level robust calibration stats
                             (Median/MAD/n/status) — read-model mirror of
                             the engine's bounded calibration state
    power_energy_intervals   per-tick measured-energy intervals (audit trail;
                             UNIQUE(shop_id, tick_ts) makes reprocessing
                             idempotent — no double counting)
    shop_energy_daily        idempotent per-day read-model: absolute Wh
                             recomputed from the engine's cumulative
                             accumulator minus the day-start marker
                             (self-healing after restarts, never additive-
                             drift prone)
    hw_electrical_events     hardware-aware electrical anomaly events
                             (ACTIVE/RECOVERED lifecycle, deduped per
                             shop+kind)
    """
    conn.execute("""
        CREATE TABLE IF NOT EXISTS ormax_shadow_decisions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            shop_id INTEGER NOT NULL CHECK (shop_id IN (1, 2, 3)),
            tick_ts REAL NOT NULL,
            created_at INTEGER NOT NULL,
            source_timestamp INTEGER,
            temperature_c REAL,
            occupancy INTEGER,
            input_validity TEXT NOT NULL,
            prediction_status TEXT NOT NULL
                CHECK (prediction_status IN ('VALID', 'UNAVAILABLE', 'STALE')),
            unavailable_reason TEXT,
            baseline_fan_level INTEGER
                CHECK (baseline_fan_level IS NULL OR baseline_fan_level IN (0, 1, 2)),
            baseline_rule TEXT
                CHECK (baseline_rule IS NULL OR
                       baseline_rule IN ('HIGH', 'OFF', 'MEDIUM')),
            ormax_fan_level INTEGER
                CHECK (ormax_fan_level IS NULL OR ormax_fan_level IN (0, 1, 2)),
            ormax_pwm INTEGER
                CHECK (ormax_pwm IS NULL OR ormax_pwm IN (0, 675, 1023)),
            prob_off REAL,
            prob_medium REAL,
            prob_high REAL,
            explanation TEXT,
            model_version TEXT NOT NULL,
            effective_config_json TEXT NOT NULL,
            out_of_range_flags TEXT,
            agreement TEXT NOT NULL
                CHECK (agreement IN ('AGREE', 'MISMATCH', 'NOT_EVALUATED')),
            recommendation_authority TEXT NOT NULL DEFAULT 'baseline'
                CHECK (recommendation_authority IN ('baseline', 'ormax')),
            execution_mode TEXT NOT NULL DEFAULT 'SHADOW_INFERENCE'
                CHECK (execution_mode IN ('SHADOW_INFERENCE',
                                          'PRIMARY_INFERENCE')),
            data_source TEXT NOT NULL DEFAULT 'REAL',
            UNIQUE (shop_id, tick_ts)
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_osd_shop_ts "
        "ON ormax_shadow_decisions(shop_id, tick_ts)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_osd_agreement "
        "ON ormax_shadow_decisions(agreement, tick_ts)")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS power_calibration (
            shop_id INTEGER NOT NULL CHECK (shop_id IN (1, 2, 3)),
            fan_type TEXT NOT NULL,
            level INTEGER NOT NULL CHECK (level IN (0, 1, 2)),
            median_a REAL,
            mad_a REAL,
            n_samples INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'NOT_CALIBRATED'
                CHECK (status IN ('CALIBRATED', 'NOT_CALIBRATED')),
            scope TEXT NOT NULL,
            updated_at INTEGER NOT NULL,
            PRIMARY KEY (shop_id, level)
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS power_energy_intervals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            shop_id INTEGER NOT NULL CHECK (shop_id IN (1, 2, 3)),
            tick_ts REAL NOT NULL,
            integrated_wh REAL NOT NULL DEFAULT 0,
            gap_skipped INTEGER NOT NULL DEFAULT 0,
            power_w REAL,
            created_at INTEGER NOT NULL,
            UNIQUE (shop_id, tick_ts)
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_pei_shop_ts "
        "ON power_energy_intervals(shop_id, tick_ts)")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS shop_energy_daily (
            shop_id INTEGER NOT NULL CHECK (shop_id IN (1, 2, 3)),
            day_bucket INTEGER NOT NULL,
            wh_total REAL NOT NULL DEFAULT 0,
            engine_wh_latest REAL,
            engine_wh_day_start REAL,
            engine_state_reset INTEGER NOT NULL DEFAULT 0,
            last_tick_ts REAL,
            updated_at INTEGER NOT NULL,
            PRIMARY KEY (shop_id, day_bucket)
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS hw_electrical_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            shop_id INTEGER NOT NULL CHECK (shop_id IN (1, 2, 3)),
            kind TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'ACTIVE'
                CHECK (status IN ('ACTIVE', 'RECOVERED')),
            first_seen_ts REAL NOT NULL,
            last_seen_ts REAL NOT NULL,
            recovered_at REAL,
            evidence_json TEXT,
            UNIQUE (shop_id, kind, status)
        )
    """)


def create_database():
    conn = sqlite3.connect(DATABASE)
    # Row factory is required by _migrate_reading_identity (index-name access);
    # harmless for the rest of this function (no row reads below).
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS readings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            shop_id INTEGER NOT NULL CHECK (shop_id IN (1, 2, 3)),
            sequence_number INTEGER NOT NULL,
            timestamp INTEGER NOT NULL,
            -- customers is nullable (2026-11-26 §6.3): the field stays
            -- REQUIRED in the wire contract but null is accepted so a
            -- missing/invalid occupancy reading never rejects the packet;
            -- NULL is stored verbatim, never zero-converted.
            customers INTEGER,
            current_a REAL,
            power_w REAL,
            temperature_c REAL,
            humidity_pct REAL,
            mq135_raw_adc INTEGER,
            fan_level INTEGER,
            received_at INTEGER NOT NULL,
            UNIQUE (shop_id, sequence_number, timestamp)
        )
    """)

    # MERGE FIX (2026-10-11): rebuild legacy databases in place. No-op on
    # databases already carrying the timestamped unique key. Runs inside the
    # startup path (app.py calls create_database() at import) and is fully
    # additive: existing rows, ids, and the AUTOINCREMENT watermark survive.
    _migrate_reading_identity(conn)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS node_status (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            shop_id INTEGER NOT NULL CHECK (shop_id IN (1, 2, 3)),
            status TEXT NOT NULL CHECK (status IN ('ONLINE', 'OFFLINE')),
            event_at INTEGER NOT NULL,
            stored_at INTEGER NOT NULL,
            UNIQUE (shop_id, status, event_at)
        )
    """)

    # -----------------------------------------------------------------------
    # Control-plane tables (ADDITIVE -- telemetry tables above are UNCHANGED).
    # Schema per docs/ALAA_TO_HOSSAM_API_CONTRACT_ADDENDUM_CONTROL.md §6 and
    # backend/control_commands_migration.sql. Safe to run on an existing
    # wsn.db: CREATE TABLE IF NOT EXISTS does not touch existing rows.
    # -----------------------------------------------------------------------
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS control_commands (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            command_id TEXT NOT NULL UNIQUE,
            shop_id INTEGER NOT NULL CHECK (shop_id IN (1, 2, 3)),
            command_type TEXT NOT NULL,
            fan_level INTEGER NOT NULL CHECK (fan_level IN (0, 1, 2)),
            protocol_version INTEGER NOT NULL DEFAULT 1,
            issued_at INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'PENDING'
                CHECK (status IN ('PENDING', 'DISPATCHED', 'ACCEPTED',
                                  'EXECUTED', 'FAILED', 'TIMEOUT')),
            created_at INTEGER NOT NULL,
            gateway_id TEXT,
            dispatched_at INTEGER,
            completed_at INTEGER,
            applied_fan_level INTEGER,
            error TEXT
        )
    """)

    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_cc_status ON control_commands(status)"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_cc_gateway "
        "ON control_commands(gateway_id, status)"
    )

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS control_results (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            command_id TEXT NOT NULL,
            shop_id INTEGER NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('EXECUTED', 'FAILED', 'TIMEOUT')),
            applied_fan_level INTEGER,
            error TEXT NOT NULL DEFAULT '',
            executed_at INTEGER NOT NULL,
            received_at INTEGER NOT NULL,
            UNIQUE (command_id)
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS shop_fan_state (
            shop_id INTEGER PRIMARY KEY CHECK (shop_id IN (1, 2, 3)),
            last_confirmed_fan_level INTEGER,
            last_confirmed_at INTEGER,
            last_requested_fan_level INTEGER,
            last_requested_at INTEGER,
            last_command_id TEXT
        )
    """)

    # Seed placeholder rows so UPDATEs on shop_fan_state always hit a row.
    for sid in (1, 2, 3):
        cursor.execute(
            "INSERT OR IGNORE INTO shop_fan_state(shop_id) VALUES (?)", (sid,)
        )

    # Smart Logic additive migrations (guarded; no legacy data is touched).
    _additive_smart_logic_migrations(conn)

    # Occupancy Intelligence + Fan Logic additive migrations (2026-12-04;
    # guarded, idempotent, safe on an existing wsn.db).
    _additive_intelligence_migrations(conn)

    # OrMax Shadow Engine + Module 3 additive migrations (2026-12-04;
    # guarded, idempotent, safe on an existing wsn.db).
    _additive_ormax_module3_migrations(conn)

    # One-time migration of the retired OFF/LOW/MEDIUM/HIGH fan scale.
    _migrate_fan_level_scale(conn)

    conn.commit()
    conn.close()


def get_all_data():
    conn = sqlite3.connect(DATABASE)
    conn.row_factory = sqlite3.Row

    cursor = conn.cursor()
    cursor.execute("""
        SELECT *
        FROM readings
        ORDER BY id DESC
    """)

    rows = cursor.fetchall()
    conn.close()

    return rows


def get_shop_data(shop_id):
    conn = sqlite3.connect(DATABASE)
    conn.row_factory = sqlite3.Row

    cursor = conn.cursor()
    cursor.execute("""
        SELECT *
        FROM readings
        WHERE shop_id = ?
        ORDER BY id DESC
    """, (shop_id,))

    rows = cursor.fetchall()
    conn.close()

    return rows


def get_latest_data(shop_id):
    conn = sqlite3.connect(DATABASE)
    conn.row_factory = sqlite3.Row

    cursor = conn.cursor()
    cursor.execute("""
        SELECT *
        FROM readings
        WHERE shop_id = ?
        ORDER BY id DESC
        LIMIT 1
    """, (shop_id,))

    row = cursor.fetchone()
    conn.close()

    return row


# ---------------------------------------------------------------------------
# Bounded historical window query (Phase 2 final integration, MASTER §9).
# Filters and orders on received_at (backend reception time): device `timestamp`
# is part of the wire contract but the ESP32 clock is NOT guaranteed
# synchronized, so received_at is the reliable monotonic ordering for chart
# windows. Both values are returned so the UI can distinguish them.
# ---------------------------------------------------------------------------
def get_shop_history(shop_id, since=None, until=None, limit=300, offset=0,
                     order="asc"):
    """One bounded, filtered window of a shop's readings.

    Returns (rows, total) where rows is ascending or descending by
    received_at (order param, tie-broken by id) and total is the number of
    matching rows IGNORING limit/offset (pagination metadata).
    """
    direction = "ASC" if order == "asc" else "DESC"
    sql = "SELECT * FROM readings WHERE shop_id = ?"
    count_sql = "SELECT COUNT(*) FROM readings WHERE shop_id = ?"
    args: list = [shop_id]
    if since is not None:
        sql += " AND received_at >= ?"
        count_sql += " AND received_at >= ?"
        args.append(int(since))
    if until is not None:
        sql += " AND received_at <= ?"
        count_sql += " AND received_at <= ?"
        args.append(int(until))
    conn = sqlite3.connect(DATABASE)
    conn.row_factory = sqlite3.Row
    try:
        total = conn.execute(count_sql, args).fetchone()[0]
        cur = conn.execute(
            sql + f" ORDER BY received_at {direction}, id {direction} "
                  "LIMIT ? OFFSET ?",
            args + [int(limit), int(offset)])
        return cur.fetchall(), total
    finally:
        conn.close()


if __name__ == "__main__":
    create_database()
    print("Database tables created successfully.")

    rows = get_all_data()
    for row in rows:
        print(dict(row))
