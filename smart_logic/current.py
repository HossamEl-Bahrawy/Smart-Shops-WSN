"""current.py — L1 ACS712 conditioning (USL §8.5, Listing P5; C5 semantics).

5-sample median (instantaneous reference) + conditioning EWMA (lambda_cond = 0.3)
for pre/post command deltas. Invalid current -> INVALID_CURRENT via health;
no electrical verdict is ever emitted from invalid data; invalid samples never
enter any window (Z1 hygiene rule 2). Never clamped, never absolute-valued.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class CurrentState:
    median_window: list = field(default_factory=list)   # last 5 valid currents
    ewma: float | None = None                           # conditioning EWMA
    pre_command_ewma: float | None = None               # frozen at command issue
    pre_command_i_med: float | None = None              # frozen median reference
    n_valid: int = 0
    last_ts: float | None = None
    last_valid_ts: float | None = None
    commanded_change_ts: float | None = None            # last commanded transition time


def condition_current(st: CurrentState, current_a: float | None, valid: bool,
                      now: float, cfg) -> dict:
    """Update conditioning state. Returns dict with i_med, i_ewma, validity."""
    if not valid or current_a is None:
        # invalid sample: windows are NOT updated (hygiene); hold last causal state
        return {"i_med": _median(st.median_window) if st.median_window else None,
                "i_ewma": st.ewma,
                "valid": False, "n_valid": st.n_valid}

    st.median_window.append(float(current_a))
    if len(st.median_window) > 5:
        st.median_window.pop(0)
    lam = cfg.lambda_cond
    # Declared initialisation: seed the EWMA with the first valid sample
    # (avoids a systematic cold-start bias toward zero; P10 discipline).
    st.ewma = (float(current_a) if st.ewma is None
               else lam * float(current_a) + (1 - lam) * st.ewma)
    st.n_valid += 1
    st.last_ts = now
    st.last_valid_ts = now
    return {"i_med": _median(st.median_window), "i_ewma": st.ewma,
            "valid": True, "n_valid": st.n_valid}


def _median(xs):
    s = sorted(xs)
    n = len(s)
    if n == 0:
        return None
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2.0


def local_step(current_a: float | None, i_med: float | None,
               command_this_cycle: bool, cfg) -> bool:
    """E10 local-step detector: |I - I_med| > 0.12 A with no commanded action
    in the cycle. Fastest channel, lowest severity ceiling (INFO isolated)."""
    if current_a is None or i_med is None or command_this_cycle:
        return False
    return abs(current_a - i_med) > cfg.delta_i_step_a


def command_verification_delta(st: CurrentState, cfg) -> dict:
    """E13 verification: delta vs DELTA_I_CMD, taken as the larger of the
    conditioning-EWMA change and the 5-sample-median change (both are declared
    conditioning references, USL §8.5; the median reacts faster to a step).
    Evaluated by the supervisor at telemetry arrival; the record labels the
    actual latency (conflict C-04: with a 20 s cadence the check cannot run
    inside 10 s and is labelled 'verification_delayed_by_cadence').
    """
    deltas = []
    if st.pre_command_ewma is not None and st.ewma is not None:
        deltas.append(st.ewma - st.pre_command_ewma)
    if st.pre_command_i_med is not None and st.median_window:
        deltas.append(_median(st.median_window) - st.pre_command_i_med)
    if not deltas:
        return {"delta_a": None, "verified": False}
    delta = max(deltas, key=abs)
    return {"delta_a": delta, "verified": abs(delta) >= cfg.delta_i_cmd_a}


def freeze_pre_command(st: CurrentState):
    st.pre_command_ewma = st.ewma
    st.pre_command_i_med = _median(st.median_window)


def clear_pre_command(st: CurrentState):
    st.pre_command_ewma = None
    st.pre_command_i_med = None
