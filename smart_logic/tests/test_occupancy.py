"""Current-customer occupancy: validation ladder, demand mapping and the
central demand-combination policy (2026-11-26 occupancy requirement §1/§4).

The fan consumes the validated CURRENT customer count — never the five-minute
entry rate — and a missing, invalid, inconsistent or reset-related reading is
never treated as zero customers (documented fallback: hold last validated
count for occ_hold_s, then contribute no demand).
"""

import pytest

from sm_helpers import base_payload

from smart_logic import ir_counter, supervisor as sup
from smart_logic.spec_config import SmartLogicConfig
from smart_logic.store import InMemoryStore
from smart_logic import SmartLogicEngine


def cfg():
    return SmartLogicConfig.usl_reference()


def occ_traffic(in_total, out_total, customers):
    """Run process_ir for two ticks (baseline + evidence) and return the
    final traffic features."""
    st = ir_counter.IRState()
    t1 = ir_counter.process_ir(st, 0, 0, customers, 0.0, cfg())
    t2 = ir_counter.process_ir(st, in_total, out_total, customers, 5.0, cfg())
    return t2


# ---------------------------------------------------------------------------
# Occupancy -> fan demand mapping (the required table)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("count,expected", [
    (0, 0), (1, 1), (2, 1), (3, 1), (4, 1), (6, 1), (7, 2), (10, 2),
    (30, 2),      # n_cap bound
])
def test_occupancy_fan_level_matrix(count, expected):
    assert sup.occupancy_fan_level(count) == expected


def test_occupancy_unavailable_is_not_zero():
    assert sup.occupancy_fan_level(None) is None   # never zero-converted


@pytest.mark.parametrize("bad", [-1, "5", True, 2.0])
def test_occupancy_count_validation_rejects_garbage(bad):
    with pytest.raises(ValueError):
        sup.occupancy_fan_level(bad)


# ---------------------------------------------------------------------------
# Validation ladder (ir_counter.process_occupancy)
# ---------------------------------------------------------------------------
def _validated(traffic, now=10.0, st=None):
    st = st or ir_counter.OccupancyState()
    return st, ir_counter.process_occupancy(st, traffic, now, cfg())


def test_validated_reported_count_accepted():
    st, out = _validated(occ_traffic(6, 2, 4))
    assert out["count"] == 4 and out["validity"] == "ok"
    assert out["source"] == "reported" and out["demand_ready"]


def test_derived_count_used_when_reported_missing():
    st = ir_counter.OccupancyState()
    c = cfg()
    st_ir = ir_counter.IRState()
    t1 = ir_counter.process_ir(st_ir, 0, 0, 0, 0.0, c)   # baseline, reported 0
    first = ir_counter.process_occupancy(st, t1, 0.0, c)
    assert first["count"] == 0 and first["source"] == "reported"  # anchor
    t2 = ir_counter.process_ir(st_ir, 5, 0, None, 5.0, c)  # derived 5
    out = ir_counter.process_occupancy(st, t2, 5.0, c)
    assert out["count"] == 5 and out["source"] == "derived"


def test_inconsistent_reading_holds_last_validated_count():
    st = ir_counter.OccupancyState()
    c = cfg()
    ok = occ_traffic(0, 0, 2)                    # reported 2 validated
    ir_counter.process_occupancy(st, ok, 0.0, c)
    bad = occ_traffic(20, 0, 2)                  # derived 20 vs reported 2
    out = ir_counter.process_occupancy(st, bad, 10.0, c)
    assert bad["consistency"] == "inconsistent"
    assert out["validity"] == "held" and out["count"] == 2
    assert out["hold_reason"] == "inconsistent"


def test_counter_reset_holds_and_never_zeroes():
    st = ir_counter.OccupancyState()
    c = cfg()
    # 8 customers validated from a consistent, at-rest counter snapshot
    # (counters 0/0 since observation, reported 8 = anchored derived 8; the
    # old zero-init bug masked the fact that (12,4) after a 0-baseline would
    # derive 16 and genuinely disagree with a reported 8)
    ok = occ_traffic(0, 0, 8)
    ir_counter.process_occupancy(st, ok, 0.0, c)
    # reboot: totals drop
    st_ir = ir_counter.IRState()
    ir_counter.process_ir(st_ir, 12, 4, 8, 0.0, c)
    reset = ir_counter.process_ir(st_ir, 1, 0, 8, 5.0, c)
    assert reset.get("reset_detected") is True
    out = ir_counter.process_occupancy(st, reset, 10.0, c)
    assert out["validity"] == "held" and out["count"] == 8
    assert out["hold_reason"] == "counter_reset"
    # the reset itself did NOT fabricate a near-zero customer count
    assert out["demand_ready"]


def test_invalid_ir_deltas_hold():
    st = ir_counter.OccupancyState()
    c = cfg()
    ir_counter.process_occupancy(st, occ_traffic(0, 0, 3), 0.0, c)
    st_ir = ir_counter.IRState()
    ir_counter.process_ir(st_ir, 0, 0, 3, 0.0, c)
    bad = ir_counter.process_ir(st_ir, 999_999, 0, 3, 5.0, c)   # absurd jump
    assert bad["invalid"] is True
    out = ir_counter.process_occupancy(st, bad, 10.0, c)
    assert out["validity"] == "held" and out["count"] == 3
    assert out["hold_reason"] == "invalid_deltas"


def test_legacy_payload_without_counters():
    st, out = _validated({"counters_present": False, "occupancy": 5,
                          "occupancy_derived": None, "consistency": "unknown",
                          "resets": 0})
    assert out["count"] == 5 and out["validity"] == "ok"   # parser-validated


def test_legacy_payload_missing_customers_holds_then_expires():
    st = ir_counter.OccupancyState()
    c = cfg()
    ir_counter.process_occupancy(st, occ_traffic(0, 0, 4), 0.0, c)
    legacy = {"counters_present": False, "occupancy": None,
              "occupancy_derived": None, "consistency": "unknown", "resets": 0}
    out = ir_counter.process_occupancy(st, legacy, 100.0, c)
    assert out["validity"] == "held" and out["count"] == 4
    assert out["hold_reason"] == "missing_counters"
    out = ir_counter.process_occupancy(st, legacy, 500.0, c)   # > occ_hold_s
    assert out["validity"] == "unavailable" and out["count"] is None
    assert out["demand_ready"] is False            # no demand, not zero


def test_hold_window_expires_to_unavailable():
    st, first = _validated(occ_traffic(0, 0, 6), now=0.0)
    assert first["validity"] == "ok"
    empty = {"counters_present": False, "occupancy": None,
             "occupancy_derived": None, "consistency": "unknown", "resets": 0}
    out = ir_counter.process_occupancy(st, empty, 301.0, cfg())
    assert out["validity"] == "unavailable" and out["count"] is None


def test_valid_zero_is_a_real_zero_not_unavailable():
    st, out = _validated(occ_traffic(0, 0, 0))
    assert out["count"] == 0 and out["validity"] == "ok"
    assert sup.occupancy_fan_level(out["count"]) == 0


# ---------------------------------------------------------------------------
# Central demand combination (supervisor.compute_required_level) — §4
# ---------------------------------------------------------------------------
def _req(safety=False, thermal=False, air=False, occ=None):
    # occ here is a raw customer COUNT in the tests; the policy consumes the
    # mapped DEMAND level (compute_required_level validates this explicitly)
    return sup.compute_required_level(safety, thermal, air,
                                      sup.occupancy_fan_level(occ))


@pytest.mark.parametrize("occ,expected", [
    (None, 0), (0, 0), (1, 1), (2, 1), (3, 1), (6, 1), (7, 2), (10, 2)])
def test_combination_occupancy_alone(occ, expected):
    level, status = _req(occ=occ)
    assert level == expected
    assert status["active_categories"] == (1 if occ else 0)
    assert status["escalation_step_applied"] is False
    assert status["base_required_level"] == level


def test_combination_examples_from_the_requirement():
    assert _req(occ=0)[0] == 0                 # 0 customers, normal env
    assert _req(occ=1)[0] == 1                 # 1 customer
    assert _req(occ=4)[0] == 1                 # 4 customers -> MEDIUM
    assert _req(occ=8)[0] == 2                 # 8 customers -> HIGH
    assert _req(thermal=True)[0] == 1          # thermal alone -> MEDIUM
    assert _req(air=True)[0] == 1              # air event alone -> MEDIUM
    assert _req(thermal=True, air=True)[0] == 2    # combined demand -> HIGH
    assert _req(occ=2, thermal=True)[0] == 2   # occupancy + thermal -> HIGH
    assert _req(safety=True, occ=8, thermal=True, air=True)[0] == 2


def test_combination_escalation_step_once_and_capped():
    level, status = _req(occ=1, air=True)      # MEDIUM + MEDIUM -> HIGH
    assert level == 2 and status["escalation_step_applied"]
    level, status = _req(occ=7, thermal=True)  # HIGH already; no extra step
    assert level == 2 and status["escalation_step_applied"] is False
    level, status = _req(occ=3, thermal=True, air=True)
    assert level == 2                          # never beyond HIGH


def test_combination_safety_forces_high_in_every_combination():
    for occ in (None, 0, 1, 3, 7):
        for thermal in (False, True):
            for air in (False, True):
                level, status = _req(safety=True, thermal=thermal,
                                     air=air, occ=occ)
                assert level == 2, (occ, thermal, air)
                assert status["required_fan_level"] == 2


def test_combination_no_double_counting_rate_and_count():
    """Valid zero occupancy + thermal: the entry rate is a separate indicator
    and must not appear as a second occupancy demand category."""
    level, status = _req(thermal=True, occ=0)
    assert level == 1                          # no escalation from a zero count
    assert status["active_categories"] == 1


def test_combination_unavailable_occupancy_contributes_nothing():
    level, status = _req(thermal=True, occ=None)
    assert level == 1
    assert status["occupancy_demand"] is None
    assert status["active_categories"] == 1
    level, status = _req(occ=None)
    assert level == 0                          # no demand evidence at all
    assert status["occupancy_demand"] is None


# ---------------------------------------------------------------------------
# Dispatch honours the occupancy demand (unit level)
# ---------------------------------------------------------------------------
def test_dispatch_occupancy_alone_selects_matching_level():
    for count, expected in ((1, 1), (2, 1), (3, 1), (6, 1), (7, 2), (10, 2)):
        demand = sup.occupancy_fan_level(count)
        c = cfg()
        res = sup.dispatch({"shop_id": 2, "safety_heat": False,
                            "air_floor": False, "thermal_demand": False,
                            "activity": "IDLE", "occupancy_demand": demand,
                            "required_level": sup.required_fan_level(
                                False, False, False, demand)},
                           c, (0, 1), lambda cand, mid: True)
        assert res["best"]["mapped"][0] == expected, count


def test_dispatch_occupancy_plus_thermal_is_high():
    c = cfg()
    res = sup.dispatch({"shop_id": 2, "safety_heat": False, "air_floor": False,
                        "thermal_demand": True, "activity": "IDLE",
                        "occupancy_demand": 1, "required_level": 2,
                        "escalation_applied": True},
                       c, (0, 1), lambda cand, mid: True)
    assert res["best"]["mapped"][0] == 2


def test_dispatch_thermal_plus_air_is_high_via_escalation():
    c = cfg()
    res = sup.dispatch({"shop_id": 2, "safety_heat": False, "air_floor": True,
                        "thermal_demand": True, "activity": "IDLE",
                        "occupancy_demand": 0, "required_level": 2,
                        "escalation_applied": True},
                       c, (0, 1), lambda cand, mid: True)
    assert res["best"]["mapped"][0] == 2       # escalation enforced, not optional


# ---------------------------------------------------------------------------
# 2026-11-26 regression: derived-occupancy anchoring at nonzero startup
# (process_ir used to leave occupancy_derived unanchored on the first counter
# baseline and blind-zero it on the next packet, fabricating a derived 0 that
# poisoned the consistency cross-check and eventually zeroed/unavailabled a
# valid occupancy).
# ---------------------------------------------------------------------------
def _ir(cfg_):
    return ir_counter.IRState(), cfg_


def test_regression_a_nonzero_startup_baseline():
    """Initial packet 100 in / 92 out / customers=8, next packet same counters
    with customers=None: derived occupancy must be 8, not 0, and the reported
    cross-check must stay consistent while the report persists."""
    c = cfg()
    st, occ = _ir(c)[0], ir_counter.OccupancyState()
    t1 = ir_counter.process_ir(st, 100, 92, 8, 0.0, c)      # initial packet
    o1 = ir_counter.process_occupancy(occ, t1, 0.0, c)
    assert o1["count"] == 8 and o1["validity"] == "ok"
    t2 = ir_counter.process_ir(st, 100, 92, None, 5.0, c)   # same counters
    assert t2["occupancy_derived"] == 8                     # anchored, NOT 0
    o2 = ir_counter.process_occupancy(occ, t2, 5.0, c)
    assert o2["count"] == 8 and o2["source"] == "derived"
    assert o2["demand_ready"]
    # with the report persisting, the cross-check must agree (was INCONSISTENT)
    st2, occ2 = ir_counter.IRState(), ir_counter.OccupancyState()
    ir_counter.process_ir(st2, 100, 92, 8, 0.0, c)
    t = ir_counter.process_ir(st2, 100, 92, 8, 5.0, c)
    assert t["consistency"] == "consistent"
    o = ir_counter.process_occupancy(occ2, t, 5.0, c)
    assert o["validity"] == "ok" and o["count"] == 8


def test_regression_b_occupancy_changes_after_startup():
    """8 at startup, then 101 in / 92 out with customers=None: derived 9."""
    c = cfg()
    st, occ = ir_counter.IRState(), ir_counter.OccupancyState()
    t0 = ir_counter.process_ir(st, 100, 92, 8, 0.0, c)
    ir_counter.process_occupancy(occ, t0, 0.0, c)           # anchor (engine runs
    t = ir_counter.process_ir(st, 101, 92, None, 5.0, c)    # the validator every tick)
    assert t["occupancy_derived"] == 9
    assert t["entries"] == 1 and t["exits"] == 0            # no double counting
    o = ir_counter.process_occupancy(occ, t, 5.0, c)
    assert o["count"] == 9 and o["source"] == "derived"


def test_regression_c_invalid_customer_reading_keeps_demand():
    """Last valid occupancy 8, customers becomes invalid while the cumulative
    counters stay unchanged: the occupancy demand remains based on 8."""
    c = cfg()
    st, occ = ir_counter.IRState(), ir_counter.OccupancyState()
    t1 = ir_counter.process_ir(st, 100, 92, 8, 0.0, c)
    ir_counter.process_occupancy(occ, t1, 0.0, c)
    t2 = ir_counter.process_ir(st, 100, 92, None, 5.0, c)   # customers invalid
    o = ir_counter.process_occupancy(occ, t2, 5.0, c)
    assert o["count"] == 8 and o["validity"] == "ok"
    assert sup.occupancy_fan_level(o["count"]) == 2         # HIGH demand from 8


def test_regression_d_hold_expiry_never_fabricates_zero():
    """Without any reported or trustworthy derived evidence the last valid
    count is preserved for occ_hold_s, then the occupancy is UNAVAILABLE —
    never zero. A cold start without any anchor is unavailable immediately."""
    c = cfg()
    occ = ir_counter.OccupancyState()
    cold = {"counters_present": True, "occupancy": None,
            "occupancy_derived": None, "consistency": "unknown", "resets": 0}
    o = ir_counter.process_occupancy(occ, cold, 0.0, c)
    assert o["validity"] == "unavailable" and o["count"] is None
    assert sup.occupancy_fan_level(o["count"]) is None      # no demand, not 0
    # validated 8, then evidence disappears: hold 8 for occ_hold_s, then expire
    st = ir_counter.IRState()
    ir_counter.process_occupancy(occ, ir_counter.process_ir(
        st, 100, 92, 8, 0.0, c), 0.0, c)
    gone = {"counters_present": False, "occupancy": None,
            "occupancy_derived": None, "consistency": "unknown", "resets": 0}
    held = ir_counter.process_occupancy(occ, gone, 100.0, c)
    assert held["validity"] == "held" and held["count"] == 8
    expired = ir_counter.process_occupancy(occ, gone, 400.0, c)
    assert expired["validity"] == "unavailable"
    assert expired["count"] is None and expired["demand_ready"] is False


def test_regression_e_counter_reset_preserves_and_recovers():
    """Through a counter-reset window the previously validated occupancy is
    preserved; the new epoch neither produces an incorrect count nor a
    permanently inconsistent cross-check once reporting resumes."""
    c = cfg()
    st, occ = ir_counter.IRState(), ir_counter.OccupancyState()
    t1 = ir_counter.process_ir(st, 100, 92, 8, 0.0, c)      # 8 validated
    ir_counter.process_occupancy(occ, t1, 0.0, c)
    reset = ir_counter.process_ir(st, 3, 1, 8, 5.0, c)      # totals drop
    assert reset.get("reset_detected") is True
    assert reset["occupancy_derived"] is None               # epoch invalidated
    held = ir_counter.process_occupancy(occ, reset, 10.0, c)
    assert held["validity"] == "held" and held["count"] == 8
    assert held["hold_reason"] == "counter_reset"
    # new epoch, customers still missing: hold continues, nothing fabricated
    t2 = ir_counter.process_ir(st, 4, 1, None, 10.0, c)
    o2 = ir_counter.process_occupancy(occ, t2, 10.0, c)
    assert o2["count"] == 8                                 # preserved, not 0
    # reporting resumes: re-anchored, consistent, no permanent inconsistency
    t3 = ir_counter.process_ir(st, 6, 2, 9, 15.0, c)
    o3 = ir_counter.process_occupancy(occ, t3, 15.0, c)
    assert o3["count"] == 9 and o3["validity"] == "ok"
    assert t3["consistency"] == "consistent"
    t4 = ir_counter.process_ir(st, 7, 2, None, 20.0, c)     # +1 entry, no report
    o4 = ir_counter.process_occupancy(occ, t4, 20.0, c)
    assert o4["count"] == 10 and o4["source"] == "derived"  # tracks correctly
