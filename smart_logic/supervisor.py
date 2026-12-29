"""supervisor.py — L4 supervisory FSM, gates S1–S5, lexicographic dispatch and
the verified command cycle (USL §8.9, Tables 10-6/10-7, Listing P9, E16–E17).

States: NORMAL / VENTILATING / ENERGY_SAVE / DEGRADED / ALARM_LATCH.
Desired ≠ feasible ≠ commanded ≠ confirmed; a recommendation is not a command;
a queued command is not a dispatched command; radio ack is not proof of
physical operation (MASTER §6.5).

Fan capability: the Node firmware is command-only and executes THREE PWM
fan levels (ControlContract.h / FanController.h: 0 = OFF, 1 = MEDIUM ~66 %,
2 = HIGH 100 % duty). The capability map is the identity on 0..2.

Decision-selection policy (E16 dispatch):
  1. Enumerate every desired state (fan 0..2 x led 0/1).
  2. Hard gate: during safety heat, fan level 0 (no ventilation) is
     inadmissible — unchanged from the relay profile.
  3. Rank remaining states lexicographically by
        (violations, expected_mid_w, prefer_previous) with
     violations = (v_safety, v_air, v_thermal, v_occ_vent, v_escalation,
                   v_led):
       v_safety     — graded deficit vs SAFETY_REQUIRED_LEVEL (2): HIGH fully
                      satisfies a safety-heat condition; MEDIUM is the only
                      admissible graceful-degradation level under S5;
       v_air        — the MQ-135 air floor requires at least MEDIUM (1);
       v_thermal    — a sustained thermal escalation requires at least MEDIUM (1);
       v_occ_vent   — graded deficit vs the CURRENT-CUSTOMER occupancy demand
                      (0 customers -> no fan demand, 1-6 -> MEDIUM, 7+ -> HIGH);
                      the five-minute ENTRY RATE is NOT an
                      occupancy demand (it stays an activity/LED indicator);
       v_escalation — 1 while the multi-category escalation step is unmet:
                      when two or more independent demand categories
                      (occupancy, thermal, air) are active simultaneously the
                      required level is one step above their maximum, capped
                      at 2 (safety heat always forces 2 on its own);
       v_led        — lights-on service whenever open / lights-off when closed.
  4. Expected power is duty-scaled per level, so among equally
     violation-free states the CHEAPEST sufficient level wins: no demand
     -> OFF; any single ventilation demand -> MEDIUM; multiple active demand
     categories or safety heat -> HIGH. No level is forced
     without a demand that justifies it, and no fixed level is hardcoded
     into the outcome.
  5. Equal cost on all three keys cannot occur between distinct levels
     (duty-scaled power differs); as a final deterministic fallback `min`
     keeps enumeration order (lowest fan level, lowest led).

The REQUIRED level itself is computed centrally by required_fan_level() /
compute_required_level() from the four independent demand categories; the
dispatch consumes it (ctx["required_level"]) and reports a shortfall whenever
the required level cannot be selected.
"""

from __future__ import annotations

from dataclasses import dataclass, field

NORMAL = "NORMAL"
VENTILATING = "VENTILATING"
ENERGY_SAVE = "ENERGY_SAVE"
DEGRADED = "DEGRADED"
ALARM_LATCH = "ALARM_LATCH"

# Executable fan scale (Node firmware contract; identical meaning everywhere).
FAN_LEVELS = (0, 1, 2)

# Demand -> minimum required executable level (documented selection policy).
SAFETY_REQUIRED_LEVEL = 2    # safety heat demands maximum ventilation
THERMAL_REQUIRED_LEVEL = 1   # sustained thermal escalation demands MEDIUM
AIR_REQUIRED_LEVEL = 1       # MQ-135 air-quality floor demands at least MEDIUM


@dataclass
class SupervisorState:
    fsm: str = NORMAL
    pre_alarm_fsm: str = NORMAL
    commanded_fan: int | None = None       # last commanded/confirmed target (0..2)
    commanded_led: int = 1
    last_change_tick: int | None = None    # dwell anchor (T_dwell between changes)
    tick: int = 0
    manual_override_until: float | None = None
    manual_override_started_at: float | None = None
    verification: dict = field(default_factory=dict)   # command-cycle tracking
    retries_used: int = 0
    last_decision_key: str = ""            # duplicate-command suppression
    alarm_ack_required: bool = False


# ---------------------------------------------------------------------------
# Capability map (E17, PWM profile — identity on the executable scale)
# ---------------------------------------------------------------------------
def capability_map(f_des: int) -> int:
    """Desired fan level -> executable PWM level.

    The Node executes levels 0..2 directly (SET_FAN_LEVEL + LEDC PWM), so the
    map is the identity. Anything that is not an int in 0..2 — negative
    values, values > 2, numeric strings, None, floats, or booleans (True /
    False are ints in Python but are NOT fan levels) — raises ValueError.
    Invalid input is never silently converted to OFF or MEDIUM.
    """
    if isinstance(f_des, bool) or not isinstance(f_des, int) \
            or f_des not in FAN_LEVELS:
        raise ValueError(
            f"fan_level must be an int in 0..2 (0=OFF, 1=MEDIUM, 2=HIGH), got {f_des!r}")
    return f_des


# ---------------------------------------------------------------------------
# Demand -> required level (central selection policy, 2026-11-26 occupancy)
# ---------------------------------------------------------------------------
# Current-customer occupancy -> fan demand (independent of the entry rate).
# Validated count -> executable level; None (unavailable) contributes nothing.
OCCUPANCY_DEMAND_BANDS = ((0, 0), (1, 1), (7, 2))


def occupancy_fan_level(count) -> int | None:
    """Current customer count -> occupancy fan demand on the 0..2 scale.

    0 -> OFF (0), 1-6 -> MEDIUM (1), 7+ -> HIGH (2).
    None (no validated occupancy) returns None — an unavailable count is
    never treated as zero customers (documented fallback: held last validated
    count, else no occupancy contribution)."""
    if count is None:
        return None
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        raise ValueError(f"occupancy count must be a non-negative int, got {count!r}")
    for band_min, level in reversed(OCCUPANCY_DEMAND_BANDS):
        if count >= band_min:
            return level
    return 0


def compute_required_level(safety_heat: bool, thermal_demand: bool,
                           air_floor: bool, occupancy_demand) -> tuple:
    """Central demand combination -> (required_level, demand_status).

    Independent demand categories:
      * occupancy  — 0..2 from the current-customer mapping (None = no
                     validated occupancy: contributes nothing, never zero);
      * thermal    — minimum MEDIUM (1) while sustained escalation is active;
      * air        — minimum MEDIUM (1) while a valid MQ-135 event is active.
    The initial required level is the maximum active demand. When two or more
    independent categories are active simultaneously, ONE additional
    escalation step is applied, capped at HIGH (2). Safety heat always forces
    HIGH (2) regardless of every other input. The entry rate is never counted
    as a second occupancy demand.

    demand_status carries the per-category breakdown for the decision record.
    """
    if occupancy_demand is not None:
        if isinstance(occupancy_demand, bool) \
                or not isinstance(occupancy_demand, int) \
                or occupancy_demand not in FAN_LEVELS:
            raise ValueError(
                "occupancy_demand must be a fan DEMAND LEVEL int 0..2 (from "
                f"occupancy_fan_level) or None, got {occupancy_demand!r} — "
                "pass the mapped level, never the raw customer count")
    occ = occupancy_demand if occupancy_demand is not None else None
    occ_eff = occ if occ is not None else 0
    thermal = THERMAL_REQUIRED_LEVEL if thermal_demand else 0
    air = AIR_REQUIRED_LEVEL if air_floor else 0
    base = max(occ_eff, thermal, air)
    n_active = sum(1 for d in (occ_eff, thermal, air) if d > 0)
    level = base
    escalated = False
    if n_active >= 2:
        level = min(SAFETY_REQUIRED_LEVEL, base + 1)
        escalated = level != base
    if safety_heat:
        level = SAFETY_REQUIRED_LEVEL
    status = {
        "occupancy_demand": occ,
        "thermal_demand_level": thermal,
        "air_demand_level": air,
        "base_required_level": base,
        "active_categories": n_active,
        "escalation_step_applied": escalated,
        "required_fan_level": level,
    }
    return level, status


def required_fan_level(safety_heat: bool, thermal_demand: bool,
                       air_floor: bool, occupancy_demand=None) -> int:
    """Demand-derived required level (central policy; see
    compute_required_level). occupancy_demand: 0..2 int or None."""
    return compute_required_level(safety_heat, thermal_demand, air_floor,
                                  occupancy_demand)[0]


def enumerate_states():
    """All desired (fan_level, led) combinations — <= 6 per shop, <= 48 system."""
    return [(f, l) for f in FAN_LEVELS for l in (0, 1)]


# ---------------------------------------------------------------------------
# Violation vector (E16): (safety, air_floor, thermal, occupancy_vent,
# escalation_step, led_service)
# ---------------------------------------------------------------------------
def violations(f_exec: int, led: int, ctx: dict) -> tuple:
    """Ranked violation vector over the three-level scale.

    v_safety: graded deficit SAFETY_REQUIRED_LEVEL - f_exec while safety heat
              is active (0 at HIGH; == SAFETY_REQUIRED_LEVEL only at level 0,
              which the dispatcher treats as the hard inadmissibility gate —
              the relay profile's "no ventilation during safety heat" rule is
              preserved unchanged).
    v_air:    1 while an MQ-135 air event is active and f_exec < MEDIUM.
    v_thermal: 1 while thermal demand is escalated and f_exec < MEDIUM.
    v_occ_vent: graded deficit vs the current-customer occupancy demand
              (ctx["occupancy_demand"] 0..2); 0 when occupancy is unavailable
              (None) or already satisfied.
    v_escalation: 1 while the multi-category escalation step is unmet
              (ctx["escalation_applied"] and f_exec < ctx["required_level"]).
    v_led:    unchanged occupancy service rule (led-driven, entry-rate based
              activity — never an occupancy fan demand).
    """
    v_safety = 0
    if ctx.get("safety_heat"):
        v_safety = SAFETY_REQUIRED_LEVEL - f_exec   # 2 at OFF = hard gate
    v_air = 0
    if ctx.get("air_floor") and f_exec < AIR_REQUIRED_LEVEL:
        v_air = 1                          # service floor (ranks, not hard)
    v_thermal = 0
    if ctx.get("thermal_demand") and f_exec < THERMAL_REQUIRED_LEVEL:
        v_thermal = 1
    v_occ_vent = 0
    occ_demand = ctx.get("occupancy_demand")
    if occ_demand is not None and occ_demand > 0 and f_exec < occ_demand:
        v_occ_vent = occ_demand - f_exec   # graded under-ventilation
    v_escalation = 0
    if ctx.get("escalation_applied") and f_exec < (ctx.get("required_level")
                                                   or 0):
        v_escalation = 1
    v_led = 0
    if led == 0 and ctx.get("activity") in ("IDLE", "ACTIVE", "HIGH",
                                            "UNCERTAIN", "LIMITED"):
        v_led = 1                          # lights-on service whenever open
    if led == 1 and ctx.get("activity") == "CLOSED":
        v_led = 1                          # lights-off posture when closed
    return (v_safety, v_air, v_thermal, v_occ_vent, v_escalation, v_led)


# ---------------------------------------------------------------------------
# Dispatch (E16)
# ---------------------------------------------------------------------------
def dispatch(ctx: dict, cfg, prev_state: tuple, budget_check) -> dict:
    """Exact enumeration; lexicographic key (violations, expected power,
    prefer-previous). Returns feasible/blocked structure (no side effects).

    `expected_mid_w` uses the duty-scaled per-level fan power, so fan levels
    1/2 are no longer exact cost ties (the old relay-profile tie that always
    resolved to the first state, i.e. MEDIUM).

    Shortfall reporting: when the demand-derived REQUIRED level is higher than
    the level the Supervisor could actually select, the result carries a
    `shortfall` section {type, required_fan_level, executable_fan_level,
    reason, gate, detail}. `reason` is `energy_budget` (gate S5) whenever the
    required level is admissible but was dropped by the budget gate — S5
    feasibility is monotonic in level (higher level -> higher P_hi_sys -> more
    energy required), and the required level always has the best violation
    vector among levels >= required, so an unselected required level can only
    have been budget-rejected. A BLOCKED result reports the same shortfall
    with `executable_fan_level: None`. The required level is taken from
    ctx["required_level"] (computed centrally by the engine); when absent it
    is derived from the ctx flags without occupancy (unit-test fallback)."""
    if ctx.get("required_level") is not None:
        req = int(ctx["required_level"])
    else:
        req = required_fan_level(bool(ctx.get("safety_heat")),
                                 bool(ctx.get("thermal_demand")),
                                 bool(ctx.get("air_floor")))
    feasible = []
    for f_des, led in enumerate_states():
        f_exec = capability_map(f_des)
        vvec = violations(f_exec, led, ctx)
        if vvec[0] >= SAFETY_REQUIRED_LEVEL:
            continue                        # hard gate: no ventilation during
                                            # safety heat (f_exec == 0) —
                                            # inadmissible, unchanged rule
        p_lo, p_hi = cfg.envelope(ctx["shop_id"], f_exec, led == 1)
        expected_mid = (p_lo + p_hi) / 2.0
        if not budget_check((f_exec, led == 1), expected_mid):
            continue                        # S5 infeasible for this state
        feasible.append({
            "desired": (f_des, led), "mapped": (f_exec, led),
            "violations": vvec, "expected_mid_w": expected_mid,
            "pref_prev": 0 if (f_exec, led) == prev_state else 1,
        })
    if not feasible:
        shortfall = None
        if req > 0:
            shortfall = {
                "type": "ventilation",
                "required_fan_level": req,
                "executable_fan_level": None,
                "reason": "energy_budget",
                "gate": "S5",
                "detail": (f"required ventilation level {req} not affordable "
                           f"within the S5 energy budget and no lower level "
                           f"is both admissible and affordable"
                           + ("; OFF is hard-gated during safety heat"
                              if ctx.get("safety_heat") else "")
                           + " — decision explicitly BLOCKED, no command"),
            }
        return {"feasible": False,
                "blocked": "all_states_inadmissible_or_infeasible",
                "shed_order": "comfort -> floor -> lighting",
                "shortfall": shortfall}
    best = min(feasible, key=lambda c: (c["violations"], c["expected_mid_w"],
                                        c["pref_prev"]))
    shortfall = None
    if best["mapped"][0] < req \
            and not any(st["mapped"][0] == req for st in feasible):
        shortfall = {
            "type": "ventilation",
            "required_fan_level": req,
            "executable_fan_level": best["mapped"][0],
            "reason": "energy_budget",
            "gate": "S5",
            "detail": (f"required ventilation level {req} rejected by the S5 "
                       f"energy-budget gate; strongest affordable level "
                       f"{best['mapped'][0]} selected — the required "
                       f"ventilation is NOT fully satisfied"),
        }
    return {"feasible": True, "best": best, "n_feasible": len(feasible),
            "shed_order": None, "shortfall": shortfall}


# ---------------------------------------------------------------------------
# Gates S1–S5 (Table 10-2 R-cycle; PDF D7)
# ---------------------------------------------------------------------------
def evaluate_gates(ctx: dict, st: SupervisorState, now: float, cfg) -> dict:
    """Returns {gate: (passed, reason)}. ctx supplies health/blocks, demand
    persistence, budget verdict, actuator verification flag."""
    gates = {}
    blocking = set(ctx.get("blocking_sensors") or [])
    contributing = {"dht11", "acs712"}
    if ctx.get("mq_shop"):
        contributing.add("mq135")
    bad = contributing & blocking
    # thermal demand with valid unified T is still allowed when only IR is degraded
    gates["S1"] = (not bad, f"sensor_health:{sorted(bad)}" if bad else "ok")

    n_env = cfg.derived["n_env"]
    dwell_ticks = cfg.derived["dwell_ticks"]
    dwell_ok = (st.last_change_tick is None
                or (st.tick - st.last_change_tick) >= dwell_ticks)
    persist_ok = (not ctx.get("thermal_demand")
                  or ctx.get("thermal_persist_n", 0) >= n_env)
    gates["S2"] = (dwell_ok and persist_ok,
                   f"dwell={dwell_ok},persistence={persist_ok}")

    manual_active = bool(st.manual_override_until
                         and now < st.manual_override_until)
    gates["S3"] = (not manual_active,
                   "manual_override_active" if manual_active else "ok")

    if ctx.get("mode") == "auto_command" and not ctx.get("fan_physically_verified"):
        gates["S4"] = (False, "actuator_presence_unverified")
    else:
        gates["S4"] = (True, "pwm_capability_known")

    gates["S5"] = (bool(ctx.get("budget_feasible")), ctx.get("budget_reason", "ok"))
    return gates


# ---------------------------------------------------------------------------
# FSM advance (Table 10-7)
# ---------------------------------------------------------------------------
def advance_fsm(st: SupervisorState, ctx: dict, now: float, cfg) -> dict:
    """One FSM step. Returns transition info. ALARM_LATCH exit is operator-only."""
    prev = st.fsm
    ev = ctx
    top_sev = ev.get("top_severity")
    energy_ratio = ev.get("energy_used_ratio", 0.0)

    if st.fsm == ALARM_LATCH:
        return {"from": prev, "to": prev, "latched": True}

    if top_sev == "CRITICAL":
        st.pre_alarm_fsm = st.fsm if st.fsm != ALARM_LATCH else st.pre_alarm_fsm
        st.fsm = ALARM_LATCH
        st.alarm_ack_required = True
        return {"from": prev, "to": st.fsm, "latched": True}

    demand_vent = ev.get("safety_heat") or ev.get("thermal_demand") \
        or ev.get("air_floor")
    saving_window = energy_ratio >= 0.70

    if st.fsm == VENTILATING:
        cleared = (not ev.get("safety_heat")
                   and not ev.get("thermal_escalation_cleared_pending")
                   and not ev.get("air_floor"))
        if ev.get("vent_cleared"):
            st.fsm = NORMAL
    elif st.fsm == ENERGY_SAVE:
        if ev.get("safety_heat"):
            st.fsm = VENTILATING           # one-way safety bypass (Doc B §4.7)
        elif demand_vent:
            st.fsm = VENTILATING
        elif energy_ratio < 0.60 or not saving_window:
            st.fsm = NORMAL
    elif st.fsm == DEGRADED:
        if not ev.get("health_degraded"):
            st.fsm = NORMAL
    else:  # NORMAL
        if ev.get("health_degraded") and not demand_vent:
            st.fsm = DEGRADED
        elif demand_vent:
            st.fsm = VENTILATING
        elif saving_window and not demand_vent:
            st.fsm = ENERGY_SAVE

    return {"from": prev, "to": st.fsm, "latched": False}
