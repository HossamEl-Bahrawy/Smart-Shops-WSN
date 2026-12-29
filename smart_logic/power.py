"""power.py — L2 SCPE, residuals, consistency gate (USL §9.1–9.2, Listing P6; E1–E5).

The envelope is never narrowed by observed data at runtime (D1). The ACS712
measures current; power = V_BUS * I with V_BUS a fixed project constant (§6.2).
Measured current, assumed bus, computed power and invalid states stay separate.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class Envelope:
    p_lo: float
    p_hi: float
    mid: float
    u_est: float
    u_acs: float
    u_tot: float
    fan_on: bool
    led_on: bool
    shop_id: int
    fan_level: int = 0       # executable PWM level of the commanded state (0..2)


def _fan_arg_to_level(fan) -> int:
    """Normalise a fan argument to its executable level for reporting.

    bool -> 1/0 (legacy two-state call sites, full-nameplate power);
    int 0..2 -> itself (duty-scaled power, per cfg.envelope). Validation of
    the value itself happens in cfg.envelope (invalid -> ValueError)."""
    if isinstance(fan, bool):
        return 1 if fan else 0
    if isinstance(fan, int) and fan in (0, 1, 2):
        return fan
    raise ValueError(
        f"fan level must be an int 0..2 (or a legacy bool), got {fan!r}")


def scpe_envelope(shop_id: int, fan, led_on: bool, cfg) -> Envelope:
    """E1–E2: specification-table interval for the commanded state.

    `fan` is the commanded fan state: an executable PWM level 0..2
    (duty-scaled fan power) or a legacy bool (full nameplate) for the
    two-state call sites."""
    p_lo, p_hi = cfg.envelope(shop_id, fan, led_on)
    level = _fan_arg_to_level(fan)
    u_est = cfg.u_est(shop_id)
    u_acs = cfg.u_acs()
    return Envelope(p_lo, p_hi, (p_lo + p_hi) / 2.0, u_est, u_acs,
                    u_est + u_acs, bool(level), led_on, shop_id, level)


def measured_power(current_a: float | None, v_bus: float):
    """E3: P = V_BUS * I. Returns None when current is missing (never zero)."""
    if current_a is None:
        return None
    return v_bus * current_a


def residual(p_meas: float | None, env: Envelope):
    """E2: r = P_meas - E. None when no valid measurement."""
    if p_meas is None:
        return None
    return p_meas - env.mid


def interval_gate(p_meas: float | None, env: Envelope, cfg) -> str:
    """E5: stateless consistency verdict.

    Returns 'consistent' | 'inconsistent' | 'inconclusive' (invalid current ->
    INCONCLUSIVE; routed to health, never a verdict). Closed bounds: exactly at a
    bound counts as consistent.
    """
    if p_meas is None:
        return "inconclusive"
    margin = env.u_acs + cfg.v_voltage_fraction * p_meas
    lo = env.p_lo - margin
    hi = env.p_hi + margin
    if lo <= p_meas <= hi:
        return "consistent"
    return "inconsistent"


def sustained_excess_active(p_meas: float | None, env: Envelope, n_sust: int,
                            counter: int) -> int:
    """C3 semantics: P_meas > P_hi + U_ACS for N_sust cycles (hysteresis handled by
    caller resetting the counter on return inside the envelope). Returns new count."""
    if p_meas is None:
        return 0
    if p_meas > env.p_hi + env.u_acs:
        return counter + 1
    return 0
