"""Owner screenshot energy estimates — full arithmetic validation (§6.2.2)."""

import pytest

from smart_logic.spec_config import SmartLogicConfig


def test_load_totals_no_led():
    nodes = [(1.6, 2.3), (1.6, 2.3), (2.3, 3.3)]
    gws = [(0.5, 1.25), (0.5, 1.25)]
    lo = sum(a for a, _ in nodes) + sum(a for a, _ in gws)
    hi = sum(b for _, b in nodes) + sum(b for _, b in gws)
    assert lo == pytest.approx(6.5) and hi == pytest.approx(10.4)


def test_load_totals_with_three_leds():
    nodes = [(2.1, 2.8), (2.1, 2.8), (2.8, 3.8)]
    gws = [(0.5, 1.25), (0.5, 1.25)]
    lo = sum(a for a, _ in nodes) + sum(a for a, _ in gws)
    hi = sum(b for _, b in nodes) + sum(b for _, b in gws)
    assert lo == pytest.approx(8.0) and hi == pytest.approx(11.9)


def test_bus_current_arithmetic():
    assert 6.5 / 5.0 == pytest.approx(1.30) and 10.4 / 5.0 == pytest.approx(2.08)
    assert 8.0 / 5.0 == pytest.approx(1.60) and 11.9 / 5.0 == pytest.approx(2.38)


def test_battery_energy_and_runtime_bounds():
    e_nom = 3 * 3.7 * 1.2
    e_usable = e_nom * 0.85
    assert e_nom == pytest.approx(13.32) and e_usable == pytest.approx(11.322)
    t_min = lambda p: e_usable / p * 60
    assert t_min(10.4) == pytest.approx(65.3, abs=0.2)   # no-LED worst
    assert t_min(6.5) == pytest.approx(104.5, abs=0.2)   # no-LED best
    assert t_min(11.9) == pytest.approx(57.1, abs=0.2)   # LED worst
    assert t_min(8.0) == pytest.approx(85.0, abs=0.2)    # LED best


def test_usl_decomposition_consistency():
    """PDF §3.4: node totals minus 1.0 W fan -> fixed electronics bands."""
    cfg = SmartLogicConfig.usl_reference()
    # nodes 1-2: 1.6-1.0 .. 2.3-1.0
    assert cfg.b_std == (0.6, 1.3)
    # MQ node: 2.3-1.0 .. 3.3-1.0
    assert cfg.b_mq == (1.3, 2.3)
    # re-add fans, LEDs, gateways -> system envelope
    sys_lo = (cfg.b_std[0] + 1.0) * 2 + (cfg.b_mq[0] + 1.0) \
        + 2 * cfg.p_gateway_active[0] + 0.0
    sys_hi = (cfg.b_std[1] + 1.0) * 2 + (cfg.b_mq[1] + 1.0) \
        + 2 * cfg.p_gateway_active[1] + 0.0
    assert sys_lo == pytest.approx(6.5) and sys_hi == pytest.approx(10.4)


def test_labels_are_estimated_not_measured():
    from smart_logic.budget import BudgetState, budget_feasible
    cfg = SmartLogicConfig.integrated_default()
    v = budget_feasible(BudgetState(), {1: {"env": (1.3, 2.3)},
                                        2: {"env": (0.6, 1.3)},
                                        3: {"env": (0.6, 1.3)}},
                        {1: (False, False)}, cfg)
    assert v["provenance"] == "theoretical_estimated_unverified"
    assert v["battery_model"] == "assumed_full_pack"
