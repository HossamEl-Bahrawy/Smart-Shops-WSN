"""ir_counter.py — cumulative counters, rates, resets, legacy degradation,
activity classification (E10d; §6.3)."""

from smart_logic.ir_counter import (IRState, classify_activity, process_ir)
from smart_logic.spec_config import SmartLogicConfig


def cfg(dt=5.0):
    return SmartLogicConfig(decision_tick_s=dt, u_acs_override_w=0.30,
                            schedule_open_hour=0, schedule_close_hour=24)


def test_entries_exits_and_rate():
    st = IRState()
    c = cfg()
    t = 0.0
    out = process_ir(st, 0, 0, 0, t, c); t += 5
    out = process_ir(st, 3, 1, 2, t, c); t += 5     # +3 in, -1 out
    assert out["entries"] == 3 and out["exits"] == 1
    assert out["occupancy"] == 2
    assert out["occupancy_derived"] == 2
    assert out["rate_5min"] == 3.0                  # 3 entries / 5-min window (per minute)
    # age the ring: entries leave the 5-min window
    t += 301
    out = process_ir(st, 3, 1, 2, t, c)
    assert out["rate_5min"] == 0.0


def test_counter_reset_produces_no_burst():
    st = IRState()
    c = cfg()
    t = 0.0
    process_ir(st, 10, 5, 5, t, c); t += 5
    out = process_ir(st, 0, 0, 0, t, c)             # reboot -> counters zeroed
    assert out["resets"] == 1
    assert out["entries"] == 0 and out["exits"] == 0
    assert out["activity"] == "UNCERTAIN"
    # next delta counts from the new baseline only
    t += 5
    out = process_ir(st, 2, 0, 2, t, c)
    assert out["entries"] == 2 and out["exits"] == 0


def test_legacy_payload_limited_not_zero():
    st = IRState()
    out = process_ir(st, None, None, 4, 0.0, cfg())
    assert out["activity"] == "LIMITED"
    assert out["counters_present"] is False
    assert out["occupancy"] == 4                    # reported occupancy kept as context


def test_counter_decrease_is_reset_not_negative_events():
    st = IRState()
    c = cfg()
    t = 0.0
    process_ir(st, 5, 2, 3, t, c); t += 5
    out = process_ir(st, 4, 1, 3, t, c)             # decrease -> epoch change
    assert out["resets"] == 1
    assert out["entries"] == 0 and out["exits"] == 0   # never negative events
    assert out["activity"] == "UNCERTAIN"


def test_absurd_jump_is_invalid():
    st = IRState()
    c = cfg()
    t = 0.0
    process_ir(st, 5, 2, 3, t, c); t += 5
    out = process_ir(st, 5 + 20_000, 2, 3, t, c)
    assert out["invalid"] and out["activity"] == "UNCERTAIN"


def test_activity_classes():
    c = cfg()
    hi = {"activity": "OK", "rate_5min": 10.0, "consistency": "consistent"}
    assert classify_activity(hi, 0.0, c) == "HIGH"
    mid = dict(hi, rate_5min=4.0)
    assert classify_activity(mid, 0.0, c) == "ACTIVE"
    low = dict(hi, rate_5min=0.5)
    assert classify_activity(low, 0.0, c) == "IDLE"
    unc = dict(hi, activity="UNCERTAIN")
    assert classify_activity(unc, 0.0, c) == "UNCERTAIN"
    lim = dict(hi, activity="LIMITED")
    assert classify_activity(lim, 0.0, c) == "LIMITED"


def test_schedule_closed():
    c = SmartLogicConfig(decision_tick_s=5.0, u_acs_override_w=0.30,
                         schedule_open_hour=9, schedule_close_hour=18)
    feat = {"activity": "OK", "rate_5min": 10.0, "consistency": "consistent"}
    # 12:00 UTC -> open
    import calendar, datetime as dtm
    noon = calendar.timegm(dtm.datetime(2026, 10, 21, 12, 0, 0).timetuple())
    night = calendar.timegm(dtm.datetime(2026, 10, 21, 22, 0, 0).timetuple())
    assert classify_activity(feat, noon, c) == "HIGH"
    assert classify_activity(feat, night, c) == "CLOSED"


def test_intensity_ema():
    st = IRState()
    c = cfg()
    t = 0.0
    process_ir(st, 0, 0, 0, t, c); t += 5
    out = process_ir(st, 4, 0, 4, t, c); t += 5     # rate 4/min
    assert out["intensity"] == pytest.approx(0.3 * 4.0)
    out = process_ir(st, 4, 0, 4, t, c)
    assert out["intensity"] == pytest.approx(0.3 * 4.0 + 0.7 * 0.3 * 4.0)


import pytest   # noqa: E402
