"""budget.py — L2 energy-budget computer + S5 feasibility gate (USL §8.7, §9.7,
E12–E14). Owner screenshot fixtures (ESTIMATED/UNVERIFIED); measured node power
where valid, SCPE midpoint (labelled estimate) where offline; gateways are state
model estimates; no SoC, no measured runtime — theoretical only.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class BudgetState:
    e_used_wh: float = 0.0
    last_integration_ts: float | None = None
    integration_gaps_skipped: int = 0
    battery_model: str = "assumed_full_pack"      # disclosed from-full assumption


def node_power_contribution(p_meas: float | None, env_mid: float) -> tuple[float, str]:
    """Measured node power, or SCPE midpoint labelled 'estimate' when offline."""
    if p_meas is not None:
        return p_meas, "measured"
    return env_mid, "estimate"


def gateway_power(primary_active: bool, backup_active: bool, cfg) -> dict:
    """Gateway state model — estimates, never measurements (PDF §3.4)."""
    lo, hi = cfg.p_gateway_active
    mid = (lo + hi) / 2.0
    return {
        "primary_w": mid if primary_active else cfg.p_gateway_standby_w,
        "backup_w": mid if backup_active else cfg.p_gateway_standby_w,
        "provenance": "state_model_estimate",
    }


def integrate_energy(st: BudgetState, p_sys_w: float, now: float, cfg) -> dict:
    """E13: E_used += P_sys * dt with an explicit gap rule — no integration
    across gaps longer than energy_gap_limit_s (restarts/gaps stay honest)."""
    out = {"e_used_wh": st.e_used_wh, "integrated_wh": 0.0, "gap_skipped": False}
    if st.last_integration_ts is None:
        st.last_integration_ts = now
        return out
    dt = now - st.last_integration_ts
    if dt <= 0:
        return out
    if dt > cfg.energy_gap_limit_s:
        st.integration_gaps_skipped += 1
        st.last_integration_ts = now
        out["gap_skipped"] = True
        return out
    wh = p_sys_w * (dt / 3600.0)
    st.e_used_wh += wh
    st.last_integration_ts = now
    out.update(e_used_wh=st.e_used_wh, integrated_wh=wh)
    return out


def runtime_bounds(remaining_wh: float, p_sys_lo: float, p_sys_hi: float):
    """E14: [E_rem/P_hi, E_rem/P_lo] in minutes (positive bounds only)."""
    if remaining_wh <= 0 or p_sys_lo <= 0 or p_sys_hi <= 0:
        return None
    return (remaining_wh / p_sys_hi * 60.0, remaining_wh / p_sys_lo * 60.0)


def system_envelope_for_state(shops_states: dict, candidate_state: dict, cfg) -> tuple:
    """P_sys envelope for a candidate system state.

    shops_states: {shop_id: {"env": (p_lo, p_hi) of that node's class band}}.
    candidate_state: {shop_id: (fan, led_on)} where `fan` is an executable PWM
    level 0..2 (duty-scaled fan power) or a legacy bool (full nameplate) for
    the two-state call sites — both reproduce the USL Table 9-3 fan-on rows
    for True/1.0 W and keep the S5 gate conservative for any level.
    Gateways contribute their ACTIVE band bounds on both edges (conservative
    S5 arithmetic) — reproduces USL Table 9-3 rows exactly:
      floor 3.5–7.4 W, fans-on 6.5–10.4 W, fans+LEDs 8.0–11.9 W.
    Returns (P_lo_sys, P_hi_sys).
    """
    p_lo = p_hi = 0.0
    lo, hi = cfg.p_gateway_active
    p_lo += 2 * lo
    p_hi += 2 * hi
    for sid, info in shops_states.items():
        fan, led_on = candidate_state.get(sid, (False, False))
        band = cfg.node_band(sid)
        add = cfg.fan_power_w(fan) + (cfg.p_led_w if led_on else 0.0)
        p_lo += band[0] + add
        p_hi += band[1] + add
    return p_lo, p_hi


def budget_feasible(st: BudgetState, shops_states: dict, candidate_state: dict,
                    cfg) -> dict:
    """S5 predicate (E14): feasible ⇔ (E_usable − E_used) ≥ P_hi_sys(u) · W_req."""
    remaining = cfg.e_usable_wh - st.e_used_wh
    p_lo, p_hi = system_envelope_for_state(shops_states, candidate_state, cfg)
    need = p_hi * cfg.w_req_h
    feasible = remaining >= need
    bounds = runtime_bounds(remaining, p_lo, p_hi)
    return {
        "feasible": feasible,
        "remaining_wh": round(remaining, 4),
        "p_sys_lo_w": round(p_lo, 3),
        "p_sys_hi_w": round(p_hi, 3),
        "required_wh": round(need, 4),
        "runtime_bounds_min": (None if bounds is None
                               else (round(bounds[0], 1), round(bounds[1], 1))),
        "battery_model": st.battery_model,
        "provenance": "theoretical_estimated_unverified",
    }


def battery_side_currents(p_load_lo: float, p_load_hi: float, cfg) -> dict:
    """Battery-side current for both pack wirings — displayed, never trusted
    for control (PDF E14 note; topology unresolved, conflict register)."""
    v_3s = cfg.batt_cells * cfg.batt_v          # 11.1 V
    v_1s3p = cfg.batt_v                          # 3.7 V
    return {
        "pack_3s_a": (round(p_load_lo / (cfg.buck_eta * v_3s), 3),
                      round(p_load_hi / (cfg.buck_eta * v_3s), 3)),
        "pack_1s3p_a": (round(p_load_lo / (cfg.buck_eta * v_1s3p), 3),
                        round(p_load_hi / (cfg.buck_eta * v_1s3p), 3)),
        "provenance": "theoretical_both_topologies_undocumented",
    }
