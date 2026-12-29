"""z1_channel.py — bounded robust-z auxiliary channel, shadow mode (USL §9.5, D8,
Listing P8, E15). Four guards: declared rule, fixed belt, cap, declared degradation.
INFO-only; outputs recorded, never decisional (fusion D17–D19 decorate only).

E15 semantics: the window W holds the last N_WIN valid i_med (5-sample median)
samples; the jump test compares the conditioning EWMA (i_ref) against the
window median: |i_ref - Median_w| > 3.5 * scale_w. A Z1 jump is associated
with a local step (C4) that fired within T_assoc = 2 cycles.
"""

from __future__ import annotations

from dataclasses import dataclass, field

Z_SILENT = "Z_SILENT"
Z_CORROBORATE = "Z_CORROBORATE"
Z_OUT_OF_BAND_JUMP = "Z_OUT_OF_BAND_JUMP"
Z_DISSENT = "Z_DISSENT"
Z_DEGRADED = "Z_DEGRADED"


@dataclass
class Z1State:
    window: list = field(default_factory=list)   # last N_WIN valid i_med samples
    dissent_run: int = 0
    dissent_hist: list = field(default_factory=list)   # bounded 10-cycle history
    degraded_reason: str | None = None
    last_state: str = Z_DEGRADED
    last_scale: float | None = None


def _median(xs):
    s = sorted(xs)
    n = len(s)
    if n == 0:
        return None, None
    med = s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2.0
    mad = sorted(abs(x - med) for x in s)[n // 2]
    return med, mad


def z1_reset(st: Z1State):
    """Full reset on restart/connectivity loss (hygiene rule 3)."""
    st.window.clear()
    st.dissent_run = 0
    st.dissent_hist.clear()
    st.degraded_reason = "reset"


def z1_channel(st: Z1State, i_med: float | None, i_ref: float | None,
               valid: bool, local_step_recent: bool, now: float,
               last_command_ts: float | None, cfg) -> dict:
    """One Z1 evaluation. Returns {state, scale, decisional=False}.

    Hygiene: valid samples only; no sample within T_settle of a command; a gap
    (invalid sample) breaks the window (soft reset of history, not full state).
    """
    out = {"state": st.last_state, "scale": st.last_scale, "decisional": False}

    if not valid or i_med is None:
        st.window.clear()                      # gap breaks the window
        st.degraded_reason = "window_gap"
        st.last_state = Z_DEGRADED
        out.update(state=st.last_state, scale=None)
        return out

    if last_command_ts is not None and (now - last_command_ts) < cfg.t_settle_s:
        # within T_settle of a command: do not pollute the window
        st.last_state = Z_SILENT
        out.update(state=st.last_state)
        return out

    st.window.append(float(i_med))
    if len(st.window) > cfg.z1_n_win:
        st.window.pop(0)

    if len(st.window) < cfg.z1_n_min:
        st.degraded_reason = "window_not_ready"
        st.last_state = Z_DEGRADED
        out.update(state=st.last_state, scale=None)
        return out

    med, mad = _median(st.window)
    scale = max(1.4826 * (mad or 0.0), cfg.z1_madfloor_a)
    st.last_scale = scale
    if scale > cfg.z1_s_cap_a:
        st.degraded_reason = "scale_over_cap"
        st.last_state = Z_DEGRADED
        out.update(state=st.last_state, scale=scale)
        return out

    st.degraded_reason = None
    jump = (i_ref is not None
            and abs(i_ref - med) > cfg.z1_k * scale)
    if jump:
        st.dissent_run = 0
        st.last_state = (Z_CORROBORATE if local_step_recent
                         else Z_OUT_OF_BAND_JUMP)
    else:
        if local_step_recent:
            st.dissent_run += 1
            st.dissent_hist.append(1)
            st.last_state = (Z_DISSENT if st.dissent_run >= cfg.z1_k_dissent
                             else Z_SILENT)
        else:
            st.dissent_run = 0
            st.last_state = Z_SILENT
    if len(st.dissent_hist) > 10:
        st.dissent_hist.pop(0)
    out.update(state=st.last_state, scale=scale)
    return out
