"""§6.4 timing: 5 s / 10 s / 20 s telemetry-decision configurations as distinct
variables; n=ceil(T/dt) conversions; detection latency scales with cadence."""

import pytest

from sm_helpers import base_payload

from smart_logic import SmartLogicEngine
from smart_logic.spec_config import SmartLogicConfig
from smart_logic.store import InMemoryStore


def engine_at(dt):
    cfg = SmartLogicConfig.usl_reference()
    cfg.decision_tick_s = dt
    cfg.recompute_derived()
    return SmartLogicEngine(cfg=cfg, store=InMemoryStore())


def test_three_cadences_derive_distinct_persistence():
    seen = {}
    for dt in (5.0, 10.0, 20.0):
        eng = engine_at(dt)
        d = eng.cfg.derived
        seen[dt] = (d["n_env"], d["n_sust"], d["mask_ticks"], d["dwell_ticks"])
    assert seen[5.0] == (3, 6, 3, 12)
    assert seen[10.0] == (2, 3, 2, 6)
    assert seen[20.0] == (1, 2, 1, 3)
    assert len(set(seen.values())) == 3          # distinct configurations


def test_detection_latency_scales_with_cadence():
    """Same +1.0 W uncommanded load: the detector needs the same number of
    *valid samples* (exceed at t=5, alarm at t=7 per Table 9-2) at any cadence;
    the wall-clock latency therefore scales with the reporting cadence. These
    are derived software consequences — never an 'optimal interval' claim."""
    wall = {}
    for dt in (5.0, 10.0, 20.0):
        eng = engine_at(dt)
        t = 0.0
        alarm_at = None
        for i in range(40):
            rec = eng.process_reading(base_payload(
                shop_id=2, seq=i + 1,
                current_a=0.28 if i < 2 else 0.49), now=t)
            t += dt
            if alarm_at is None and rec["ewma"]["alarm"]:
                alarm_at = t - dt          # time of the alarming sample
        wall[dt] = alarm_at
    # 2 quiet samples then the load: alarm on the 9th packet (index 8)
    for dt in (5.0, 10.0, 20.0):
        assert wall[dt] == pytest.approx(8 * dt), (dt, wall[dt])
    assert wall[5.0] < wall[10.0] < wall[20.0]
    # the records must never claim 5 s freshness under a 20 s cadence
    eng20 = engine_at(20.0)
    assert eng20.cfg.derived["fresh_gap_s"] == 60.0


def test_unsynced_timestamp_zero_accepted():
    """timestamp=0 is the documented 'clock not yet synchronized' convention."""
    eng = engine_at(5.0)
    p = base_payload(shop_id=2, ts=0, current_a=0.28)
    rec = eng.process_reading(p, now=1000.0)
    assert not rec.get("rejected")


def test_stale_gap_triggers_offline_handling():
    eng = engine_at(5.0)
    eng.process_reading(base_payload(shop_id=2, seq=1, current_a=0.28),
                        now=0.0)
    # 100 s silence > fresh_gap (15 s): next reading starts a cold recovery
    rec = eng.process_reading(base_payload(shop_id=2, seq=2, current_a=0.28),
                              now=100.0)
    assert any("offline_gap_recovered" in t for t in rec["trace"])
