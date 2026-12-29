"""power.py — E1–E5: envelope, measured power, residuals, consistency gate."""

import pytest

from smart_logic.power import (interval_gate, measured_power, residual,
                               scpe_envelope, sustained_excess_active)
from smart_logic.spec_config import SmartLogicConfig


def test_measured_power_fixed_bus(own_cfg):
    assert measured_power(0.4, own_cfg.v_bus_v) == pytest.approx(2.0)
    assert measured_power(None, own_cfg.v_bus_v) is None      # never zero-substituted


def test_residual_none_when_invalid():
    env = scpe_envelope(2, False, False, SmartLogicConfig.usl_reference())
    assert residual(None, env) is None
    assert residual(0.95, env) == pytest.approx(0.0)


def test_interval_gate_closed_bounds(ref_cfg):
    env = scpe_envelope(2, False, False, ref_cfg)      # [0.6,1.3], U_ACS 0.30
    # inside envelope -> consistent
    assert interval_gate(0.95, env, ref_cfg) == "consistent"
    # the upper admission bound is the fixed point of
    #   p = p_hi + u_acs + 0.05*p  ->  p* = (p_hi+u_acs)/0.95
    p_star = (env.p_hi + env.u_acs) / (1 - ref_cfg.v_voltage_fraction)
    assert interval_gate(p_star - 1e-12, env, ref_cfg) == "consistent"  # closed
    assert interval_gate(p_star + 0.001, env, ref_cfg) == "inconsistent"
    # below lower edge beyond margin -> inconsistent
    assert interval_gate(0.0, env, ref_cfg) == "inconsistent"
    # invalid current -> inconclusive (never a verdict)
    assert interval_gate(None, env, ref_cfg) == "inconclusive"


def test_identity_e_plus_utot_equals_phi_plus_uacs(ref_cfg):
    """D3 identity: E + U_tot = P_hi + U_ACS (midpoint-centred EWMA limit)."""
    for fan in (False, True):
        env = scpe_envelope(2, fan, False, ref_cfg)
        assert env.mid + env.u_tot == pytest.approx(env.p_hi + env.u_acs)


def test_sustained_excess_counter(ref_cfg):
    env = scpe_envelope(2, False, False, ref_cfg)      # p_hi = 1.3
    over = env.p_hi + env.u_acs + 0.01                 # just above P_hi + U_ACS
    n = 0
    for _ in range(6):
        n = sustained_excess_active(over, env, 6, n)
    assert n == 6
    n = sustained_excess_active(1.0, env, 6, n)        # back inside -> reset
    assert n == 0
    assert sustained_excess_active(None, env, 6, 3) == 0
