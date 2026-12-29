"""mq135.py — E10c: executed v2 contract (baselines, floored z, persistence
events, recovery, validity machine). Shop-1 scoping is engine-level."""

import pytest

from smart_logic.mq135 import MQ135State, process_mq135
from smart_logic.spec_config import SmartLogicConfig


def fast_cfg(dt=5.0):
    """Deterministic test config: burn-in off, short statistical warmup.
    Baseline/scale windows keep the CONTRACT values (12 min / 60 min / 6 h)
    because the short:event (6:1) and scale:event (30:1) ratios are part of
    the executed semantics — shrinking them changes the behaviour under test.
    """
    return SmartLogicConfig(
        decision_tick_s=dt, mq_burn_in_h=0.0, mq_warmup_s=60.0,
        mq_short_win_s=720.0, mq_scale_win_s=3600.0, mq_long_win_s=21600.0,
        u_acs_override_w=0.30,
    )


def feed(st, cfg, values, t0=0.0):
    outs = []
    for i, v in enumerate(values):
        outs.append(process_mq135(st, v, t0 + i * cfg.decision_tick_s, cfg))
    return outs


def test_burn_in_blocks_features_by_default():
    cfg = SmartLogicConfig(decision_tick_s=5.0)     # default 24 h burn-in
    st = MQ135State()
    out = feed(st, cfg, [150] * 10)[-1]
    assert out["validity"] == "burn_in"
    assert out["event_active"] is False


def test_baseline_and_floored_z():
    cfg = fast_cfg()
    st = MQ135State()
    outs = feed(st, cfg, [150] * 40)                # 200 s quiet stream
    last = outs[-1]
    assert last["validity"] in ("ok", "warmup")
    assert last["b_short"] == 150
    assert last["z"] is not None and abs(last["z"]) < 4


def test_validity_becomes_ok_after_warmup_and_window():
    cfg = fast_cfg()
    st = MQ135State()
    outs = feed(st, cfg, [150] * 160)               # 800 s > short window 720 s
    assert outs[-1]["validity"] == "ok"


def test_single_spike_is_not_an_event():
    """z-maxima are severity diagnostics only — persistence is the decision."""
    cfg = fast_cfg()
    st = MQ135State()
    vals = [150] * 40 + [200] + [150] * 10
    outs = feed(st, cfg, vals)
    assert not any(o["event_active"] for o in outs)


def test_persistence_event_fires_and_recovers():
    cfg = fast_cfg()
    st = MQ135State()
    # quiet stream (zero jitter -> scale floor 1 count) long enough for the
    # 12-min short window to fill (validity ok)
    feed(st, cfg, [150] * 160)
    outs = feed(st, cfg, [156] * 40, t0=160 * cfg.decision_tick_s)
    fired = [o for o in outs if o["event_active"]]
    assert fired, "sustained +6-count step must raise a persistence event"
    assert fired[0]["direction"] == "up"
    assert fired[0]["peak_z"] >= 4.0
    # recovery: return to baseline; the event closes once the short median
    # re-centres and the 5-min rolling median of |z| < 1
    outs2 = feed(st, cfg, [150] * 120, t0=200 * cfg.decision_tick_s)
    assert st.events_closed >= 1
    assert st.event_active is False
    assert outs2[-1]["z"] is not None and abs(outs2[-1]["z"]) < 1


def test_downward_event_direction():
    cfg = fast_cfg()
    st = MQ135State()
    feed(st, cfg, [150] * 160)
    outs = feed(st, cfg, [140] * 40, t0=160 * cfg.decision_tick_s)
    fired = [o for o in outs if o["event_active"]]
    assert fired and fired[0]["direction"] == "down"


def test_untrusted_gap():
    cfg = fast_cfg()
    st = MQ135State()
    feed(st, cfg, [150] * 160)
    # communication gap: no samples for > 3*DT -> untrusted, no MQ evidence
    outs = feed(st, cfg, [None] * 5, t0=160 * cfg.decision_tick_s)
    assert outs[-1]["validity"] == "untrusted_gap"
    assert outs[-1]["event_active"] is False        # no MQ evidence from gaps


def test_warmup_blocks_events():
    cfg = SmartLogicConfig(decision_tick_s=5.0, mq_burn_in_h=0.0,
                           mq_warmup_s=3600.0,
                           mq_short_win_s=720.0, mq_scale_win_s=3600.0,
                           mq_long_win_s=21600.0, u_acs_override_w=0.30)
    st = MQ135State()
    feed(st, cfg, [150] * 160)
    outs = feed(st, cfg, [156] * 40, t0=160 * cfg.decision_tick_s)
    assert all(o["validity"] == "warmup" for o in outs)
    assert not any(o["event_active"] for o in outs)
