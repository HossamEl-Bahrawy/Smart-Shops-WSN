"""spec_config.py — USL constants registry (USL PDF Table 10-4; MASTER prompt §6).

Every constant carries: value, unit, provenance class, source. Provenance classes:
  usl_pdf          — Unified Smart Logic report (algorithm authority, §9 / Table 10-4)
  owner_binding    — binding project-owner decision (MASTER prompt §6; hierarchy #1)
  executed_pkg     — executed sensor-analysis package (DHT11 / MQ-135 v2 contracts)
  datasheet        — component datasheet value
  policy           — administrative/operator default (configurable, never learned)
  engineering      — declared engineering assumption (flagged)
  derived          — computed from other registered constants by a documented formula

NO parameter is fitted to project operating data (MASTER §6.6, USL §3.2 strip-the-data test).
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass, field


# ---------------------------------------------------------------------------
# Provenance registry entry
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Constant:
    name: str
    value: object
    unit: str
    provenance: str
    source: str
    note: str = ""


def _c(name, value, unit, provenance, source, note=""):
    return Constant(name, value, unit, provenance, source, note)


# ---------------------------------------------------------------------------
# Registered constants (Table 10-4 rows; each also documented in reports/)
# ---------------------------------------------------------------------------
REGISTRY: list[Constant] = [
    # --- Electrical reference (E3/E4) --------------------------------------
    _c("V_BUS_V", 5.0, "V", "owner_binding", "MASTER §6.2",
       "fixed node supply bus for P = V*I; not the ACS712 signal voltage"),
    _c("V_VOLT_FRACTION", 0.05, "fraction", "usl_pdf", "USL E3 (5 V ± 5 %)",
       "U_volt = 0.05 * P_meas"),
    # HARDWARE CORRECTION (2026-10-22): the installed current sensor is the
    # ACS712-20A (100 mV/A nominal). This supersedes the earlier 30 A binding
    # (0.066 V/A, conflict register C-02) in every active measurement path.
    _c("ACS712_SENSITIVITY_V_PER_A", 0.100, "V/A", "owner_binding",
       "MASTER hardware correction (2026-10-22): installed sensor is ACS712-20A",
       "supersedes the earlier 30 A binding (0.066 V/A, conflict C-02); "
       "PDF reference default 185 mV/A is documentation-only"),
    _c("ACS712_SENSITIVITY_V_PER_A_PDF", 0.185, "V/A", "usl_pdf", "USL E4 / Table 3-3 #1",
       "reference configuration used to reproduce PDF numbers in tests"),
    _c("ACS712_V_NOISE_PP_V", 0.0125, "V", "usl_pdf", "USL E4 (10-15 mV p-p band midpoint)",
       "datasheet-class output noise"),
    # --- SCPE envelope (E1/E2, Table 9-1) ----------------------------------
    _c("B_STD_LO_W", 0.6, "W", "usl_pdf", "USL E1 (prompt node estimate minus rated fan)"),
    _c("B_STD_HI_W", 1.3, "W", "usl_pdf", "USL E1"),
    _c("B_MQ_LO_W", 1.3, "W", "usl_pdf", "USL E1 (adds always-on MQ-135 heater)"),
    _c("B_MQ_HI_W", 2.3, "W", "usl_pdf", "USL E1"),
    _c("P_FAN_W", 1.0, "W", "usl_pdf", "USL D9 (5 V x 0.2 A nameplate)"),
    _c("P_LED_W", 0.5, "W", "usl_pdf", "USL Table 3-2 (LED 0.5 W)"),
    _c("FAN_DUTY_FRACS", (0.0, 0.66, 1.0), "fraction", "engineering",
       "ShopNode FanController.h PWM duty placeholders (level 0 = 0 %, "
       "1 = ~66 %, 2 = 100 %)",
       "per-level fan power = P_FAN_W x duty; placeholders pending "
       "hardware verification, flagged in FanController.h itself"),
    _c("P_GATEWAY_ACTIVE_LO_W", 0.5, "W", "owner_estimate", "MASTER §6.2.2 screenshot"),
    _c("P_GATEWAY_ACTIVE_HI_W", 1.25, "W", "owner_estimate", "MASTER §6.2.2 screenshot"),
    _c("P_GATEWAY_STANDBY_W", 0.1, "W", "usl_pdf", "USL Table 3-2 (flagged assumption)"),
    # --- Detectors (E6-E11, E15) -------------------------------------------
    _c("LAMBDA_CHART", 0.2, "-", "usl_pdf", "USL D4/E6 (monitoring chart)"),
    _c("L_CHART", 3.0, "-", "usl_pdf", "USL D4/E6"),
    _c("N_P", 3, "samples", "usl_pdf", "USL D4 (alarm/clear persistence)"),
    _c("LAMBDA_COND", 0.3, "-", "usl_pdf", "USL D4/E15 (conditioning smoother)"),
    _c("K_EXP_STEP", 3.0, "-", "usl_pdf", "USL E9 (expectation step = 3xU_tot)"),
    _c("DELTA_I_STEP_A", 0.12, "A", "engineering", "USL E10 (60 % of rated fan step)"),
    _c("DELTA_I_CMD_A", 0.12, "A", "engineering", "USL E13 (verification delta)"),
    _c("I_OFF_CEILING_A", 0.32, "A", "derived", "USL Table 10-4 (OFF-state ceiling + margin)"),
    _c("T_MASK_S", 15.0, "s", "engineering", "USL E11 (3*5 s; cadence-converted to ticks)"),
    _c("N_SUST_T", 30.0, "s", "engineering", "USL C3 (N_sust = 6 cycles @5 s; seconds form)"),
    _c("T_VERIFY_S", 10.0, "s", "engineering", "USL D7 (command verification window)"),
    _c("T_SETTLE_S", 5.0, "s", "usl_pdf", "USL E15 (Z1 hygiene)"),
    _c("Z1_N_WIN", 60, "samples", "usl_pdf", "USL E15 (60 valid samples)"),
    _c("Z1_N_MIN", 20, "samples", "usl_pdf", "USL E15"),
    _c("Z1_K", 3.5, "-", "usl_pdf", "USL E15 (Iglewicz-Hoaglin modified z)"),
    _c("Z1_MADFLOOR_A", 0.04, "A", "usl_pdf", "USL E15 (fixed belt)"),
    _c("Z1_S_CAP_A", 0.06, "A", "usl_pdf", "USL E15 (cap suspends channel)"),
    _c("Z1_SIGMA_CAL_A", 0.025, "A", "engineering", "USL §9.5 (post-calibration value; unused until calibration)"),
    _c("Z1_K_DISSENT", 3, "cycles", "usl_pdf", "USL Table 10-4 (dissent persistence in 10 cycles)"),
    # --- Environmental policy (E10b, D5) ------------------------------------
    _c("T_LO_C", 22.0, "degC", "policy", "USL D5 (literature-sourced, operator-adjustable)"),
    _c("T_HI_C", 26.0, "degC", "policy", "USL D5"),
    _c("T_HYST_C", 2.0, "degC", "derived", "USL D5 (= DHT11 ±2 degC accuracy band)"),
    _c("T_SAFETY_C", 33.0, "degC", "policy", "USL D5 (>= T_on + 5)"),
    _c("RH_LO_PCT", 30.0, "%RH", "policy", "USL D5 (EPA-derived)"),
    _c("RH_HI_PCT", 60.0, "%RH", "policy", "USL D5"),
    _c("RH_SUPPORT_PCT", 80.0, "%RH", "policy", "USL D5 (Doc B support rule)"),
    _c("RH_SUPPORT_MIN_S", 600.0, "s", "policy", "USL D5 (10 min)"),
    _c("DHT_TAU_S", 9.0, "s", "executed_pkg", "DHT11 package (EMA tau)"),
    _c("DEV_FLAG_T_C", 1.0, "degC", "executed_pkg", "DHT11 package (half accuracy band)"),
    _c("DEV_FLAG_RH_PPT", 2.5, "ppt", "executed_pkg", "DHT11 package"),
    _c("STALE_WINDOW_S", 300.0, "s", "executed_pkg", "DHT11 package 150 samples @2 s = 5 min"),
    _c("N_ENV_T", 15.0, "s", "usl_pdf", "USL D10 (n_env = 3 @5 s; seconds form)"),
    _c("DHT_RANGE_MIN_C", 0.0, "degC", "datasheet", "DHT11 0-50 degC"),
    _c("DHT_RANGE_MAX_C", 50.0, "degC", "datasheet", "DHT11"),
    _c("DHT_RH_MIN_PCT", 20.0, "%RH", "datasheet", "DHT11 20-90 %RH"),
    _c("DHT_RH_MAX_PCT", 90.0, "%RH", "datasheet", "DHT11"),
    _c("CONFLICT_SPREAD_C", 3.0, "degC", "usl_pdf", "USL §8.2 (cross-node conflict)"),
    # --- MQ-135 (E10c; executed package contract) ---------------------------
    _c("MQ_SHORT_WIN_S", 720.0, "s", "executed_pkg", "MQ-135 v2 (12 min)"),
    _c("MQ_LONG_WIN_S", 21600.0, "s", "executed_pkg", "MQ-135 v2 (6 h)"),
    _c("MQ_SCALE_WIN_S", 3600.0, "s", "executed_pkg", "MQ-135 lib causal_robust_scale window=60min"),
    _c("MQ_Z_FLOOR_COUNTS", 1.0, "counts", "executed_pkg", "MQ-135 v2 (1-ADC-count MAD floor)"),
    _c("MQ_K_PERSIST", 4.0, "-", "executed_pkg", "MQ-135 v2 (|z| > 4)"),
    _c("MQ_EVENT_WIN_S", 120.0, "s", "executed_pkg", "MQ-135 v2 (entire trailing 2-min window)"),
    _c("MQ_RECOVER_Z", 1.0, "-", "executed_pkg", "MQ-135 v2 (5-min rolling median of |z| < 1)"),
    _c("MQ_RECOVER_WIN_S", 300.0, "s", "executed_pkg", "MQ-135 v2"),
    _c("MQ_WARMUP_S", 3600.0, "s", "executed_pkg", "MQ-135 v2 (statistical warmup 1 h)"),
    _c("MQ_BURN_IN_H", 24.0, "h", "datasheet", "MQ-135 heater preheat 24-48 h (conservative low bound)"),
    _c("MQ_UNTRUSTED_MISSING_FRAC", 0.5, "-", "executed_pkg", "MQ-135 v2"),
    _c("MQ_MAD_MIN_PERIODS", 20, "samples", "executed_pkg", "MQ-135 lib min_periods"),
    # --- IR / activity (E10d) ------------------------------------------------
    _c("ACT_WINDOW_S", 300.0, "s", "usl_pdf", "USL §8.4 (5-min activity window)"),
    _c("ALPHA_RHO", 0.3, "-", "usl_pdf", "USL E10d (intensity EMA)"),
    _c("R1_EVENTS", 2, "events/window", "policy", "USL §8.4 (service policy default)"),
    _c("R2_EVENTS", 8, "events/window", "policy", "USL §8.4"),
    _c("N_CAP", 30, "persons", "policy", "USL §8.4 (occupancy clamp)"),
    _c("AMBIGUITY_RATIO_LIMIT", 0.30, "-", "usl_pdf", "USL §8.4 (D16)"),
    # --- Supervisory (D6/D7/D10/D11) ----------------------------------------
    _c("T_DWELL_S", 60.0, "s", "engineering", "USL D7 (one commanded change per window)"),
    _c("MANUAL_OVERRIDE_TTL_S", 60.0, "s", "policy", "60-second manual-command priority window"),
    _c("FRESH_GAP_S", 0.0, "s", "derived", "freshness gate gap > 3*DT (computed at runtime)"),
    _c("N_FREEZE_TICKS", 20, "ticks", "usl_pdf", "USL §8.1 (freeze gate)"),
    # --- Energy budget (E12-E14; owner screenshots) --------------------------
    _c("BATT_CELLS", 3, "cells", "owner_estimate", "MASTER §6.2.2 screenshot"),
    _c("BATT_V", 3.7, "V", "owner_estimate", "MASTER §6.2.2"),
    _c("BATT_AH", 1.2, "Ah", "owner_estimate", "MASTER §6.2.2"),
    _c("BUCK_ETA", 0.85, "-", "owner_estimate", "MASTER §6.2.2 (assumed efficiency)"),
    _c("E_NOMINAL_WH", 13.32, "Wh", "derived", "3 x 3.7 x 1.2 (owner arithmetic, verified)"),
    _c("E_USABLE_WH", 11.322, "Wh", "derived", "13.32 x 0.85 (owner arithmetic, verified)"),
    _c("W_REQ_H", 1.0, "h", "policy", "USL §8.7 (remaining service window envelope)"),
    _c("ENERGY_GAP_LIMIT_S", 120.0, "s", "engineering",
       "no integration across gaps longer than this (explicit gap rule, documented)"),
]


def constants_table() -> list[dict]:
    return [c.__dict__ for c in REGISTRY]


# ---------------------------------------------------------------------------
# Runtime configuration
# ---------------------------------------------------------------------------
def _env_float(name: str, default: float) -> float:
    v = os.environ.get(name)
    return float(v) if v not in (None, "") else default


def _env_str(name: str, default: str) -> str:
    v = os.environ.get(name)
    return v if v else default


@dataclass
class SmartLogicConfig:
    """Runtime configuration. All values traceable; nothing learned at runtime.

    Two shipped profiles:
      * ``usl_reference()`` — PDF documentation configuration (dt=5 s, kappa=185 mV/A,
        U_ACS~=0.30 W): used to reproduce USL Table 9-1/9-2 numbers in tests ONLY;
        never the active hardware path (the installed sensor is ACS712-20A).
      * ``integrated_default()`` — owner-bound hardware facts (dt follows the real
        20 s firmware cadence, kappa=100 mV/A for the ACS712-20A installed sensor,
        2026-10-22 hardware correction).
    """

    # timing (MASTER §6.4: 5/10/20 s must be distinct test variables)
    decision_tick_s: float = 5.0
    # ACS712 / uncertainty budget (ACS712-20A: 100 mV/A nominal, 2026-10-22)
    acs712_sensitivity_v_per_a: float = 0.100
    v_noise_pp_v: float = 0.0125
    u_acs_override_w: float | None = None   # documented override (e.g. PDF default 0.30)
    v_bus_v: float = 5.0
    v_voltage_fraction: float = 0.05
    # node class mapping per owner §6.1: shop 1 = MQ-equipped node case
    mq_shop_id: int = 1
    b_std: tuple = (0.6, 1.3)     # W, fixed electronics band, standard node
    b_mq: tuple = (1.3, 2.3)      # W, fixed electronics band, MQ-equipped node
    p_fan_w: float = 1.0
    # PWM duty fractions per fan level 0..2: OFF 0 %, MEDIUM ~66 %, HIGH 100 %.
    # Level-aware fan power = p_fan_w x duty on the executable firmware scale.
    fan_duty_fractions: tuple = (0.0, 0.66, 1.0)
    p_led_w: float = 0.5
    led_present: tuple = (1, 1, 1)   # per-shop LED presence (config; PDF Table 3-3 #5)
    # dispatch posture (MASTER §6.5: shadow default)
    dispatch_mode: str = "recommendation_only"   # or "auto_command"
    fan_physically_verified: bool = False
    control_mode: str = "CENTRAL_AUTO"           # CENTRAL_AUTO | LOCAL_AUTO
    manual_override_ttl_s: float = 60.0
    t_verify_s: float = 10.0
    # policy
    t_lo_c: float = 22.0
    t_hi_c: float = 26.0
    t_hyst_c: float = 2.0
    t_safety_c: float = 33.0
    rh_lo_pct: float = 30.0
    rh_hi_pct: float = 60.0
    rh_support_pct: float = 80.0
    rh_support_min_s: float = 600.0
    activity_tightening: bool = False   # PDF D5 optional refinement (trade-off documented)
    # detectors
    lambda_chart: float = 0.2
    l_chart: float = 3.0
    n_p: int = 3
    lambda_cond: float = 0.3
    k_exp_step: float = 3.0
    delta_i_step_a: float = 0.12
    delta_i_cmd_a: float = 0.12
    i_off_ceiling_a: float = 0.32
    t_mask_s: float = 15.0
    n_sust_s: float = 30.0
    t_settle_s: float = 5.0
    z1_n_win: int = 60
    z1_n_min: int = 20
    z1_k: float = 3.5
    z1_madfloor_a: float = 0.04
    z1_s_cap_a: float = 0.06
    z1_sigma_cal_a: float = 0.025
    z1_k_dissent: int = 3
    # DHT11
    dht_tau_s: float = 9.0
    dev_flag_t_c: float = 1.0
    dev_flag_rh_ppt: float = 2.5
    stale_window_s: float = 300.0
    n_env_s: float = 15.0
    conflict_spread_c: float = 3.0
    # MQ-135
    mq_short_win_s: float = 720.0
    mq_long_win_s: float = 21600.0
    mq_scale_win_s: float = 3600.0
    mq_z_floor: float = 1.0
    mq_k: float = 4.0
    mq_event_win_s: float = 120.0
    mq_recover_z: float = 1.0
    mq_recover_win_s: float = 300.0
    mq_warmup_s: float = 3600.0
    mq_burn_in_h: float = 24.0
    mq_untrusted_missing_frac: float = 0.5
    mq_mad_min_periods: int = 20
    # IR / activity
    act_window_s: float = 300.0
    alpha_rho: float = 0.3
    r1_events: int = 2
    r2_events: int = 8
    n_cap: int = 30
    # current-customer occupancy fallback (documented): a missing, invalid,
    # inconsistent or reset-related occupancy reading holds the last validated
    # count for occ_hold_s before contributing no demand (never zero-treated)
    occ_hold_s: float = 300.0
    # health
    freshness_gap_factor: float = 3.0
    n_freeze_ticks: int = 20
    imax_worst_a: float = 0.76        # worst-case node-class bound: 3.8 W / 5 V
    # schedule (documented default; operator-set, never invented) — 24 h open shop
    schedule_open_hour: int = 0
    schedule_close_hour: int = 24
    # energy
    e_usable_wh: float = 11.322
    batt_cells: int = 3
    batt_v: float = 3.7
    batt_ah: float = 1.2
    buck_eta: float = 0.85
    w_req_h: float = 1.0
    p_gateway_active: tuple = (0.5, 1.25)
    p_gateway_standby_w: float = 0.1
    energy_gap_limit_s: float = 120.0
    # persistence conversions (derived; USL D10 rule n = ceil(T/dt))
    derived: dict = field(default_factory=dict)

    def __post_init__(self):
        self.recompute_derived()

    # ------------------------------------------------------------------
    def recompute_derived(self):
        """USL D10 conversion rule: n = ceil(T / dt) — recorded, not implicit."""
        dt = self.decision_tick_s

        def n(seconds):
            return max(1, int(math.ceil(seconds / dt)))

        self.derived = {
            "dt_s": dt,
            "n_env": n(self.n_env_s),                      # environmental persistence
            "n_sust": n(self.n_sust_s),                    # sustained electrical excess
            "mask_ticks": n(self.t_mask_s),                # commanded-switch freeze
            "dwell_ticks": n(60.0),                        # T_dwell = 60 s
            "stale_ticks": n(self.stale_window_s),
            "act_window_ticks": n(self.act_window_s),
            "fresh_gap_s": self.freshness_gap_factor * dt,  # L0 freshness gate
            "u_acs_w": (self.u_acs_override_w if self.u_acs_override_w is not None
                        else self.v_bus_v * (self.v_noise_pp_v
                                             / self.acs712_sensitivity_v_per_a)),
            "u_acs_source": ("documented_override" if self.u_acs_override_w is not None
                             else "e4_formula"),
            "u_volt_frac": self.v_voltage_fraction,
        }
        return self.derived

    # ------------------------------------------------------------------
    def u_acs(self) -> float:
        """E4 uncertainty from current-sensing noise (computed from config)."""
        return self.derived["u_acs_w"]

    def node_band(self, shop_id: int) -> tuple:
        """Fixed-electronics band by node class (owner §6.1 mapping; conflict C-06)."""
        return self.b_mq if shop_id == self.mq_shop_id else self.b_std

    def u_est(self, shop_id: int) -> float:
        lo, hi = self.node_band(shop_id)
        return (hi - lo) / 2.0

    def u_tot(self, shop_id: int) -> float:
        return self.u_est(shop_id) + self.u_acs()

    def fan_power_w(self, fan_level) -> float:
        """Fan load for an executable PWM level (0..2) or a legacy boolean.

        int 0..2  -> P_FAN_W x duty(level)  (PWM-aware; the Node's executable
                     scale, ControlContract.h fan_level 0..2).
        bool      -> legacy two-state call sites (True = full nameplate 1.0 W,
                     False = 0 W): preserves the USL Table 9-1/9-3 numbers that
                     existing envelope/budget reproduction tests rely on.
        Anything else (None, "2", floats, booleans-as-integers like True when a
        level is required) is REJECTED with ValueError — never silently mapped
        to OFF or MEDIUM.
        """
        if isinstance(fan_level, bool):
            return self.p_fan_w if fan_level else 0.0
        if isinstance(fan_level, int) and fan_level in (0, 1, 2):
            return round(self.p_fan_w * self.fan_duty_fractions[fan_level], 4)
        raise ValueError(
            f"fan_level must be an int 0..2 (or a legacy bool), got {fan_level!r}")

    def envelope(self, shop_id: int, fan_level, led_on: bool) -> tuple:
        """E1: [P_lo, P_hi] for the commanded state.

        `fan_level` accepts an executable PWM level 0..2 (duty-scaled fan
        power) or a legacy bool (full-nameplate fan power, unchanged numbers).
        """
        lo, hi = self.node_band(shop_id)
        add = self.fan_power_w(fan_level) + (self.p_led_w if led_on else 0.0)
        return (lo + add, hi + add)

    # ------------------------------------------------------------------
    @classmethod
    def usl_reference(cls) -> "SmartLogicConfig":
        """PDF documentation configuration (dt=5 s, kappa=185 mV/A).

        U_ACS uses the PDF's shipped default 0.30 W (Table 10-4 derived value;
        the E4 formula band with kappa=185 is 0.27-0.41 W). Used to reproduce
        USL Table 9-1/9-2 numbers exactly in tests.
        """
        c = cls(
            decision_tick_s=5.0,
            acs712_sensitivity_v_per_a=0.185,
            u_acs_override_w=0.30,
        )
        return c

    @classmethod
    def integrated_default(cls) -> "SmartLogicConfig":
        """Owner-bound configuration for the integrated project.

        dt follows the verified 20 s firmware telemetry cadence (NodeConfig.h
        TX_INTERVAL_MS); the ACS712 variant is the installed ACS712-20A unit
        (100 mV/A nominal; 2026-10-22 hardware correction — supersedes the
        earlier 30 A binding). Set WSN_SM_TICK_S to override dt (5/10/20 s must
        stay testable per §6.4). WSN_SM_ACS_SENS may override the sensitivity
        for PDF-reproduction runs ONLY; the active hardware default is 0.100.
        """
        return cls(
            decision_tick_s=_env_float("WSN_SM_TICK_S", 20.0),
            acs712_sensitivity_v_per_a=_env_float("WSN_SM_ACS_SENS", 0.100),
            dispatch_mode=_env_str("WSN_SM_MODE", "recommendation_only"),
            fan_physically_verified=os.environ.get("WSN_SM_FAN_VERIFIED", "0") == "1",
            manual_override_ttl_s=_env_float("WSN_SM_MANUAL_OVERRIDE_TTL_S", 60.0),
            mq_burn_in_h=_env_float("WSN_SM_MQ_BURN_IN_H", 24.0),
            mq_warmup_s=_env_float("WSN_SM_MQ_WARMUP_S", 3600.0),
        )

    # ------------------------------------------------------------------
    def provenance_snapshot(self) -> dict:
        """For decision records: the values that governed this tick."""
        d = self.derived
        return {
            "decision_tick_s": self.decision_tick_s,
            "u_acs_w": round(d["u_acs_w"], 4),
            "u_acs_source": d["u_acs_source"],
            "u_est_std_w": (self.b_std[1] - self.b_std[0]) / 2,
            "u_est_mq_w": (self.b_mq[1] - self.b_mq[0]) / 2,
            "u_tot_std_w": round((self.b_std[1] - self.b_std[0]) / 2 + d["u_acs_w"], 4),
            "u_tot_mq_w": round((self.b_mq[1] - self.b_mq[0]) / 2 + d["u_acs_w"], 4),
            "n_env": d["n_env"], "n_sust": d["n_sust"],
            "mask_ticks": d["mask_ticks"], "dwell_ticks": d["dwell_ticks"],
            "acs712_sensitivity_v_per_a": self.acs712_sensitivity_v_per_a,
            "dispatch_mode": self.dispatch_mode,
            "control_mode": self.control_mode,
            "v_bus_v": self.v_bus_v,
            "e_usable_wh": self.e_usable_wh,
        }
