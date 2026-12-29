"""detectors.py — L3 electrical detectors (USL §9.3–9.5, Listing P7; E6–E11).

Known-sigma EWMA control chart with exact finite-time limits + expectation-step
and local-step detectors + sustained-excess counter. Freeze-not-reseed masking
after commanded transitions. No data-derived scale anywhere (four-guard audit).
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class DetectorState:
    t: int = 0                 # valid unmasked samples seen since init/restart
    z: float = 0.0             # EWMA statistic, zero initialisation (E6)
    over: int = 0              # consecutive |z| above limit
    clear: int = 0             # consecutive |z| below 0.5*limit while alarmed
    alarm: bool = False
    alarm_reason: str | None = None
    mask_ticks_left: int = 0   # T_mask countdown after a commanded transition
    sustained_excess: int = 0  # C3 counter
    last_limit: float | None = None


def finite_limit(t: int, u_tot: float, cfg) -> float:
    """E7: exact finite-time EWMA limit L*sigma_z(t); widest at t=1 (cold start)."""
    lam = cfg.lambda_chart
    if t <= 0:
        t = 1
    sigma = u_tot * ((lam * (1 - (1 - lam) ** (2 * t)) / (2 - lam)) ** 0.5)
    return cfg.l_chart * sigma


def update_chart(st: DetectorState, r: float | None, u_tot: float, cfg) -> dict:
    """One detector step with a valid residual. Masking/freeze is decided by the
    engine (detectors are frozen, not re-seeded, during T_mask)."""
    if r is None:
        # invalid measurement: hold last z, pause persistence counting (Table 10-5)
        return {"z": st.z, "limit": st.last_limit, "alarm": st.alarm,
                "step_exp": False, "held": True}

    st.t += 1
    limit = finite_limit(st.t, u_tot, cfg)
    st.last_limit = limit
    st.z = cfg.lambda_chart * r + (1 - cfg.lambda_chart) * st.z

    alarm_event = None
    if st.alarm:
        if abs(st.z) < 0.5 * limit:
            st.clear += 1
            if st.clear >= cfg.n_p:
                st.alarm = False
                st.clear = 0
                alarm_event = "CLEARED"
        else:
            st.clear = 0
    else:
        if abs(st.z) > limit:
            st.over += 1
            if st.over >= cfg.n_p:
                st.alarm = True
                st.over = 0
                alarm_event = "WARN_UNEXPLAINED"
        else:
            st.over = 0

    step_exp = abs(r) > cfg.k_exp_step * u_tot       # E9 expectation step
    return {"z": st.z, "limit": limit, "alarm": st.alarm,
            "step_exp": step_exp, "event": alarm_event, "held": False}


def start_mask(st: DetectorState, cfg):
    st.mask_ticks_left = cfg.derived["mask_ticks"]


def tick_mask(st: DetectorState):
    if st.mask_ticks_left > 0:
        st.mask_ticks_left -= 1


def masked(st: DetectorState) -> bool:
    return st.mask_ticks_left > 0


def update_sustained_excess(st: DetectorState, p_meas: float | None,
                            env, n_sust: int) -> int:
    """C3 sustained envelope excess (P > P_hi + U_ACS for N_sust cycles)."""
    if p_meas is None:
        st.sustained_excess = 0
        return 0
    if p_meas > env.p_hi + env.u_acs:
        st.sustained_excess += 1
    else:
        st.sustained_excess = 0
    return st.sustained_excess
