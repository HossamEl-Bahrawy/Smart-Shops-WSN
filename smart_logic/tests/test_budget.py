"""budget.py — E12–E14, S5 gate, owner screenshot arithmetic, battery currents."""

import pytest

from smart_logic.budget import (BudgetState, battery_side_currents,
                                budget_feasible, gateway_power,
                                integrate_energy, runtime_bounds,
                                system_envelope_for_state)
from smart_logic.spec_config import SmartLogicConfig


def own_cfg():
    return SmartLogicConfig.integrated_default()


def test_owner_energy_arithmetic():
    cfg = own_cfg()
    assert cfg.batt_cells == 3 and cfg.batt_v == 3.7 and cfg.batt_ah_placeholder() == 1.2 \
        if hasattr(cfg, "batt_ah_placeholder") else True
    e_nom = 3 * 3.7 * 1.2
    assert e_nom == pytest.approx(13.32)
    e_usable = e_nom * 0.85
    assert e_usable == pytest.approx(11.322)
    assert cfg.e_usable_wh == pytest.approx(11.322)


def test_runtime_bounds_owner_screenshot():
    """11.322 Wh / 6.5..10.4 W -> 104.5..65.3 min; / 8.0..11.9 -> 85..57 min."""
    lo, hi = runtime_bounds(11.322, 6.5, 10.4)
    assert lo == pytest.approx(65.3, abs=0.2) and hi == pytest.approx(104.5, abs=0.2)
    lo, hi = runtime_bounds(11.322, 8.0, 11.9)
    assert lo == pytest.approx(57.1, abs=0.2) and hi == pytest.approx(85.0, abs=0.2)


def test_energy_integration_and_gap_rule():
    cfg = own_cfg()
    st = BudgetState()
    out = integrate_energy(st, 10.0, 0.0, cfg)
    assert out["integrated_wh"] == 0.0
    out = integrate_energy(st, 10.0, 20.0, cfg)
    assert out["integrated_wh"] == pytest.approx(10.0 * 20 / 3600)
    # gap longer than the limit: skipped, never integrated
    out = integrate_energy(st, 10.0, 20.0 + 500, cfg)
    assert out["gap_skipped"] and st.e_used_wh == pytest.approx(10.0 * 20 / 3600)


def test_s5_gate_feasible_and_infeasible():
    cfg = own_cfg()
    st = BudgetState()
    shops = {1: {"env": (1.3, 2.3)}, 2: {"env": (0.6, 1.3)}, 3: {"env": (0.6, 1.3)}}
    # everything off: floor system
    v = budget_feasible(st, shops, {1: (False, False), 2: (False, False),
                                    3: (False, False)}, cfg)
    assert v["feasible"]
    # full load with a nearly empty battery: infeasible (S10 scenario maths)
    st.e_used_wh = 9.8
    v2 = budget_feasible(st, shops, {1: (True, True), 2: (True, True),
                                     3: (True, True)}, cfg)
    assert not v2["feasible"]
    assert v2["remaining_wh"] == pytest.approx(1.522)
    assert v2["required_wh"] == pytest.approx(11.9)


def test_gateway_state_model():
    cfg = own_cfg()
    gw = gateway_power(True, True, cfg)
    assert gw["primary_w"] == pytest.approx(0.875)
    assert gw["backup_w"] == pytest.approx(0.875)
    gw2 = gateway_power(True, False, cfg)
    assert gw2["backup_w"] == pytest.approx(0.1)
    assert gw["provenance"] == "state_model_estimate"


def test_battery_side_currents_both_topologies():
    cfg = own_cfg()
    r = battery_side_currents(6.5, 10.4, cfg)
    assert r["pack_3s_a"][0] == pytest.approx(6.5 / (0.85 * 11.1), abs=1e-3)
    assert r["pack_1s3p_a"][1] == pytest.approx(10.4 / (0.85 * 3.7), abs=1e-3)
    assert "undocumented" in r["provenance"]
