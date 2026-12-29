"""current.py — conditioning, C5 invalid paths, local step, verification delta."""

import pytest

from smart_logic.current import (clear_pre_command, condition_current,
                                 command_verification_delta, freeze_pre_command,
                                 local_step)
from smart_logic.spec_config import SmartLogicConfig


def cfg():
    return SmartLogicConfig(decision_tick_s=5.0, u_acs_override_w=0.30)


def test_conditioning_median_and_ewma():
    from smart_logic.current import CurrentState
    st = CurrentState()
    c = cfg()
    now = 0.0
    for i, a in enumerate([0.20, 0.22, 0.24, 0.26, 0.28]):
        out = condition_current(st, a, True, now + i * 5, c)
    assert out["i_med"] == pytest.approx(0.24)
    # seeded EWMA: first sample seeds, then lambda recursion
    ewma = None
    for a in [0.20, 0.22, 0.24, 0.26, 0.28]:
        ewma = a if ewma is None else 0.3 * a + 0.7 * ewma
    assert out["i_ewma"] == pytest.approx(ewma)


def test_invalid_sample_never_enters_windows():
    from smart_logic.current import CurrentState
    st = CurrentState()
    c = cfg()
    condition_current(st, 0.2, True, 0.0, c)
    out = condition_current(st, None, False, 5.0, c)
    assert out["valid"] is False
    assert len(st.median_window) == 1               # window untouched
    out2 = condition_current(st, 0.3, True, 10.0, c)
    assert len(st.median_window) == 2               # valid flow resumes


def test_local_step_threshold_and_mask():
    c = cfg()
    assert local_step(0.40, 0.25, False, c) is True      # 0.15 > 0.12
    assert local_step(0.36, 0.25, False, c) is False     # 0.11 <= 0.12
    assert local_step(0.40, 0.25, True, c) is False      # commanded cycle masks
    assert local_step(None, 0.25, False, c) is False


def test_verification_delta_direction():
    from smart_logic.current import CurrentState
    st = CurrentState()
    c = cfg()
    for a in [0.2] * 5:
        condition_current(st, a, True, 0.0, c)
    freeze_pre_command(st)
    for a in [0.4] * 5:                             # +0.2 A step
        condition_current(st, a, True, 5.0, c)
    res = command_verification_delta(st, c)
    # the 5-sample median crosses fully: 0.4 - 0.2 = 0.2 (>= EWMA progress)
    assert res["delta_a"] == pytest.approx(0.2, abs=1e-6)
    assert res["verified"] is True
    clear_pre_command(st)
    assert command_verification_delta(st, c)["delta_a"] is None
