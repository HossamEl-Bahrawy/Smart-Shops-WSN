"""z1_channel.py — four guards, shadow states, hygiene rules (E15, D8).

E15: window W = last N_WIN valid i_med samples; jump test compares the
conditioning EWMA (i_ref) against Median_w; association with a local step
within T_assoc = 2 cycles.
"""

from smart_logic.spec_config import SmartLogicConfig
from smart_logic.z1_channel import (Z1State, z1_channel, z1_reset)


def cfg():
    return SmartLogicConfig(decision_tick_s=5.0, u_acs_override_w=0.30)


def test_window_not_ready_degraded():
    st = Z1State()
    c = cfg()
    out = z1_channel(st, 0.2, 0.2, True, False, 0.0, None, c)
    assert out["state"] == "Z_DEGRADED"
    assert out["decisional"] is False
    assert len(st.window) == 1


def test_quiet_branch_silent_then_jump_detected():
    st = Z1State()
    c = cfg()
    t = 0.0
    state = None
    for i in range(25):                              # quiet at 0.20 A
        out = z1_channel(st, 0.20, 0.20, True, False, t, None, c)
        t += 5.0
        state = out["state"]
    assert state == "Z_SILENT"
    assert out["scale"] >= 0.04                       # fixed belt active
    # out-of-band jump of the conditioning EWMA (no local step association)
    out = z1_channel(st, 0.20, 0.40, True, False, t, None, c)
    assert out["state"] == "Z_OUT_OF_BAND_JUMP"


def test_corroboration_with_recent_local_step():
    st = Z1State()
    c = cfg()
    t = 0.0
    for i in range(25):
        z1_channel(st, 0.20, 0.20, True, False, t, None, c)
        t += 5.0
    out = z1_channel(st, 0.20, 0.40, True, True, t, None, c)
    assert out["state"] == "Z_CORROBORATE"


def test_t_settle_hygiene_after_command():
    st = Z1State()
    c = cfg()
    t = 0.0
    for i in range(25):
        z1_channel(st, 0.20, 0.20, True, False, t, None, c)
        t += 5.0
    # command issued 2 s ago -> within T_settle: no window pollution
    out = z1_channel(st, 0.45, 0.45, True, False, t - 3.0, t, c)
    assert out["state"] == "Z_SILENT"
    assert len(st.window) == 25                       # unchanged


def test_gap_breaks_window():
    st = Z1State()
    c = cfg()
    t = 0.0
    for i in range(25):
        z1_channel(st, 0.20, 0.20, True, False, t, None, c)
        t += 5.0
    out = z1_channel(st, None, None, False, False, t, None, c)
    assert out["state"] == "Z_DEGRADED"
    assert len(st.window) == 0                        # hygiene: gap breaks window


def test_scale_over_cap_degrades():
    st = Z1State()
    c = cfg()
    t = 0.0
    # noisy branch: alternating values inflate MAD past the 0.06 cap
    vals = [0.10, 0.30] * 40
    out = None
    for i, v in enumerate(vals):
        out = z1_channel(st, v, v, True, False, t, None, c)
        t += 5.0
    assert out["state"] == "Z_DEGRADED"
    assert out["scale"] > 0.06


def test_reset_clears_everything():
    st = Z1State()
    c = cfg()
    t = 0.0
    for i in range(25):
        z1_channel(st, 0.2, 0.2, True, False, t, None, c)
        t += 5.0
    z1_reset(st)
    assert len(st.window) == 0
    out = z1_channel(st, 0.2, 0.2, True, False, t, None, c)
    assert out["state"] == "Z_DEGRADED"


def test_dissent_counts_toward_info():
    st = Z1State()
    c = cfg()
    t = 0.0
    for i in range(25):
        z1_channel(st, 0.20, 0.20, True, False, t, None, c)
        t += 5.0
    # local step fires but Z1 sees no jump: dissent accumulates
    states = []
    for i in range(4):
        out = z1_channel(st, 0.20, 0.20, True, True, t, None, c)
        t += 5.0
        states.append(out["state"])
    assert "Z_DISSENT" in states                      # after k_dissent = 3


def test_z1_never_decisional():
    st = Z1State()
    c = cfg()
    t = 0.0
    for i in range(30):
        out = z1_channel(st, 0.9, 0.9, True, True, t, None, c)
        t += 5.0
    assert out["decisional"] is False                 # shadow contract (D8)
