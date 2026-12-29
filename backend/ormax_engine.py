"""ormax_engine.py — OrMax Shadow Inference Engine (staged adoption, 2026-12-04).

STAGED ORMAX ADOPTION (task contract):
  Stage 1 — INTEGRATION   : the pre-trained OrMax artifact
        (ormax_fan/artifacts/model.json, sha256-verified, NEVER modified) is
        loaded by the SUPPLIED inference implementation
        (ormax_fan/predict.py + ormax_fan/ormax/) as an independent inference
        engine next to the existing Rule-Based Module B baseline.
  Stage 2 — SHADOW        : every accepted reading is evaluated by BOTH the
        baseline (fan_logic.evaluate_baseline_rules) and OrMax using EXACTLY
        the same validated inputs (fan_logic._extract_inputs — the existing
        validation pipeline; Module A occupancy is never bypassed). Both
        results persist independently; agreement/mismatch is recorded.
        OrMax NEVER changes the authoritative recommendation, NEVER enqueues
        a command, NEVER writes the command outbox and NEVER touches
        shop_fan_state while in shadow mode.
  Stage 3 — PROMOTION     : an explicit owner configuration
        (WSN_ORMAX_MODE=primary) is honoured ONLY when the validation gate
        reports the model eligible (ormax_validation.live_eligibility). If
        any mandatory boundary test fails — in particular the known
        precision-boundary disagreements documented in
        ORMAX_VALIDATION_REPORT.md — promotion is REJECTED and the engine
        remains in shadow mode with the rejection reason recorded.

Runtime overrides (task contract; the artifact's shipped control block is
overridden at RUNTIME ONLY — model.json itself is never rewritten):
    lam = 0.0            no switching cost, no deadband, no hysteresis
    alpha = 1.0          no smoothing
    min_dwell = 0        no minimum dwell
    noise_sd = [0.0,0.0] no sensor-noise marginalisation during the baseline
                         comparison (exactly the validated point values)
With these overrides the SwitchingController decision is MEMORYLESS and
equals the cold-start Bayes rule  level = #{k : q_k > co/(co+cu)},  so the
baseline comparison is never polluted by hidden state.

One independent controller instance per shop (per database): no cross-shop
state can leak. The controller is reset after input-unavailable periods
(monograph deployment note; with the mandated overrides the decision is
memoryless anyway — the reset is defensive hygiene).

Inputs follow the Module B contract EXACTLY:
  temperature = the packet's temperature_c gated by the engine's DHT11 health
  customers   = the engine-VALIDATED current occupancy (ok / held)
Missing / invalid / stale inputs never reach the model: an explicit
UNAVAILABLE / STALE row is persisted with the reason — no fabricated value,
no misleading OrMax prediction. The baseline system's own behaviour is not
affected in any way.

Execution mode is ALWAYS inference-only: this module has no command path at
all (no outbox write, no control_service call, no shop_fan_state write).
Issuing real commands remains the EXISTING Smart Logic command lifecycle
gated by WSN_SM_MODE — a completely separate configuration.
"""

from __future__ import annotations

import hashlib
import math
import json
import os
import sqlite3
import sys
import threading
import time

# ---------------------------------------------------------------------------
# OrMax runtime package bootstrap (supplied inference implementation)
# ---------------------------------------------------------------------------
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_ORMAX_PKG = os.path.join(_PROJECT_ROOT, "ormax_fan")
if _ORMAX_PKG not in sys.path:
    sys.path.insert(0, _ORMAX_PKG)

ALGO_VERSION = "ormax_shadow-1.0.0"

MODEL_PATH = os.path.join(_ORMAX_PKG, "artifacts", "model.json")

# Mandated runtime overrides (task §3.C). These are the ONLY permitted
# deviations from the artifact control block and they REMOVE behaviour
# (switching cost / smoothing / dwell / noise marginalisation) rather than
# adding any.
RUNTIME_OVERRIDES = {
    "lam": 0.0,
    "alpha": 1.0,
    "min_dwell": 0,
    "noise_sd": [0.0, 0.0],
}

SHOPS = (1, 2, 3)

DATA_SOURCE = "REAL"     # ingestion path only; DEMO is browser-local

# Input freshness policy mirrors fan_logic (documented)
STALE_AFTER_S = 300.0


def _sha256_short(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()[:16]


def model_version() -> str:
    """Content hash of the exact artifact (first 16 hex chars) + format."""
    return f"ormax-fan/1:{_sha256_short(MODEL_PATH)}"


# ---------------------------------------------------------------------------
# Mode configuration + promotion gate
# ---------------------------------------------------------------------------
def requested_mode() -> str:
    """WSN_ORMAX_MODE: 'shadow' (default) or 'primary'. Anything else is
    interpreted as shadow (fail-safe)."""
    v = (os.environ.get("WSN_ORMAX_MODE") or "shadow").strip().lower()
    return v if v in ("shadow", "primary") else "shadow"


class _GateCache:
    ttl_s = 60.0
    result: dict | None = None
    at: float = 0.0
    lock = threading.Lock()


def promotion_gate(refresh: bool = False) -> dict:
    """Live promotion eligibility (cached 60 s; refresh=True forces re-run).

    The gate runs the STATIC structural checks (supported grid, exact
    boundaries, precision-boundary detection, probability validity) in-process
    against the loaded artifact. The database-level guarantees (persistence,
    restart recovery, zero command writes) are verified by the pytest suite
    and recorded in reports/ormax_validation_results.json; the gate reads that
    artifact when present.
    """
    with _GateCache.lock:
        now = time.time()
        if (not refresh and _GateCache.result is not None
                and now - _GateCache.at < _GateCache.ttl_s):
            return _GateCache.result
        from ormax_validation import live_eligibility
        _GateCache.result = live_eligibility()
        _GateCache.at = now
        return _GateCache.result


def effective_mode() -> dict:
    """Resolve the EFFECTIVE mode honouring the promotion gate.

    Returns a dict persisted with every evaluation:
      requested         — WSN_ORMAX_MODE value
      effective         — 'shadow' | 'primary' (primary only when eligible)
      granted           — bool
      reason            — human-readable gate decision
      eligibility       — full gate report
    """
    req = requested_mode()
    gate = promotion_gate()
    if req == "primary" and gate.get("eligible"):
        return {"requested": "primary", "effective": "primary",
                "granted": True,
                "reason": ("promotion gate satisfied: validation suite "
                           "passed and the owner accepted the documented "
                           "precision-boundary limitation"),
                "eligibility": gate}
    if req == "primary":
        reason = "; ".join(gate.get("reasons") or ["gate not satisfied"])
        return {"requested": "primary", "effective": "shadow",
                "granted": False,
                "reason": f"PROMOTION REJECTED — remains in Shadow Mode: "
                          f"{reason}",
                "eligibility": gate}
    return {"requested": "shadow", "effective": "shadow", "granted": False,
            "reason": "shadow is the default mode (Stage 2); the rule-based "
                      "baseline recommendation remains authoritative",
            "eligibility": gate}


def invalidate_gate_cache():
    with _GateCache.lock:
        _GateCache.result = None
        _GateCache.at = 0.0


# ---------------------------------------------------------------------------
# Controller pool — one independent instance per (database, shop)
# ---------------------------------------------------------------------------
_controllers: dict[tuple, object] = {}
_controllers_lock = threading.Lock()
_artifact_cache: dict | None = None


def _artifact() -> dict:
    global _artifact_cache
    if _artifact_cache is None:
        with open(MODEL_PATH, "r", encoding="utf-8") as f:
            art = json.load(f)
        if art.get("format") != "ormax-fan/1":
            raise ValueError("unsupported OrMax model format")
        _artifact_cache = art
    return _artifact_cache


def controller_for(db_path: str, shop_id: int):
    """Per-shop FanController with the mandated runtime overrides.

    The controller decision is memoryless under these overrides, but the
    instance-per-shop contract is kept verbatim (task §3.C) and resets are
    still applied after unavailable periods."""
    key = (db_path, int(shop_id))
    with _controllers_lock:
        ctl = _controllers.get(key)
        if ctl is None:
            from predict import FanController
            ctl = FanController(MODEL_PATH, **RUNTIME_OVERRIDES)
            _controllers[key] = ctl
        return ctl


def reset_controller(db_path: str, shop_id: int):
    """Monograph deployment note: reset the controller after long input gaps.
    With lam=0/alpha=1/min_dwell=0 the decision is memoryless; the reset is
    defensive hygiene, never observable in the persisted level."""
    try:
        controller_for(db_path, shop_id).reset()
    except Exception:
        pass


def reset_cache(db_path: str | None = None):
    with _controllers_lock:
        if db_path is None:
            _controllers.clear()
        else:
            for key in [k for k in _controllers if k[0] == db_path]:
                _controllers.pop(key, None)


def invalidate_shop(shop_id: int, db_path: str | None = None):
    """Caller-side hook after a rolled-back savepoint: drop this shop's
    controller so no uncommitted state is ever treated as committed."""
    if db_path:
        reset_controller(db_path, shop_id)


# ---------------------------------------------------------------------------
# Pure evaluation (no persistence) — used by tests and the validation harness
# ---------------------------------------------------------------------------
def _mechanisms(temperature: float, customers: int) -> dict:
    """Per-input mechanism tails S_jk = sigmoid((z - theta_jk)/s_j) from the
    loaded model (original input units; no input rounding)."""
    ctl = controller_for(":memory-eval:", 1)
    theta, s, _eps = ctl.model.thresholds()
    import numpy as np

    def tails(x, j):
        u = (float(x) - theta[j]) / s[j]
        return [float(v) for v in 1.0 / (1.0 + np.exp(-np.clip(u, -60, 60)))]

    return {"temperature": tails(temperature, 0),
            "customers": tails(customers, 1)}


def evaluate_point(temperature: float, customers: int) -> dict:
    """Evaluate ONE validated (temperature, customers) point through the
    supplied inference implementation. No persistence, no state."""
    ctl = controller_for(":memory-eval:", 1)
    ctl.reset()                       # cold-start semantics (memoryless anyway)
    step = ctl.step(float(temperature), int(customers))
    mech = _mechanisms(temperature, customers)
    q = step["probabilities"]         # [P(OFF), P(MEDIUM), P(HIGH)]
    level = int(step["fan_level"])
    near = any(abs((1.0 - sum(q[:k + 1])) - 0.5) <= 0.05 for k in (1, 2))
    explanation = (
        "OrMax noisy-MAX: level = max(temperature demand, occupancy demand). "
        f"temperature mechanism tails P(>=MEDIUM)={mech['temperature'][0]:.6f}, "
        f"P(>=HIGH)={mech['temperature'][1]:.6f}; occupancy mechanism tails "
        f"P(>=MEDIUM)={mech['customers'][0]:.6f}, P(>=HIGH)={mech['customers'][1]:.6f}. "
        f"Combined tail q(MEDIUM)={q[1]:.6f}, q(HIGH)={q[2]:.6f}; Bayes level "
        f"= #{{k : q_k > 0.5}} with cu=co=1 and switching cost lambda=0 "
        f"-> level {level} ({step['level_name']})."
        + (" Decision near the 0.5 boundary: precision-sensitive input region."
           if near else ""))
    return {
        "fan_level": level,
        "pwm": int(step["pwm"]),
        "level_name": step["level_name"],
        "probabilities": [float(q[0]), float(q[1]), float(q[2])],
        "flags": list(step["flags"]),
        "explanation": explanation,
        "mechanisms": mech,
        "near_boundary": near,
        "model_version": model_version(),
        "effective_config": effective_config_view(),
    }


def effective_config_view() -> dict:
    art = _artifact()
    return {
        "format": art["format"],
        "structure": art["structure"],
        "K": art["model"]["K"],
        "channel": art["model"].get("channel", "uniform"),
        "cost_under": art["control"]["cost_under"],
        "cost_over": art["control"]["cost_over"],
        **RUNTIME_OVERRIDES,
        "model_sha256_16": _sha256_short(MODEL_PATH),
        "training_temperature_range": art["training"]["temperature_range"],
        "training_customers_range": art["training"]["customers_range"],
        "overrides_note": "runtime overrides only; model.json is unmodified",
    }


# ---------------------------------------------------------------------------
# Per-tick entry point (savepoint-isolated, same contract as fan_logic)
# ---------------------------------------------------------------------------
def process_reading(conn: sqlite3.Connection, *, db_path: str, shop_id: int,
                    data: dict, received_at: int, now_ts: float,
                    engine_record: dict | None) -> dict:
    """Evaluate OrMax for ONE accepted reading and persist the shadow result.

    Reuses fan_logic._extract_inputs — the IDENTICAL validation pipeline as
    the baseline (same temperature gating, same engine-validated occupancy
    view; Module A is never bypassed). Persists VALID and UNAVAILABLE/STALE
    outcomes alike. NEVER writes the command outbox, NEVER touches
    shop_fan_state, NEVER changes the baseline's persisted decisions.
    Runs inside the caller's SAVEPOINT; raises on infrastructure failure so
    the rollback removes partial writes.
    """
    import fan_logic

    now = float(now_ts)
    mode_info = effective_mode()
    (temperature, temp_validity, temp_age, occ, occ_validity, occ_source,
     occ_hold_reason, unavailable_reason) = fan_logic._extract_inputs(
        data, engine_record, now)

    # Non-finite defence (task §6: NaN and Infinity). The extraction passes
    # any finite-type float through; the model contract itself rejects
    # non-finite values. Rather than raising (which would fail the whole
    # savepoint), persist an explicit INVALID/UNAVAILABLE row — never a
    # fabricated prediction, never a crash of the ingestion path.
    if unavailable_reason is None and temperature is not None:
        try:
            non_finite = not math.isfinite(float(temperature))
        except (TypeError, ValueError, OverflowError):
            non_finite = True
        if non_finite:
            unavailable_reason = (f"invalid_temperature: temperature_c is "
                                  f"not a finite number ({temperature!r})")
            temperature = None
            temp_validity = "invalid"
    if unavailable_reason is None and occ is not None:
        try:
            occ_bad = (float(occ) != float(occ)
                       or math.isinf(float(occ)))
        except (TypeError, ValueError, OverflowError):
            occ_bad = True
        if occ_bad:
            unavailable_reason = ("unavailable_occupancy: validated "
                                  "occupancy is not a usable integer")
            occ = None

    device_ts = data.get("timestamp")
    tick_ts = now

    if unavailable_reason is not None:
        prediction_status = ("STALE" if "stale" in unavailable_reason
                             else "UNAVAILABLE")
        row = {
            "ormax_fan_level": None, "ormax_pwm": None,
            "prob_off": None, "prob_medium": None, "prob_high": None,
            "explanation": None,
            "out_of_range_flags": None,
            "baseline_fan_level": None, "baseline_rule": None,
            "agreement": "NOT_EVALUATED",
            "input_validity": prediction_status.lower(),
            "prediction_status": prediction_status,
            "unavailable_reason": unavailable_reason,
        }
        # Defensive hygiene: no usable input -> reset the shop controller.
        reset_controller(db_path, shop_id)
    else:
        ev = evaluate_point(temperature, occ)
        base = fan_logic.evaluate_baseline_rules(float(temperature), int(occ))
        agreement = ("AGREE" if ev["fan_level"] == base["fan_level"]
                     else "MISMATCH")
        row = {
            "ormax_fan_level": ev["fan_level"],
            "ormax_pwm": ev["pwm"],
            "prob_off": ev["probabilities"][0],
            "prob_medium": ev["probabilities"][1],
            "prob_high": ev["probabilities"][2],
            "explanation": ev["explanation"],
            "out_of_range_flags": json.dumps(ev["flags"]),
            "baseline_fan_level": base["fan_level"],
            "baseline_rule": base["rule"],
            "agreement": agreement,
            "input_validity": "valid",
            "prediction_status": "VALID",
            "unavailable_reason": None,
        }

    conn.execute("""
        INSERT INTO ormax_shadow_decisions (
            shop_id, tick_ts, created_at, source_timestamp,
            temperature_c, occupancy, input_validity, prediction_status,
            unavailable_reason, baseline_fan_level, baseline_rule,
            ormax_fan_level, ormax_pwm,
            prob_off, prob_medium, prob_high,
            explanation, model_version, effective_config_json,
            out_of_range_flags, agreement, recommendation_authority,
            execution_mode, data_source)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(shop_id, tick_ts) DO NOTHING
    """, (
        shop_id, tick_ts, int(time.time()),
        int(device_ts) if isinstance(device_ts, int) else None,
        temperature, occ,
        row["input_validity"], row["prediction_status"],
        row["unavailable_reason"],
        row["baseline_fan_level"], row["baseline_rule"],
        row["ormax_fan_level"], row["ormax_pwm"],
        row["prob_off"], row["prob_medium"], row["prob_high"],
        row["explanation"], model_version(),
        json.dumps(effective_config_view(), separators=(",", ":")),
        row["out_of_range_flags"], row["agreement"],
        ("ormax" if mode_info["effective"] == "primary" else "baseline"),
        ("PRIMARY_INFERENCE" if mode_info["effective"] == "primary"
         else "SHADOW_INFERENCE"),
        DATA_SOURCE))

    return {
        "prediction_status": row["prediction_status"],
        "ormax_fan_level": row["ormax_fan_level"],
        "ormax_pwm": row["ormax_pwm"],
        "probabilities": ([row["prob_off"], row["prob_medium"],
                           row["prob_high"]]
                          if row["prediction_status"] == "VALID" else None),
        "baseline_fan_level": row["baseline_fan_level"],
        "agreement": row["agreement"],
        "unavailable_reason": row["unavailable_reason"],
        "out_of_range_flags": (json.loads(row["out_of_range_flags"])
                               if row["out_of_range_flags"] else []),
        "recommendation_authority": (
            "ormax" if mode_info["effective"] == "primary" else "baseline"),
        "execution_mode": ("PRIMARY_INFERENCE"
                           if mode_info["effective"] == "primary"
                           else "SHADOW_INFERENCE"),
        "model_version": model_version(),
    }


# ---------------------------------------------------------------------------
# Read-side helpers (APIs)
# ---------------------------------------------------------------------------
def _connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def _row_to_decision(r) -> dict:
    return {
        "id": r["id"], "shop_id": r["shop_id"],
        "tick_ts": r["tick_ts"], "created_at": r["created_at"],
        "source_timestamp": r["source_timestamp"],
        "temperature_c": r["temperature_c"],
        "occupancy": r["occupancy"],
        "input_validity": r["input_validity"],
        "prediction_status": r["prediction_status"],
        "unavailable_reason": r["unavailable_reason"],
        "baseline_fan_level": r["baseline_fan_level"],
        "baseline_rule": r["baseline_rule"],
        "ormax_fan_level": r["ormax_fan_level"],
        "ormax_pwm": r["ormax_pwm"],
        "probabilities": {"OFF": r["prob_off"], "MEDIUM": r["prob_medium"],
                          "HIGH": r["prob_high"]},
        "explanation": r["explanation"],
        "model_version": r["model_version"],
        "effective_config": json.loads(r["effective_config_json"] or "{}"),
        "out_of_range_flags": json.loads(r["out_of_range_flags"] or "[]"),
        "agreement": r["agreement"],
        "recommendation_authority": r["recommendation_authority"],
        "execution_mode": r["execution_mode"],
        "data_source": r["data_source"],
        "ormax_word": ({0: "OFF", 1: "MEDIUM", 2: "HIGH"}.get(
            r["ormax_fan_level"]) if r["ormax_fan_level"] is not None else None),
    }


def latest_decision(db_path: str, shop_id: int):
    conn = _connect(db_path)
    try:
        r = conn.execute(
            "SELECT * FROM ormax_shadow_decisions WHERE shop_id = ? "
            "ORDER BY tick_ts DESC, id DESC LIMIT 1", (shop_id,)).fetchone()
        return _row_to_decision(r) if r else None
    finally:
        conn.close()


def get_history(db_path: str, shop_id=None, since=None, until=None,
                limit=20, offset=0, agreement=None):
    conn = _connect(db_path)
    try:
        where, args = " WHERE 1=1", []
        if shop_id is not None:
            where += " AND shop_id = ?"
            args.append(int(shop_id))
        if since is not None:
            where += " AND tick_ts >= ?"
            args.append(float(since))
        if until is not None:
            where += " AND tick_ts <= ?"
            args.append(float(until))
        if agreement is not None:
            where += " AND agreement = ?"
            args.append(str(agreement))
        total = conn.execute(
            "SELECT count(*) FROM ormax_shadow_decisions" + where,
            args).fetchone()[0]
        rows = conn.execute(
            "SELECT * FROM ormax_shadow_decisions" + where +
            " ORDER BY tick_ts DESC, id DESC LIMIT ? OFFSET ?",
            args + [int(limit), int(offset)]).fetchall()
        return [_row_to_decision(r) for r in rows], total
    finally:
        conn.close()


def agreement_summary(db_path: str, since=None, until=None) -> dict:
    conn = _connect(db_path)
    try:
        where, args = " WHERE prediction_status = 'VALID'", []
        if since is not None:
            where += " AND tick_ts >= ?"
            args.append(float(since))
        if until is not None:
            where += " AND tick_ts <= ?"
            args.append(float(until))
        rows = conn.execute(
            "SELECT agreement, count(*) AS n FROM ormax_shadow_decisions"
            + where + " GROUP BY agreement", args).fetchall()
        out = {r["agreement"]: r["n"] for r in rows}
        total = sum(out.values())
        return {
            "valid_evaluations": total,
            "agree": out.get("AGREE", 0),
            "mismatch": out.get("MISMATCH", 0),
            "not_evaluated": (conn.execute(
                "SELECT count(*) FROM ormax_shadow_decisions "
                "WHERE prediction_status != 'VALID'").fetchone()[0]),
            "agreement_rate": (round(out.get("AGREE", 0) / total, 6)
                               if total else None),
        }
    finally:
        conn.close()


def shop_view(db_path: str, shop_id: int) -> dict:
    mode_info = effective_mode()
    d = latest_decision(db_path, shop_id)
    now = time.time()
    age = (round(max(0.0, now - d["tick_ts"]), 1) if d else None)
    return {
        "shop_id": shop_id,
        "latest_decision": d,
        "decision_age_seconds": age,
        "fresh": age is not None and age <= STALE_AFTER_S,
        "mode": {k: v for k, v in mode_info.items()
                 if k != "eligibility"},
        "disclaimer": ("OrMax output is a SHADOW inference — it is NOT an "
                       "active fan command and NOT the authoritative "
                       "recommendation while in shadow mode"
                       if mode_info["effective"] == "shadow" else
                       "OrMax is the primary Dashboard recommendation "
                       "(owner-promoted); the rule-based baseline remains "
                       "persisted for audit. This is still NOT a command."),
    }


def overview(db_path: str) -> dict:
    mode_info = effective_mode()
    gate = promotion_gate()
    return {
        "generated_at": int(time.time()),
        "algorithm_version": ALGO_VERSION,
        "model_version": model_version(),
        "mode": {k: v for k, v in mode_info.items() if k != "eligibility"},
        "promotion_gate": gate,
        "config": config_view(),
        "agreement_summary": agreement_summary(db_path),
        "shops": [shop_view(db_path, sid) for sid in SHOPS],
    }


def config_view() -> dict:
    return {
        "algorithm_version": ALGO_VERSION,
        "model_version": model_version(),
        "artifact_path": "ormax_fan/artifacts/model.json",
        "artifact_modified": False,
        "effective_config": effective_config_view(),
        "mode_env": "WSN_ORMAX_MODE (shadow|primary; default shadow)",
        "acceptance_env": "WSN_ORMAX_ACCEPT_PRECISION_LIMITATION=1 "
                          "(owner acknowledgement required for eligibility)",
        "independent_controller_per_shop": True,
        "baseline_reference": {
            "module": "backend/fan_logic.py (Rule-Based Module B)",
            "config_version": fan_logic_config_version(),
        },
        "never_does": ["command outbox writes", "command enqueue",
                       "hardware actions", "shop_fan_state writes",
                       "baseline record mutation"],
    }


def fan_logic_config_version() -> str:
    import fan_logic
    return fan_logic.CONFIG_VERSION


def status_view(db_path: str) -> dict:
    """Promotion/status endpoint payload (validation + eligibility)."""
    gate = promotion_gate()
    mode_info = effective_mode()
    pytest_report = _load_pytest_results()
    return {
        "generated_at": int(time.time()),
        "mode": {k: v for k, v in mode_info.items() if k != "eligibility"},
        "promotion_gate": gate,
        "pytest_suite_results": pytest_report,
        "agreement_summary": agreement_summary(db_path),
        "notes": [
            "The supported coarse grid agrees 5611/5611 with the baseline; "
            "this is NOT proof of agreement for every decimal temperature.",
            "Known precision-boundary mismatches (e.g. 24.999 °C, 29.999 °C) "
            "remain visible in ORMAX_VALIDATION_REPORT.md.",
            "OrMax was trained on generated threshold-based labels; its "
            "100 % holdout accuracy is agreement with that rule, not proof "
            "of real-world ventilation performance.",
        ],
    }


def _load_pytest_results() -> dict | None:
    path = os.path.join(_PROJECT_ROOT, "reports",
                        "ormax_validation_results.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None
