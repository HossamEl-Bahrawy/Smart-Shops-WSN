"""hw_power.py — Module 3: Hardware-Aware Power & Energy Intelligence (no AI).

Extends the EXISTING Smart Logic electrical path (current.py conditioning,
power.py SCPE/residuals/EWMA, budget.py energy, z1_channel.py robust stats,
spec_config.py registry) with per-shop HARDWARE awareness. It is NOT a second
power engine: every verdict below is computed from the same conditioned
current the engine already produced (CurrentState median), on the same tick,
inside the same record.

Actual hardware mapping (owner-supplied, approximate RATINGS — not measured
operating currents):
    Shop 1: Small fan (max ≈ 0.15 A) + MQ-135
    Shop 2: Large fan (max ≈ 0.23 A)
    Shop 3: Small fan (max ≈ 0.15 A)
Fan levels remain exactly 0/1/2 (OFF/MEDIUM/HIGH). Level 3 does not exist.

Measurement scope (ACS712 wiring) is NOT software-verifiable: it is an
explicit configuration WSN_ACS712_SCOPE = total_shop (default) | fan_branch,
provenance 'unverified_config_default'. The scope changes how baselines are
interpreted — it never changes the firmware, packets or commands.

Calibration (NO AI, robust statistics only):
  * Stable samples per (shop, commanded level) are collected while no fan
    transition happened within TRANSITION_MASK_S and the current is valid.
  * Per level: Median + MAD over a bounded window (CAL_WINDOW samples);
    CALIBRATED requires CAL_MIN_SAMPLES, otherwise NOT CALIBRATED.
  * For total-shop scope the level-0 median IS the shop baseline (ESP32,
    sensors, LEDs, MQ-135 where installed); the expected current for level L
    is reported decomposed as baseline + fan increment (= median_L) with a
    Median ± k·max(MAD, MAD_FLOOR) band. For fan-branch scope the shop
    baseline is NOT added (fan-only model).
  * PWM duty is NEVER converted into current; MEDIUM is never assumed to be
    half of HIGH. Unmeasured levels stay NOT CALIBRATED.

Electrical verdicts (hardware-aware, hysteresis + warm-up + masking):
    OK | HIGH_CURRENT_ANOMALY | LOW_CURRENT_ANOMALY |
    UNEXPECTED_CURRENT_WHILE_OFF | POSSIBLE_FAN_EXECUTION_MISMATCH |
    INSUFFICIENT_CALIBRATION (status, never an alarm) |
    INVALID_CURRENT_READING | NO_DATA | STALE_ELECTRICAL_VIEW (view ageing)
  Verdicts require SUSTAINED_N consecutive confirming samples (persistence)
  and clear after CLEAR_N consecutive clean samples (hysteresis). Transitions
  (commanded level change within TRANSITION_MASK_S), invalid data and the
  calibration warm-up never raise alarms.
  An anomaly reports abnormal ELECTRICAL behaviour; it never claims a
  specific component has failed (existing fusion/D-rules keep that role).

Energy (measured, no AI):
  * P = V_BUS × I with the documented V_BUS binding (existing power.py
    behaviour). MEASURED = current; power = CALCULATED from measured current
    and the ASSUMED node bus; expected power from a calibrated profile is
    ESTIMATED; rating-based bounds are SPECIFICATION values. All four stay
    labelled and separate.
  * Measured energy integrates with ACTUAL timestamps and the EXISTING gap
    rule (cfg.energy_gap_limit_s): gaps are skipped (counted, never
    extrapolated), duplicate/non-monotonic timestamps are ignored (no double
    counting). The accumulator lives in engine state (restart recovery via
    the standard snapshot path) — the same discipline as budget.py.
  * The existing battery energy budget (budget.py) and gateway estimates are
    untouched; Module 3 adds measured per-shop consumption with provenance.

Module 3 NEVER issues commands, NEVER modifies fan recommendations (baseline
or OrMax) and contains no learning of any kind.
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass, field

# ---------------------------------------------------------------------------
# Hardware registry (ratings, owner-supplied; NOT measured currents)
# ---------------------------------------------------------------------------
FAN_PROFILES = {
    "small": {"label": "Small fan", "i_max_a": 0.15, "shops": (1, 3)},
    "large": {"label": "Large fan", "i_max_a": 0.23, "shops": (2,)},
}

SHOP_HARDWARE = {
    1: {"fan_type": "small", "i_max_a": 0.15, "mq135": True},
    2: {"fan_type": "large", "i_max_a": 0.23, "mq135": False},
    3: {"fan_type": "small", "i_max_a": 0.15, "mq135": False},
}

FAN_WORDS = {0: "OFF", 1: "MEDIUM", 2: "HIGH"}


def shop_hardware(shop_id: int) -> dict:
    hw = SHOP_HARDWARE.get(int(shop_id))
    if hw is None:
        return {"fan_type": "unknown", "i_max_a": None, "mq135": False,
                "known": False}
    out = dict(hw)
    out["known"] = True
    out["fan_label"] = FAN_PROFILES[hw["fan_type"]]["label"]
    out["rating_provenance"] = "hardware_rating_approximate_not_measured"
    return out


def measurement_scope() -> dict:
    """ACS712 wiring scope — explicit operator configuration, unverified by
    software. 'total_shop' (default): level-0 calibration IS the shop
    baseline. 'fan_branch': fan-only model, no shop baseline added."""
    scope = (os.environ.get("WSN_ACS712_SCOPE") or "total_shop"
             ).strip().lower()
    if scope not in ("total_shop", "fan_branch"):
        scope = "total_shop"
    return {
        "value": scope,
        "provenance": "unverified_config_default"
        if os.environ.get("WSN_ACS712_SCOPE") in (None, "")
        else "operator_configured_unverified",
        "note": "ACS712 wiring (full shop load vs fan branch) must be "
                "verified on hardware; see HARDWARE_LIMITATIONS.md",
    }


# ---------------------------------------------------------------------------
# Calibration policy constants (registered values, never learned)
# ---------------------------------------------------------------------------
CAL_WINDOW = 240          # bounded samples kept per level
CAL_MIN_SAMPLES = 30      # required stable samples before CALIBRATED
CAL_MAD_FLOOR_A = 0.010   # A, sensor-noise belt (ACS712-20A noise-derived)
CAL_K = 3.5               # Median ± k*max(MAD, floor) band (Z1-consistent)
OFF_MARGIN_A = 0.045      # A, extra margin for the OFF-state ceiling
TRANSITION_MASK_S = 15.0  # matches T_MASK_S (USL E11): no verdicts right
                          # after a commanded level change
STALE_ELECTRICAL_S = 300.0  # no valid current within this -> stale view
WARMUP_SAMPLES = 20       # global warm-up before any verdict may fire
ANOMALY_KINDS = (
    "HIGH_CURRENT_ANOMALY",
    "LOW_CURRENT_ANOMALY",
    "UNEXPECTED_CURRENT_WHILE_OFF",
    "POSSIBLE_FAN_EXECUTION_MISMATCH",
)


@dataclass
class HWPowerState:
    """Per-shop Module 3 state (persisted via the standard engine snapshot)."""
    # level -> {"values": [...]} bounded stable-sample lists
    calib: dict = field(default_factory=dict)
    # measured-energy accumulator (engine-state discipline, budget.py-style)
    energy_wh: float = 0.0
    energy_last_ts: float | None = None
    energy_seconds: float = 0.0
    energy_gaps_skipped: int = 0
    energy_samples: int = 0
    # verdict persistence/hysteresis counters per anomaly kind
    confirm_n: dict = field(default_factory=dict)
    clear_n: dict = field(default_factory=dict)
    active: dict = field(default_factory=dict)
    active_since: dict = field(default_factory=dict)
    # transition masking
    last_commanded_level: int | None = None
    last_level_change_ts: float | None = None
    # view freshness
    last_valid_current_ts: float | None = None
    n_valid_total: int = 0


# ---------------------------------------------------------------------------
# Robust statistics (median / MAD — no AI)
# ---------------------------------------------------------------------------
def _median(xs):
    s = sorted(xs)
    n = len(s)
    if n == 0:
        return None
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2.0


def _mad(xs, med=None):
    if not xs:
        return None
    m = med if med is not None else _median(xs)
    return _median([abs(x - m) for x in xs])


def level_stats(state: HWPowerState, level: int) -> dict | None:
    entry = state.calib.get(level)
    if not entry or not entry.get("values"):
        return None
    xs = entry["values"]
    med = _median(xs)
    return {"median_a": med, "mad_a": _mad(xs, med), "n": len(xs),
            "status": "CALIBRATED" if len(xs) >= CAL_MIN_SAMPLES
            else "NOT_CALIBRATED"}


# ---------------------------------------------------------------------------
# Tick
# ---------------------------------------------------------------------------
def tick(state: HWPowerState, *, shop_id: int, current_a, cur_valid: bool,
         commanded_level, now: float, cfg) -> dict:
    """One hardware-aware electrical evaluation per accepted reading.

    `commanded_level` is the engine's tracked executable level 0..2 (or 0
    when unknown — the same convention the SCPE envelope already uses).
    Returns the record's `hw_power` section (plain dict, provenance-labelled).
    """
    hw = shop_hardware(shop_id)
    scope = measurement_scope()
    level = int(commanded_level) if commanded_level in (0, 1, 2) else 0

    # ---- finiteness gate (NaN/Infinity never enter any window) ------------
    # Mirrors the existing hygiene rule: an invalid sample is excluded
    # everywhere, regardless of the upstream validity flag.
    non_finite_input = False
    if cur_valid and current_a is not None:
        try:
            cur_finite = math.isfinite(float(current_a))
        except (TypeError, ValueError, OverflowError):
            cur_finite = False
        if not cur_finite:
            cur_valid = False
            non_finite_input = True
            current_a = None

    # ---- transition detection (masking input) -----------------------------
    if state.last_commanded_level is not None and level != state.last_commanded_level:
        state.last_level_change_ts = now
    state.last_commanded_level = level
    masked = (state.last_level_change_ts is not None
              and (now - state.last_level_change_ts) < TRANSITION_MASK_S)

    # ---- energy integration FIRST (valid samples only, honest gap rule) ---
    integrated_wh = 0.0
    gap_skipped = False
    p_meas_w = None
    if cur_valid and current_a is not None:
        p_meas_w = cfg.v_bus_v * float(current_a)   # CALCULATED from measured I
        if state.energy_last_ts is None:
            state.energy_last_ts = now               # declared init: no blind dt
        else:
            dt = now - state.energy_last_ts
            if dt <= 0:
                gap_skipped = True                   # duplicate timestamp
            elif dt > cfg.energy_gap_limit_s:
                state.energy_gaps_skipped += 1
                gap_skipped = True                   # telemetry gap: no integration
            else:
                integrated_wh = p_meas_w * (dt / 3600.0)
                state.energy_wh += integrated_wh
                state.energy_seconds += dt
                state.energy_samples += 1
            state.energy_last_ts = now

    # ---- calibration sampling (stable windows only) ------------------------
    if cur_valid and current_a is not None and not masked:
        entry = state.calib.setdefault(level, {"values": []})
        entry["values"].append(float(current_a))
        if len(entry["values"]) > CAL_WINDOW:
            entry["values"].pop(0)
    if cur_valid:
        state.last_valid_current_ts = now
        state.n_valid_total += 1

    # ---- expected current (calibrated profile only) ------------------------
    stats = {lv: level_stats(state, lv) for lv in (0, 1, 2)}
    baseline = stats[0]
    lvl = stats[level]
    view_stale = (state.last_valid_current_ts is None
                  or (now - state.last_valid_current_ts) > STALE_ELECTRICAL_S)

    expected = None
    if lvl is not None and lvl["status"] == "CALIBRATED":
        band = CAL_K * max(lvl["mad_a"] or 0.0, CAL_MAD_FLOOR_A)
        expected = {
            "median_a": round(lvl["median_a"], 4),
            "range_a": [round(lvl["median_a"] - band, 4),
                        round(lvl["median_a"] + band, 4)],
            "n": lvl["n"], "mad_a": round(lvl["mad_a"] or 0.0, 4),
        }
        if scope["value"] == "total_shop" and baseline is not None \
                and baseline["status"] == "CALIBRATED":
            expected["shop_baseline_median_a"] = round(
                baseline["median_a"], 4)
            expected["fan_increment_a"] = round(
                lvl["median_a"] - baseline["median_a"], 4)
            expected["decomposition"] = ("shop baseline (fan OFF, incl. "
                                         "MQ-135 where installed) + fan "
                                         "increment — both measured, never "
                                         "derived from PWM duty")

    # ---- verdicts ----------------------------------------------------------
    verdict = "OK"
    reasons: list = []
    i_ref = None
    if not cur_valid or current_a is None:
        verdict = ("INVALID_CURRENT_READING"
                   if (current_a is not None or non_finite_input)
                   else "NO_DATA")
        reasons.append("no valid current sample this tick; conditioning "
                       "windows untouched (existing hygiene)")
    elif view_stale:
        verdict = "STALE_ELECTRICAL_VIEW"
        reasons.append(f"no valid current for > {STALE_ELECTRICAL_S:.0f} s")
    elif state.n_valid_total < WARMUP_SAMPLES:
        verdict = "OK"
        reasons.append(f"calibration warm-up ({state.n_valid_total}/"
                       f"{WARMUP_SAMPLES} valid samples); verdicts withheld")
    elif masked:
        verdict = "OK"
        reasons.append("fan transition within mask window; verdicts "
                       "withheld (anti-false-alarm)")
    elif lvl is None or lvl["status"] != "CALIBRATED":
        verdict = "INSUFFICIENT_CALIBRATION"
        reasons.append(f"level {level} ({FAN_WORDS[level]}) profile has "
                       f"{(lvl or {}).get('n', 0)}/{CAL_MIN_SAMPLES} stable "
                       "samples; no expected range exists yet")
    else:
        i_ref = lvl["median_a"]
        band = CAL_K * max(lvl["mad_a"] or 0.0, CAL_MAD_FLOOR_A)
        hi = lvl["median_a"] + band
        lo = lvl["median_a"] - band
        if level == 0:
            off_hi = ((baseline["median_a"] if baseline and
                       baseline["status"] == "CALIBRATED"
                       else lvl["median_a"]) + band + OFF_MARGIN_A)
            if float(current_a) > off_hi:
                reasons.append(f"current {current_a:.4f} A > OFF ceiling "
                               f"{off_hi:.4f} A")
                _confirm(state, "UNEXPECTED_CURRENT_WHILE_OFF", now, cfg)
                _clear(state, "HIGH_CURRENT_ANOMALY", now)
                _clear(state, "LOW_CURRENT_ANOMALY", now)
                _clear(state, "POSSIBLE_FAN_EXECUTION_MISMATCH", now)
            else:
                for kind in ANOMALY_KINDS:
                    _clear(state, kind, now)
        else:
            if float(current_a) > hi:
                reasons.append(f"current {current_a:.4f} A > expected high "
                               f"{hi:.4f} A (level {FAN_WORDS[level]})")
                _confirm(state, "HIGH_CURRENT_ANOMALY", now, cfg)
                _clear(state, "LOW_CURRENT_ANOMALY", now)
                _clear(state, "POSSIBLE_FAN_EXECUTION_MISMATCH", now)
                _clear(state, "UNEXPECTED_CURRENT_WHILE_OFF", now)
            elif float(current_a) < lo:
                reasons.append(f"current {current_a:.4f} A < expected low "
                               f"{lo:.4f} A (level {FAN_WORDS[level]})")
                _confirm(state, "LOW_CURRENT_ANOMALY", now, cfg)
                _clear(state, "HIGH_CURRENT_ANOMALY", now)
                _clear(state, "UNEXPECTED_CURRENT_WHILE_OFF", now)
                # steady-state mismatch: commanded level > 0 but the current
                # sits inside the fan-OFF baseline band
                if baseline is not None and baseline["status"] == "CALIBRATED":
                    b_band = CAL_K * max(baseline["mad_a"] or 0.0,
                                         CAL_MAD_FLOOR_A)
                    if abs(float(current_a) - baseline["median_a"]) <= b_band:
                        reasons.append(
                            "commanded level > 0 but current matches the "
                            "fan-OFF baseline band (steady state) — "
                            "possible fan execution mismatch")
                        _confirm(state, "POSSIBLE_FAN_EXECUTION_MISMATCH",
                                 now, cfg)
                    else:
                        _clear(state, "POSSIBLE_FAN_EXECUTION_MISMATCH", now)
                else:
                    _clear(state, "POSSIBLE_FAN_EXECUTION_MISMATCH", now)
            else:
                for kind in ANOMALY_KINDS:
                    _clear(state, kind, now)

    active_kind, active_since = _active_verdict(state)
    active_kinds = [k for k in ANOMALY_KINDS if state.active.get(k)]
    if active_kind:
        verdict = active_kind
        if not reasons:
            reasons.append("sustained anomaly persists (persistence/"
                           "hysteresis active)")

    # ---- provenance-labelled power/energy view ------------------------------
    avg_power_w = (round(state.energy_wh / (state.energy_seconds / 3600.0), 4)
                   if state.energy_seconds > 0 else None)
    energy_view = {
        "measured_wh": round(state.energy_wh, 5),
        "measured_kwh": round(state.energy_wh / 1000.0, 6),
        "integrated_this_tick_wh": round(integrated_wh, 6),
        "gap_skipped_this_tick": gap_skipped,
        "gaps_skipped_total": state.energy_gaps_skipped,
        "integrated_samples": state.energy_samples,
        "integrated_seconds": round(state.energy_seconds, 3),
        "avg_power_w": avg_power_w,
        "avg_power_provenance": ("calculated: measured Wh over integrated "
                                 "time (gaps excluded)"
                                 if avg_power_w is not None else None),
        "provenance": "measured_current_integrated_actual_timestamps",
        "note": "P = V_BUS x I is CALCULATED from MEASURED current with the "
                "ASSUMED 5 V node bus; the fan supply voltage is unverified "
                "(see HARDWARE_LIMITATIONS.md)",
    }

    return {
        "shop_hardware": hw,
        "measurement_scope": scope,
        "calibration": {
            "levels": {FAN_WORDS[lv]: (stats[lv] and {
                "median_a": round(stats[lv]["median_a"], 4),
                "mad_a": round(stats[lv]["mad_a"] or 0.0, 4),
                "n": stats[lv]["n"],
                "status": stats[lv]["status"],
            }) for lv in (0, 1, 2)},
            "min_samples": CAL_MIN_SAMPLES,
            "window": CAL_WINDOW,
            "mad_floor_a": CAL_MAD_FLOOR_A,
            "band_k": CAL_K,
            "warmup": {"n": state.n_valid_total, "required": WARMUP_SAMPLES},
        },
        "expected_current": expected,
        "measured_current": ({"value_a": round(float(current_a), 4),
                              "reference": "raw_sample_of_this_tick"}
                             if cur_valid and current_a is not None else
                             {"value_a": None,
                              "reason": "invalid_or_missing_current"}),
        "verdict": {
            "kind": verdict,
            "anomaly": verdict in ANOMALY_KINDS,
            "reasons": reasons,
            "masked": masked,
            "active_kinds": active_kinds,
            "active_since": active_since,
            "persistence": {"confirm_required": _sustained_n(cfg),
                            "clear_required": 3},
        },
        "energy": energy_view,
        "power": {
            "instantaneous_w": (round(p_meas_w, 4)
                                if p_meas_w is not None else None),
            "provenance": ("calculated_measured_current_assumed_5v_bus"
                           if p_meas_w is not None else "unavailable"),
        },
        "spec_limits": {
            "i_max_a": hw.get("i_max_a"),
            "provenance": hw.get("rating_provenance",
                                 "hardware_rating_approximate_not_measured"),
            "note": "rating bound, never used as an operating current",
        },
        "no_ai": True,
        "never_issues_commands": True,
    }


# ---------------------------------------------------------------------------
# Verdict persistence/hysteresis helpers
# ---------------------------------------------------------------------------
def _sustained_n(cfg) -> int:
    # reuse the engine's sustained-excess conversion when available, with a
    # Module-3 specific override env (documented, never learned)
    try:
        n = int(os.environ.get("WSN_HW_SUSTAINED_N",
                               str(int(cfg.derived.get("n_sust", 2)) or 2)))
    except (ValueError, TypeError, AttributeError):
        n = 2
    return max(1, n)


def _confirm(state: HWPowerState, kind, now: float, cfg):
    """Advance the confirmation counter; open the anomaly after the
    sustained threshold (persistence). Opening records the timestamp."""
    state.confirm_n[kind] = state.confirm_n.get(kind, 0) + 1
    if state.confirm_n[kind] >= _sustained_n(cfg):
        if not state.active.get(kind):
            state.active[kind] = True
            state.active_since[kind] = now
        state.clear_n[kind] = 0


def _clear(state: HWPowerState, kind, now: float):
    """Clean tick for `kind`: reset confirmation; close an active anomaly
    only after CLEAR_N consecutive clean ticks (hysteresis)."""
    state.confirm_n[kind] = 0
    if state.active.get(kind):
        state.clear_n[kind] = state.clear_n.get(kind, 0) + 1
        if state.clear_n[kind] >= 3:      # CLEAR_N: 3 clean ticks
            state.active[kind] = False
            state.clear_n[kind] = 0
            state.active_since.pop(kind, None)


def _active_verdict(state: HWPowerState):
    """The reported verdict — most specific first: an execution mismatch
    (commanded level > 0, OFF-band draw) is more informative than the plain
    low-current anomaly it usually accompanies."""
    order = ("POSSIBLE_FAN_EXECUTION_MISMATCH",
             "UNEXPECTED_CURRENT_WHILE_OFF",
             "HIGH_CURRENT_ANOMALY",
             "LOW_CURRENT_ANOMALY")
    for kind in order:
        if state.active.get(kind):
            return kind, state.active_since.get(kind)
    return None, None
