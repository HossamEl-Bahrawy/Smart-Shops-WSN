"""dht11.py — E10b: causal EMA, deviation persistence, stale rule, comfort band
hysteresis, cross-sensor conflict."""

from smart_logic.dht11 import EnvState, cross_sensor_conflict, process_env


def test_ema_alpha_matches_formula(ref_cfg):
    st = EnvState()
    out = process_env(st, 24.0, 45.0, 0.0, ref_cfg)
    alpha = 5.0 / (9.0 + 5.0)
    # declared initialisation: first sample seeds the EMA (t_hat = 24.0)
    assert st.t_hat == 24.0
    out2 = process_env(st, 26.0, 45.0, 5.0, ref_cfg)
    assert abs(st.t_hat - (24.0 + alpha * (26.0 - 24.0))) < 1e-9
    assert not out["stale"]


def test_stale_rule_zero_range_5min(ref_cfg):
    st = EnvState()
    t = 0.0
    flagged_at = None
    for i in range(80):                       # 80 * 5 s = 400 s > stale window
        out = process_env(st, 30.8, 91.0, t, ref_cfg)
        t += 5.0
        if out["stale"] and flagged_at is None:
            flagged_at = i + 1
    assert flagged_at is not None
    # window is 60 ticks at dt=5 (300 s) -> flag no earlier than tick 60
    assert flagged_at >= 60
    # a varying stream clears it
    for i in range(5):
        out = process_env(st, 30.8 + 0.5 * (i % 2), 91.0, t, ref_cfg)
        t += 5.0
    assert not out["stale"]


def test_deviation_persistence_n_env(ref_cfg):
    st = EnvState()
    t = 0.0
    dev_ticks = 0
    for i in range(4):                        # T = 28.2 > T_hi + 1.0 = 27.0
        out = process_env(st, 28.2, 45.0, t, ref_cfg)
        t += 5.0
        if out["dev_active"]:
            dev_ticks += 1
    assert dev_ticks >= 1                     # flagged within n_env ticks


def test_band_escalation_and_hysteresis(ref_cfg):
    st = EnvState()
    t = 0.0
    escalated = False
    # push T above T_on = 28 for n_env ticks
    for i in range(6):
        out = process_env(st, 28.5, 45.0, t, ref_cfg)
        t += 5.0
        if out["escalated"]:
            escalated = True
    assert escalated and st.band == "escalated"
    # drop between T_off (26) and T_on (28): hysteresis holds escalated
    for i in range(6):
        out = process_env(st, 27.0, 45.0, t, ref_cfg)
        t += 5.0
    assert st.band == "escalated"             # 27.0 > T_off -> stays
    # drop to/below T_off for n_env -> clears
    for i in range(6):
        out = process_env(st, 25.5, 45.0, t, ref_cfg)
        t += 5.0
    assert st.band == "in"


def test_safety_band(ref_cfg):
    st = EnvState()
    t = 0.0
    for i in range(6):
        out = process_env(st, 33.5, 45.0, t, ref_cfg)
        t += 5.0
    assert st.band == "safety" and out["safety"]


def test_rh_support_rule(ref_cfg):
    st = EnvState()
    t = 0.0
    for i in range(130):                      # > 10 min at dt=5
        out = process_env(st, 24.0, 85.0, t, ref_cfg)
        t += 5.0
    assert out["rh_support_active"]


def test_invalid_sample_holds_state(ref_cfg):
    st = EnvState()
    process_env(st, 24.0, 45.0, 0.0, ref_cfg)
    out = process_env(st, None, None, 5.0, ref_cfg)
    assert out["held"] and st.t_hat is not None


def test_cross_sensor_conflict(ref_cfg):
    res = cross_sensor_conflict({1: 24.0, 2: 24.5, 3: 30.8}, ref_cfg)
    assert res["conflict"] and res["offenders"] == [3]
    assert res["unified_t"] == 24.5
    res2 = cross_sensor_conflict({1: 24.0, 2: 24.5}, ref_cfg)
    assert not res2["conflict"]
