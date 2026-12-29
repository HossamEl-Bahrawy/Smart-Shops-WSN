"""Regression tests ported from Archive A (tests/test_api.py, the 2 tests that
cover risks the baseline 54-test suite does not).

What these pin down
-------------------
Archive A contained the only tested fix for the ONE defect with hard evidence
against the protected 2026-10-10 baseline: the sequence-rollover uniqueness
gap (UNIQUE (shop_id, sequence_number) permanently rejects readings after the
firmware uint16 sequence wraps 65535 -> 1, ~7.6 days of continuous 10 s
telemetry). The merged database.py rebuilds legacy databases to
UNIQUE (shop_id, sequence_number, timestamp) with a data-preserving migration.

1. test_additive_migration_preserves_preexisting_table - a pre-existing legacy
   schema (Hossam-era readings table + an unrelated sensor_data table) must
   survive the startup migration untouched: same row ids, same data, control
   tables created additively, new unique key present.
2. test_sequence_rollover_can_reuse_a_sequence_with_a_new_timestamp - the
   exact 65535 -> 1 regression: a sequence number that already exists from a
   prior cycle is accepted again when the packet timestamp differs.

Isolation strategy (belt and suspenders)
----------------------------------------
A legacy-schema database is seeded in a private temp directory BEFORE the app
is imported, WSN_DATABASE_PATH points at it, and database.DATABASE /
app.DATABASE are re-pointed explicitly (so this holds regardless of pytest
collection order). No test here ever touches a real wsn.db.
"""

import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

_TEST_DIR = tempfile.TemporaryDirectory(prefix="wsn-merge-regressions-")
_TEST_DB = Path(_TEST_DIR.name) / "regression_wsn.db"

# Seed a legacy database BEFORE importing the app: startup migration must not
# drop the pre-existing table or its rows. Schema mirrors Hossam's original
# (UNIQUE (shop_id, sequence_number), which the migration must replace).
from contextlib import closing
with closing(sqlite3.connect(_TEST_DB)) as _conn, _conn:
    _conn.execute(
        "CREATE TABLE sensor_data (id INTEGER PRIMARY KEY, marker TEXT NOT NULL)"
    )
    _conn.execute("INSERT INTO sensor_data(id, marker) VALUES (1, 'preserve-me')")
    _conn.execute("""CREATE TABLE readings (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        shop_id INTEGER NOT NULL CHECK (shop_id IN (1, 2, 3)),
        sequence_number INTEGER NOT NULL, timestamp INTEGER NOT NULL,
        customers INTEGER NOT NULL, current_a REAL, power_w REAL,
        temperature_c REAL, humidity_pct REAL, mq135_raw_adc INTEGER,
        fan_level INTEGER, received_at INTEGER NOT NULL,
        UNIQUE (shop_id, sequence_number))""")
    _conn.execute("""INSERT INTO readings
        (id, shop_id, sequence_number, timestamp, customers, current_a, power_w,
         temperature_c, humidity_pct, mq135_raw_adc, fan_level, received_at)
        VALUES (99, 1, 9, 100, 0, 0.5, 6.0, NULL, NULL, 1800, NULL, 101)""")

os.environ["WSN_DATABASE_PATH"] = str(_TEST_DB)

import database as _database  # noqa: E402  (env var set above)

_database.DATABASE = str(_TEST_DB)

import app as _app  # noqa: E402

_app.DATABASE = str(_TEST_DB)
# Startup migration runs here if app was already imported elsewhere; if this
# module is the first importer, app.py's own import-time create_database()
# already migrated the seeded legacy copy and this call is a no-op.
_database.create_database()

from app import app  # noqa: E402

BASE_EPOCH = 1762836420  # contract §4 example timestamp (deterministic)


class ArchiveARegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        app.config.update(TESTING=True)

    def setUp(self):
        # Order-independence fix (2026-10-22): other test modules legitimately
        # re-point database.DATABASE in their fixtures; this module relies on
        # its module-level re-point surviving, which only held when it ran in
        # isolation. Re-point explicitly per test (same pattern as conftest).
        import database as _db_mod
        _db_mod.DATABASE = str(_TEST_DB)
        _app_mod = sys.modules["app"]
        _app_mod.DATABASE = str(_TEST_DB)
        self.client = app.test_client()
        # Isolate each test while preserving the seeded legacy row (seq 9).
        with sqlite3.connect(_TEST_DB) as conn:
            for table in ("control_results", "control_commands", "node_status"):
                conn.execute(f"DELETE FROM {table}")
            conn.execute("DELETE FROM readings WHERE sequence_number != 9")
            conn.execute(
                "UPDATE shop_fan_state SET last_confirmed_fan_level=NULL, "
                "last_confirmed_at=NULL, last_requested_fan_level=NULL, "
                "last_requested_at=NULL, last_command_id=NULL"
            )

    def test_additive_migration_preserves_preexisting_table(self):
        conn = sqlite3.connect(_TEST_DB)
        conn.row_factory = sqlite3.Row
        try:
            marker = conn.execute(
                "SELECT marker FROM sensor_data WHERE id=1"
            ).fetchone()
            old_reading = conn.execute(
                "SELECT id, timestamp FROM readings WHERE sequence_number=9"
            ).fetchone()
            indexes = conn.execute("PRAGMA index_list(readings)").fetchall()
            unique_columns = []
            for index in indexes:
                if index["unique"]:
                    name = index["name"]
                    cols = [
                        row["name"]
                        for row in conn.execute(
                            f'PRAGMA index_info("{name}")'
                        ).fetchall()
                    ]
                    unique_columns.append(cols)
            tables = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
        finally:
            conn.close()
        self.assertEqual(marker["marker"], "preserve-me")
        self.assertEqual(tuple(old_reading), (99, 100))
        self.assertIn(["shop_id", "sequence_number", "timestamp"], unique_columns)
        self.assertTrue(
            {"readings", "node_status", "control_commands",
             "control_results", "shop_fan_state"}.issubset(tables)
        )

    def test_sequence_rollover_can_reuse_a_sequence_with_a_new_timestamp(self):
        # This is the specific 65535 -> 1 regression: sequence 9 already
        # exists from a prior cycle (seeded above at timestamp 100), but the
        # new synchronized timestamp distinguishes it.
        payload = {
            "shop_id": 1,
            "sequence_number": 9,
            "timestamp": 101,
            "customers": 3,
            "current_a": 1.234,
            "power_w": 14.808,
            "temperature_c": 24.6,
            "humidity_pct": 51.2,
            "mq135_raw_adc": 1823,
            "fan_level": None,
        }
        response = self.client.post("/api/readings", json=payload)
        self.assertEqual(response.status_code, 201, response.get_data(as_text=True))
        conn = sqlite3.connect(_TEST_DB)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "SELECT timestamp FROM readings WHERE shop_id=1 AND sequence_number=9 "
                "ORDER BY timestamp"
            ).fetchall()
        finally:
            conn.close()
        self.assertEqual([row["timestamp"] for row in rows], [100, 101])


if __name__ == "__main__":
    unittest.main(verbosity=2)
