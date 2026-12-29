"""detectors.py — E6–E11: EWMA chart latency reproduction (Table 9-2), masking,
hysteresis recovery, step detectors."""

from smart_logic.detectors import (DetectorState, finite_limit, start_mask,
                                   tick_mask, update_chart, masked,
                                   update_sustained_excess)


def test_zero_initialisation_and_cold_start_limits(ref_cfg):
    st = DetectorState()
    out = update_chart(st, 0.0, 0.65, ref_cfg)
    assert st.z == 0.0
    t1_limit = finite_limit(1, 0.65, ref_cfg)
    assert out["limit"] == pytest.approx(t1_limit)
    # E7 formula: sigma_z(t) GROWS with t toward the steady state (L*sigma ->
    # U_tot). NOTE: USL prose says limits are 'widest at t=1' but its own E7
    # formula and Table 9-2 arithmetic give the opposite (narrow -> wide).
    # The normative math (E7 + Table 9-2) is implemented; the prose
    # inconsistency is recorded in reports/smart_logic_core_validation.md.
    assert t1_limit < 0.65
    steady = finite_limit(10_000, 0.65, ref_cfg)
    assert steady == pytest.approx(0.65)


import pytest   # noqa: E402  (module-level import; placed after helpers)


def test_table_9_2_latency_nodes_1_2(ref_cfg):
    """S5 latency: persistent +1.0 W uncommanded load, U_tot=0.65.
    z first exceeds at t=5 (z=0.672>0.614); WARN at t=7 (~35 s at dt=5)."""
    st = DetectorState()
    first_exceed = None
    alarm_at = None
    for t in range(1, 30):
        out = update_chart(st, 1.0, 0.65, ref_cfg)
        if first_exceed is None and abs(st.z) > out["limit"]:
            first_exceed = t
        if alarm_at is None and st.alarm:
            alarm_at = t
    assert first_exceed == 5
    assert alarm_at == 7
    assert abs(st.z - (1.0 * (1 - 0.8 ** 29))) < 1e-9   # 29 updates in loop


def test_table_9_2_latency_node_3(ref_cfg):
    st = DetectorState()
    first_exceed = None
    alarm_at = None
    for t in range(1, 30):
        out = update_chart(st, 1.0, 0.80, ref_cfg)
        if first_exceed is None and abs(st.z) > out["limit"]:
            first_exceed = t
        if alarm_at is None and st.alarm:
            alarm_at = t
    assert first_exceed == 7
    assert alarm_at == 9


def test_alarm_free_honest_error(ref_cfg):
    """E8: envelope-edge residual (≤ U_est) never alarms."""
    st = DetectorState()
    for _ in range(200):
        update_chart(st, 0.35, 0.65, ref_cfg)     # standing residual = U_est
    assert not st.alarm


def test_hysteresis_clear(ref_cfg):
    st = DetectorState()
    for _ in range(10):
        update_chart(st, 1.0, 0.65, ref_cfg)
    assert st.alarm
    cleared_event = None
    for _ in range(10):
        out = update_chart(st, 0.0, 0.65, ref_cfg)
        if out.get("event") == "CLEARED":
            cleared_event = True
    assert cleared_event and not st.alarm


def test_mask_freeze_not_reseed(ref_cfg):
    st = DetectorState()
    for _ in range(5):
        update_chart(st, 0.0, 0.65, ref_cfg)
    z_before = st.z
    start_mask(st, ref_cfg)
    assert masked(st)
    # during mask the engine holds the chart; state unchanged
    assert st.z == z_before
    for _ in range(ref_cfg.derived["mask_ticks"]):
        tick_mask(st)
    assert not masked(st)     # exactly T_mask ticks at this cadence


def test_expectation_step_threshold(ref_cfg):
    st = DetectorState()
    out = update_chart(st, 1.95, 0.65, ref_cfg)    # exactly 3*U_tot
    assert not out["step_exp"]                     # closed bound: > strictly
    out = update_chart(st, 1.96, 0.65, ref_cfg)
    assert out["step_exp"]


def test_invalid_residual_holds_state(ref_cfg):
    st = DetectorState()
    for _ in range(5):
        update_chart(st, 0.2, 0.65, ref_cfg)
    z_before = st.z
    out = update_chart(st, None, 0.65, ref_cfg)
    assert out["held"] and st.z == z_before        # Table 10-5: hold, pause counting
