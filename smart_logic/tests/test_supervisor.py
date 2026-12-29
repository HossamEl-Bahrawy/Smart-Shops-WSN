"""supervisor.py — two-speed fan capability map, violations and dispatch."""

import pytest

from smart_logic.spec_config import SmartLogicConfig
from smart_logic import supervisor as sup


def cfg():
    return SmartLogicConfig(decision_tick_s=5.0, u_acs_override_w=0.30)


# ---------------------------------------------------------------------------
# Capability mapping (OFF=0, MEDIUM=1, HIGH=2)
# ---------------------------------------------------------------------------
def test_capability_map_two_fan_levels():
    assert sup.capability_map(0) == 0     # OFF
    assert sup.capability_map(1) == 1     # MEDIUM
    assert sup.capability_map(2) == 2     # HIGH


def test_capability_map_rejects_invalid_levels():
    for bad in (-1, 3, 4, "2", None, True, False, 1.0, 2.5, [1]):
        with pytest.raises(ValueError):
            sup.capability_map(bad)


def test_required_fan_level_policy():
    assert sup.required_fan_level(False, False, False) == 0
    assert sup.required_fan_level(False, False, True) == 1    # air -> MEDIUM
    assert sup.required_fan_level(False, True, False) == 1    # thermal -> MEDIUM
    assert sup.required_fan_level(True, False, False) == 2    # safety -> HIGH
    assert sup.required_fan_level(True, True, True) == 2
    assert sup.required_fan_level(True, True, False) == 2


def test_violations_vector():
    # (safety, air, thermal, occupancy, escalation, LED service)
    ctx = {"safety_heat": True, "air_floor": False, "thermal_demand": True,
           "activity": "ACTIVE"}
    assert sup.violations(0, 1, ctx)[0] == 2    # OFF is hard-gated
    assert sup.violations(1, 1, ctx)[0] == 1    # MEDIUM has one-step deficit
    assert sup.violations(2, 1, ctx)[0] == 0    # HIGH satisfies safety

    ctx2 = {"safety_heat": False, "air_floor": True, "thermal_demand": False,
            "activity": "IDLE"}
    v = sup.violations(0, 1, ctx2)
    assert v[0] == 0 and v[1] == 1 and v[2] == 0
    assert sup.violations(1, 1, ctx2)[1] == 0   # MEDIUM satisfies air

    ctx3 = {"safety_heat": False, "air_floor": False, "thermal_demand": False,
            "activity": "CLOSED"}
    assert sup.violations(0, 1, ctx3)[5] == 1
    assert sup.violations(0, 0, ctx3)[5] == 0

    ctx4 = {"safety_heat": False, "air_floor": False, "thermal_demand": True,
            "activity": "IDLE"}
    assert sup.violations(0, 1, ctx4)[2] == 1
    assert sup.violations(1, 1, ctx4)[2] == 0
    assert sup.violations(2, 1, ctx4)[2] == 0

    ctx5 = {"safety_heat": False, "air_floor": False, "thermal_demand": False,
            "activity": "IDLE", "occupancy_demand": 2}
    assert sup.violations(0, 1, ctx5)[3] == 2
    assert sup.violations(1, 1, ctx5)[3] == 1
    assert sup.violations(2, 1, ctx5)[3] == 0

    ctx6 = {"safety_heat": False, "air_floor": False, "thermal_demand": False,
            "activity": "IDLE", "occupancy_demand": None}
    assert all(sup.violations(f, 1, ctx6)[3] == 0 for f in sup.FAN_LEVELS)

    ctx7 = {"safety_heat": False, "air_floor": True, "thermal_demand": True,
            "activity": "IDLE", "occupancy_demand": 0,
            "required_level": 2, "escalation_applied": True}
    assert sup.violations(1, 1, ctx7)[4] == 1
    assert sup.violations(2, 1, ctx7)[4] == 0


def test_dispatch_prefers_off_when_no_demand():
    c = cfg()
    res = sup.dispatch({"shop_id": 2, "safety_heat": False, "air_floor": False,
                        "thermal_demand": False, "activity": "IDLE"},
                       c, (0, 1), lambda cand, mid: True)
    assert res["feasible"]
    assert res["best"]["mapped"] == (0, 1)
    assert res["best"]["expected_mid_w"] == pytest.approx(1.45)


def test_dispatch_forces_fan_on_under_safety():
    c = cfg()
    res = sup.dispatch({"shop_id": 2, "safety_heat": True, "air_floor": False,
                        "thermal_demand": True, "activity": "ACTIVE"},
                       c, (0, 1), lambda cand, mid: True)
    assert res["best"]["mapped"][0] == 2
    assert all(lvl[0] != 0 for lvl in _admissible_levels(_safety_ctx))


def _admissible_levels(ctx):
    return [(f, l) for f in sup.FAN_LEVELS for l in (0, 1)
            if sup.violations(f, l, ctx)[0] < sup.SAFETY_REQUIRED_LEVEL]


_safety_ctx = {"shop_id": 2, "safety_heat": True, "air_floor": False,
               "thermal_demand": True, "activity": "ACTIVE"}


def test_dispatch_thermal_requires_medium():
    c = cfg()
    res = sup.dispatch({"shop_id": 2, "safety_heat": False, "air_floor": False,
                        "thermal_demand": True, "activity": "IDLE"},
                       c, (0, 1), lambda cand, mid: True)
    assert res["feasible"]
    assert res["best"]["mapped"][0] == 1
    assert res["best"]["desired"] == (1, res["best"]["mapped"][1])


def test_dispatch_air_floor_requires_medium():
    c = cfg()
    res = sup.dispatch({"shop_id": 2, "safety_heat": False, "air_floor": True,
                        "thermal_demand": False, "activity": "IDLE"},
                       c, (0, 1), lambda cand, mid: True)
    assert res["feasible"]
    assert res["best"]["mapped"][0] == 1


def test_dispatch_no_demand_prefers_off_over_higher_levels():
    c = cfg()
    res = sup.dispatch({"shop_id": 2, "safety_heat": False, "air_floor": False,
                        "thermal_demand": False, "activity": "HIGH"},
                       c, (0, 1), lambda cand, mid: True)
    assert res["best"]["mapped"] == (0, 1)
    assert res["best"]["violations"] == (0, 0, 0, 0, 0, 0)


def test_dispatch_safety_degrades_to_medium_when_high_infeasible():
    c = cfg()
    res = sup.dispatch({"shop_id": 2, "safety_heat": True, "air_floor": False,
                        "thermal_demand": False, "activity": "ACTIVE"},
                       c, (0, 1), lambda cand, mid: cand[0] != 2)
    assert res["feasible"]
    assert res["best"]["mapped"][0] == 1


def test_dispatch_is_deterministic_for_equal_violation_states():
    c = cfg()
    ctx = {"shop_id": 2, "safety_heat": False, "air_floor": True,
           "thermal_demand": False, "activity": "IDLE"}
    r1 = sup.dispatch(ctx, c, (0, 1), lambda cand, mid: True)
    r2 = sup.dispatch(ctx, c, (0, 1), lambda cand, mid: True)
    assert r1 == r2
    assert r1["best"]["mapped"] == (1, 1)
    v_best = r1["best"]["violations"]
    equal_v = [s for s in _enumerate_feasible(ctx, c)
               if s["violations"] == v_best]
    assert min(equal_v, key=lambda s: s["expected_mid_w"])["mapped"] \
        == r1["best"]["mapped"]


def _enumerate_feasible(ctx, c):
    out = []
    for f, l in sup.enumerate_states():
        v = sup.violations(f, l, ctx)
        if v[0] >= sup.SAFETY_REQUIRED_LEVEL:
            continue
        p_lo, p_hi = c.envelope(ctx["shop_id"], f, l == 1)
        out.append({"mapped": (f, l), "violations": v,
                    "expected_mid_w": (p_lo + p_hi) / 2.0})
    return out


def test_dispatch_budget_check_receives_executable_level():
    c = cfg()
    seen = []
    sup.dispatch({"shop_id": 2, "safety_heat": False, "air_floor": True,
                  "thermal_demand": False, "activity": "IDLE"},
                 c, (0, 1), lambda cand, mid: seen.append(cand) or True)
    fans = {cand[0] for cand in seen}
    assert fans == {0, 1, 2}
    assert all(isinstance(f, int) and not isinstance(f, bool) for f in fans)


def test_dispatch_blocked_when_all_infeasible():
    c = cfg()
    res = sup.dispatch({"shop_id": 2, "safety_heat": False, "air_floor": False,
                        "thermal_demand": False, "activity": "IDLE"},
                       c, (0, 1), lambda cand, mid: False)
    assert not res["feasible"]
    assert res["blocked"] == "all_states_inadmissible_or_infeasible"
    assert res["shortfall"] is None
