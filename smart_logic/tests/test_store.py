"""store.py — persistence, restart recovery (P10), corrupt-state handling."""

import pytest

from smart_logic import SmartLogicEngine
from smart_logic.spec_config import SmartLogicConfig
from smart_logic.store import InMemoryStore, SQLiteStore
from sm_helpers import base_payload


def own_cfg():
    return SmartLogicConfig.integrated_default()


def test_inmemory_roundtrip():
    s = InMemoryStore()
    s.save_state(2, {"algorithm_version": "smart_logic-1.0.0", "state": {}})
    assert s.load_state(2) is not None


def test_sqlite_store_roundtrip_and_validation(tmp_path):
    store = SQLiteStore(str(tmp_path / "t.db"))
    snap = {"shop_id": 2, "algorithm_version": "smart_logic-1.0.0",
            "state": {"env": {}, "current": {}, "detectors": {},
                      "supervisor": {}, "health": {},
                      "budget": {"e_used_wh": 1.5}}}
    store.save_state(2, snap)
    loaded = store.load_state(2)
    assert loaded["state"]["budget"]["e_used_wh"] == 1.5
    # incompatible version -> validated to None -> safe reinit path
    store.save_state(3, {"algorithm_version": "0.0.1", "state": {}})
    assert store.load_state(3) is None
    # corrupt JSON -> handled by load? (raw dict path) simulate via direct sql
    import sqlite3
    with sqlite3.connect(store.db_path) as conn:
        conn.execute("UPDATE smart_logic_state SET state_json='{bad json' "
                     "WHERE shop_id=2")
    assert store.load_state(2) is None
    store.close()


def test_engine_restart_rederives_declared_inits(tmp_path):
    """P10: after restart EWMA z/t reset, Z1 window cleared, envelope correct
    from first tick via restored commanded state."""
    cfg = own_cfg()
    db = str(tmp_path / "wsn.db")
    store = SQLiteStore(db)
    eng = SmartLogicEngine(cfg=cfg, store=store)
    p = base_payload(shop_id=2, seq=1, current_a=0.28)
    p["people_in_total"], p["people_out_total"] = 4, 1
    eng.process_reading(p, now=1000.0)
    snap_before = eng.state_snapshot(2)
    assert snap_before["commanded_fan"] is not None
    store.close()

    store2 = SQLiteStore(db)
    eng2 = SmartLogicEngine(cfg=cfg, store=store2)
    snap_after = eng2.state_snapshot(2)
    assert snap_after["ewma_t"] == 0            # declared EWMA cold start
    assert snap_after["ewma_z"] == 0.0
    # envelope correct from first post-restart tick (command log persisted)
    rec = eng2.process_reading(base_payload(shop_id=2, seq=2,
                                            current_a=0.28), now=1020.0)
    assert rec["expected_power_w"]["interval"][0] > 1.0   # priced by commanded fan


def test_engine_accepts_corrupt_state(tmp_path):
    cfg = own_cfg()
    db = str(tmp_path / "wsn.db")
    store = SQLiteStore(db)
    store.save_state(2, {"algorithm_version": "smart_logic-1.0.0",
                         "state": "garbage"})
    eng = SmartLogicEngine(cfg=cfg, store=store)     # must not raise
    rec = eng.process_reading(base_payload(shop_id=2, current_a=0.28),
                              now=1000.0)
    assert rec["consistency"] in ("consistent", "inconsistent")
