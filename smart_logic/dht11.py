"""dht11.py — L1 environmental processor (USL §8.2, Listing P3, E10b; DHT11 package
contract). Causal, quantisation-aware; single samples carry no evidence (n_env
persistence); constant output is ambiguity (suspect_stale flag), never resolved
by guessing; comfort from policy + literature, never from data.
"""

from __future__ import annotations

from dataclasses import dataclass, field

BAND_BELOW = "below"
BAND_IN = "in"
BAND_ESCALATED = "escalated"
BAND_SAFETY = "safety"


@dataclass
class EnvState:
    t_hat: float | None = None        # smoothed temperature
    rh_hat: float | None = None       # smoothed humidity
    dev_n: int = 0                    # deviation persistence counter (n_env)
    temp_ring: list = field(default_factory=list)   # raw T for the stale window
    stale: bool = False
    band: str = BAND_IN
    escalated_n: int = 0
    clear_n: int = 0
    safety_n: int = 0
    rh_support_n: int = 0
    last_ts: float | None = None


def process_env(st: EnvState, temp_c: float | None, rh_pct: float | None,
                now: float, cfg) -> dict:
    """One environmental step. Invalid/missing: hold last causal state, flags
    decay is suspended (never infer from stale or invalid measurements)."""
    if temp_c is None or rh_pct is None:
        return {"t_hat": st.t_hat, "rh_hat": st.rh_hat, "dev_active": st.dev_n >= cfg.derived["n_env"],
                "stale": st.stale, "band": st.band, "held": True,
                "rh_support_active": st.rh_support_n * cfg.decision_tick_s >= cfg.rh_support_min_s}

    alpha = cfg.decision_tick_s / (cfg.dht_tau_s + cfg.decision_tick_s)   # E10b
    # Declared initialisation: the EMA is SEEDED with the first valid sample
    # (avoids a systematic cold-start bias toward zero; P10 discipline).
    st.t_hat = temp_c if st.t_hat is None else st.t_hat + alpha * (temp_c - st.t_hat)
    st.rh_hat = rh_pct if st.rh_hat is None else st.rh_hat + alpha * (rh_pct - st.rh_hat)

    # stale rule (executed package): zero range across ~5 min — flag, not diagnosis
    st.temp_ring.append(temp_c)
    if len(st.temp_ring) > cfg.derived["stale_ticks"]:
        st.temp_ring.pop(0)
    st.stale = (len(st.temp_ring) == cfg.derived["stale_ticks"]
                and (max(st.temp_ring) - min(st.temp_ring)) == 0.0)

    # deviation flags: |T_hat - T_hi| > 1.0 or RH outside band by > 2.5 ppt (n_env)
    t_dev = abs(st.t_hat - cfg.t_hi_c) > cfg.dev_flag_t_c
    rh_dev = (st.rh_hat < cfg.rh_lo_pct - cfg.dev_flag_rh_ppt
              or st.rh_hat > cfg.rh_hi_pct + cfg.dev_flag_rh_ppt)
    st.dev_n = st.dev_n + 1 if (t_dev or rh_dev) else 0

    # humidity support rule: RH > 80 % sustained 10 min (never sole trigger)
    if st.rh_hat > cfg.rh_support_pct:
        st.rh_support_n += 1
    else:
        st.rh_support_n = 0

    # comfort band state with hysteresis (D5): T_on = T_hi + H, T_off = T_hi
    t_on = cfg.t_hi_c + cfg.t_hyst_c
    t_off = cfg.t_hi_c
    n_env = cfg.derived["n_env"]
    if st.t_hat >= cfg.t_safety_c:
        st.safety_n += 1
    else:
        st.safety_n = 0
    if st.t_hat >= t_on:
        st.escalated_n += 1
        st.clear_n = 0
    elif st.t_hat <= t_off:
        st.clear_n += 1
        st.escalated_n = 0
    else:
        st.escalated_n = 0
        st.clear_n = 0

    if st.safety_n >= n_env:
        st.band = BAND_SAFETY
    elif st.band == BAND_SAFETY:
        st.band = BAND_SAFETY if st.t_hat >= cfg.t_safety_c else (
            BAND_ESCALATED if st.escalated_n >= n_env else
            BAND_IN if st.clear_n >= n_env else BAND_SAFETY)
    elif st.escalated_n >= n_env:
        st.band = BAND_ESCALATED
    elif st.band == BAND_ESCALATED:
        st.band = BAND_IN if st.clear_n >= n_env else BAND_ESCALATED
    else:
        st.band = BAND_IN

    st.last_ts = now
    tightening = cfg.activity_tightening
    return {
        "t_hat": st.t_hat, "rh_hat": st.rh_hat,
        "dev_active": st.dev_n >= n_env,
        "stale": st.stale,
        "band": st.band,
        "escalated": st.escalated_n >= n_env,
        "safety": st.safety_n >= n_env,
        "t_on_effective": (cfg.t_hi_c + cfg.t_hyst_c
                           - (1.0 if tightening else 0.0)),   # optional 1 degC tightening
        "rh_support_active": st.rh_support_n * cfg.decision_tick_s >= cfg.rh_support_min_s,
        "held": False,
    }


def cross_sensor_conflict(t_hats: dict, cfg) -> dict:
    """Any shop's smoothed T more than 3 degC from the median of the valid three
    -> D7 WARN; unified temperature = median of the valid ones (median substitution
    is an availability measure, not calibration — Table 10-5)."""
    valid = {sid: t for sid, t in t_hats.items() if t is not None}
    if len(valid) < 2:
        return {"conflict": False, "offenders": [], "unified_t": None}
    svals = sorted(valid.values())
    n = len(svals)
    med = svals[n // 2] if n % 2 else (svals[n // 2 - 1] + svals[n // 2]) / 2.0
    offenders = [sid for sid, t in valid.items() if abs(t - med) > cfg.conflict_spread_c]
    unified = med
    return {"conflict": bool(offenders), "offenders": offenders, "unified_t": unified}
