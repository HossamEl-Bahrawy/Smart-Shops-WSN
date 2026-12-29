"""store.py — per-shop engine state, restart-safe (USL Listing P10; MASTER §7.8).

SQLite-backed additive table `smart_logic_state`. Restore validates the stored
snapshot; missing/corrupt/incompatible state -> declared re-initialisation
(cold-start conservatism, never a refit). Idempotency across process restarts
relies on durable storage, not in-memory sets.
"""

from __future__ import annotations

import json
import sqlite3
import time


class InMemoryStore:
    """Test/standalone store (no persistence)."""

    def __init__(self):
        self._data: dict = {}

    def load_state(self, shop_id: int):
        return self._data.get(shop_id)

    def save_state(self, shop_id: int, snapshot: dict):
        self._data[shop_id] = snapshot

    def close(self):
        pass


class SQLiteStore:
    """Durable store sharing the backend database file (additive table)."""

    def __init__(self, db_path: str):
        self.db_path = db_path
        self._ensure_table()

    def _conn(self):
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    def _ensure_table(self):
        with self._conn() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS smart_logic_state (
                    shop_id INTEGER PRIMARY KEY CHECK (shop_id IN (1, 2, 3)),
                    state_json TEXT NOT NULL,
                    algorithm_version TEXT NOT NULL,
                    updated_at INTEGER NOT NULL
                )
            """)

    def load_state(self, shop_id: int):
        with self._conn() as conn:
            row = conn.execute(
                "SELECT state_json, algorithm_version FROM smart_logic_state "
                "WHERE shop_id = ?", (shop_id,)).fetchone()
        if row is None:
            return None
        try:
            raw = json.loads(row["state_json"])
        except (json.JSONDecodeError, TypeError, ValueError):
            return None                              # corrupt -> safe reinit
        return self._validate(raw, row["algorithm_version"])

    def save_state(self, shop_id: int, snapshot: dict):
        payload = json.dumps(snapshot, separators=(",", ":"), default=str)
        with self._conn() as conn:
            conn.execute("""
                INSERT INTO smart_logic_state (shop_id, state_json,
                                               algorithm_version, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(shop_id) DO UPDATE SET
                    state_json = excluded.state_json,
                    algorithm_version = excluded.algorithm_version,
                    updated_at = excluded.updated_at
            """, (shop_id, payload, snapshot.get("algorithm_version", "unknown"),
                  int(time.time())))

    # ------------------------------------------------------------------
    @staticmethod
    def _validate(snapshot: dict, version: str):
        """Validate stored state before restoration; corrupt/incompatible ->
        None (caller re-initialises with declared initialisations)."""
        try:
            if not isinstance(snapshot, dict):
                return None
            if version != "smart_logic-1.0.0":
                return None                      # incompatible: safe reinit
            state = snapshot.get("state")
            if not isinstance(state, dict):
                return None
            # structural spot checks (deep validation is per-module on load)
            for key in ("env", "current", "detectors", "supervisor", "health"):
                if key not in state:
                    return None
            float(state.get("budget", {}).get("e_used_wh", 0.0))
            return snapshot
        except (TypeError, ValueError, KeyError, AttributeError):
            return None

    def close(self):
        pass


def state_to_snapshot(shop_id: int, st: dict) -> dict:
    """Serialise a shop's engine state dict (module dataclasses -> plain dicts)."""
    def conv(obj):
        if hasattr(obj, "__dict__"):
            return {k: conv(v) for k, v in obj.__dict__.items()}
        if isinstance(obj, dict):
            return {k: conv(v) for k, v in obj.items()}
        if isinstance(obj, (list, tuple)):
            return [conv(v) for v in obj]
        if isinstance(obj, (int, float, str, bool)) or obj is None:
            return obj
        return str(obj)
    return {"shop_id": shop_id, "algorithm_version": "smart_logic-1.0.0",
            "saved_at": time.time(), "state": conv(st)}
