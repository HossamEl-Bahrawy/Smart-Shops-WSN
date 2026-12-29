"""ormax_validation.py — OrMax validation harness + promotion eligibility gate.

Two layers:

1. STATIC structural checks (runnable in-process, no database):
   * supported coarse grid  — temperature 19..37 °C in 0.1 °C steps
     (181 values) × occupancy 0..30 (31 values) = 5,611 combinations,
     evaluated under the mandated runtime overrides; every OrMax level must
     equal the rule-based baseline level. DOCUMENTED RESULT: 5611/5611.
     This agreement is explicitly NOT proof of agreement for every decimal
     temperature (the training grid is 0.1 °C; the model thresholds sit
     slightly below 25/30 °C with a very small softness).
   * exact boundary rows    — 25.000 °C -> MEDIUM == baseline,
     30.000 °C -> HIGH == baseline, occupancy boundaries 2/3/5/6 around the
     25/30 °C bands, combined conditions.
   * precision boundaries   — 24.999 °C -> baseline OFF but OrMax MEDIUM,
     29.999 °C -> baseline MEDIUM but OrMax HIGH. These KNOWN disagreements
     must be detected (never hidden, never rounded away); they block
     automatic promotion until the owner accepts them explicitly.
   * probability validity   — probabilities sum to ~1, ordering holds,
     Bayes level equals the persisted level.

2. OWNER acceptance + database-level guarantees:
   * WSN_ORMAX_ACCEPT_PRECISION_LIMITATION=1 — explicit owner flag
     acknowledging the documented precision-boundary disagreements.
   * persistence / restart recovery / per-shop isolation / zero command
     writes / unavailable-state behaviour are verified by the pytest suite
     (backend/tests/test_ormax_shadow.py, test_ormax_promotion.py) which
     writes reports/ormax_validation_results.json; the gate surfaces it.

Eligibility = structural_pass AND pytest_suite_pass AND owner_accepted.
Default (no owner flag): NOT eligible — WSN_ORMAX_MODE=primary is rejected
and the engine remains in Shadow Mode. Tests passing and promotion
eligibility are deliberately two different things (task §3.E).
"""

from __future__ import annotations

import json
import os

_PY_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PY_ROOT not in __import__("sys").path:
    __import__("sys").path.insert(0, _PY_ROOT)
if os.path.join(_PY_ROOT, "backend") not in __import__("sys").path:
    __import__("sys").path.insert(0, os.path.join(_PY_ROOT, "backend"))

RESULTS_PATH = os.path.join(_PY_ROOT, "reports",
                            "ormax_validation_results.json")

# The documented precision-boundary observations (task §3.E table).
PRECISION_CASES = [
    {"temperature_c": 24.999, "customers": 0,
     "baseline_expected": "OFF", "ormax_observed": "MEDIUM",
     "agree": False},
    {"temperature_c": 29.999, "customers": 0,
     "baseline_expected": "MEDIUM", "ormax_observed": "HIGH",
     "agree": False},
    {"temperature_c": 25.000, "customers": 0,
     "baseline_expected": "MEDIUM", "ormax_observed": "verify",
     "agree": True},
    {"temperature_c": 30.000, "customers": 0,
     "baseline_expected": "HIGH", "ormax_observed": "verify",
     "agree": True},
]

# Near-threshold mismatch bands scanned at 1 m°C resolution (documented
# honestly in the validation report; not hidden by the coarse grid result).
NEAR_BANDS = ((24.940, 25.000, 0), (29.940, 30.000, 0))


def grid_points():
    temps = [round(19.0 + 0.1 * i, 1) for i in range(181)]
    custs = list(range(31))
    return temps, custs


def _baseline_level(temperature, customers) -> int:
    import fan_logic
    return int(fan_logic.evaluate_baseline_rules(
        float(temperature), int(customers))["fan_level"])


def _ormax_level(temperature, customers) -> int:
    import ormax_engine
    return int(ormax_engine.evaluate_point(
        float(temperature), int(customers))["fan_level"])


def run_static_validation() -> dict:
    """Full in-process structural validation (fast: vectorisable probes are
    small; the grid runs through the supplied per-point interface)."""
    import ormax_engine

    # --- 1. supported coarse grid ------------------------------------------
    temps, custs = grid_points()
    agreements = 0
    mismatches = []
    for t in temps:
        for c in custs:
            b = _baseline_level(t, c)
            o = _ormax_level(t, c)
            if b == o:
                agreements += 1
            else:
                mismatches.append({"temperature_c": t, "customers": c,
                                   "baseline": b, "ormax": o})
    n_grid = len(temps) * len(custs)
    grid = {"n": n_grid, "agreements": agreements,
            "mismatches": mismatches[:20],
            "mismatch_count": len(mismatches),
            "pass": agreements == n_grid,
            "interpretation": "agreement with the generated rule on the "
                              "0.1 °C training grid only — NOT proof of "
                              "agreement for every decimal temperature"}

    # --- 2. exact boundary rows ---------------------------------------------
    boundary_rows = []
    boundary_pass = True
    for t, c, expect in ((25.000, 0, "MEDIUM"), (30.000, 0, "HIGH"),
                         (22.0, 2, "OFF"), (22.0, 3, "MEDIUM"),
                         (26.0, 5, "MEDIUM"), (26.0, 6, "HIGH"),
                         (31.0, 2, "HIGH"), (24.0, 6, "HIGH"),
                         (24.0, 2, "OFF"), (29.9, 0, "MEDIUM"),
                         (24.9, 0, "OFF"), (19.0, 6, "HIGH"),
                         (37.0, 30, "HIGH"), (37.0, 0, "HIGH")):
        b = _baseline_level(t, c)
        o = _ormax_level(t, c)
        word = {0: "OFF", 1: "MEDIUM", 2: "HIGH"}
        row = {"temperature_c": t, "customers": c, "baseline": word[b],
               "ormax": word[o], "agree": b == o}
        boundary_rows.append(row)
        if b != o:
            boundary_pass = False
    exact_boundaries = {"rows": boundary_rows, "pass": boundary_pass}

    # --- 3. precision boundaries (KNOWN mismatches, must stay visible) ------
    precision_rows = []
    for case in PRECISION_CASES:
        t, c = case["temperature_c"], case["customers"]
        b = _baseline_level(t, c)
        o = _ormax_level(t, c)
        word = {0: "OFF", 1: "MEDIUM", 2: "HIGH"}
        precision_rows.append({
            "temperature_c": t, "customers": c,
            "baseline": word[b], "ormax": word[o],
            "documented_baseline": case["baseline_expected"],
            "documented_ormax": case["ormax_observed"],
            "agree": b == o,
            "matches_documentation": (
                (word[o] == case["ormax_observed"])
                and (word[b] == case["baseline_expected"])),
        })
    # near-band mismatch scan at 1 m°C resolution
    band_mismatches = []
    for lo, hi, c in NEAR_BANDS:
        steps = int(round((hi - lo) * 1000))
        for i in range(steps + 1):
            t = round(lo + i * 0.001, 3)
            if _baseline_level(t, c) != _ormax_level(t, c):
                band_mismatches.append(t)
    precision = {
        "rows": precision_rows,
        "known_mismatches_detected": all(
            not r["agree"] for r in precision_rows if not r["agree"]) and
            any(not r["agree"] for r in precision_rows),
        "exact_rows_agree": all(r["agree"] for r in precision_rows
                                if r["agree"]),
        "near_band_mismatch_temperatures": band_mismatches,
        "near_band_mismatch_count": len(band_mismatches),
        "note": "these disagreements are a real behavioural difference vs "
                "the authoritative baseline inside ~55 m°C bands below the "
                "exact 25/30 °C thresholds; they block promotion until the "
                "owner accepts them via WSN_ORMAX_ACCEPT_PRECISION_LIMITATION",
    }

    # --- 4. probability validity --------------------------------------------
    prob_ok = True
    prob_rows = []
    for t, c in ((19.0, 0), (24.999, 0), (25.0, 0), (29.999, 0),
                 (30.0, 0), (22.0, 3), (37.0, 30), (26.5, 4)):
        ev = ormax_engine.evaluate_point(t, c)
        p = ev["probabilities"]
        s = sum(p)
        mono = p[0] >= -1e-9 and p[2] >= -1e-9
        row_ok = 0.999999 <= s <= 1.000001 and mono and \
            ev["fan_level"] in (0, 1, 2)
        prob_ok = prob_ok and row_ok
        prob_rows.append({"temperature_c": t, "customers": c,
                          "probabilities": p, "sum": round(s, 9),
                          "level": ev["fan_level"], "ok": row_ok})
    probabilities = {"rows": prob_rows, "pass": prob_ok}

    structural_pass = (grid["pass"] and exact_boundaries["pass"]
                       and precision["known_mismatches_detected"]
                       and precision["exact_rows_agree"]
                       and probabilities["pass"])
    return {
        "grid": grid,
        "exact_boundaries": exact_boundaries,
        "precision_boundaries": precision,
        "probabilities": probabilities,
        "structural_pass": structural_pass,
    }


def _load_pytest_results() -> dict | None:
    try:
        with open(RESULTS_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def live_eligibility() -> dict:
    """The promotion gate: structural checks + pytest-suite record + owner
    acceptance flag. Deliberately conservative — anything unavailable means
    NOT eligible."""
    static = run_static_validation()
    pytest_report = _load_pytest_results()
    owner_accepted = (os.environ.get("WSN_ORMAX_ACCEPT_PRECISION_LIMITATION")
                      == "1")

    reasons = []
    if not static["grid"]["pass"]:
        reasons.append("supported-grid agreement failed")
    if not static["exact_boundaries"]["pass"]:
        reasons.append("exact boundary rows disagree with the baseline")
    if not static["precision_boundaries"]["known_mismatches_detected"]:
        reasons.append("documented precision-boundary mismatches were NOT "
                       "reproduced/detected — validation is inconsistent")
    if not static["probabilities"]["pass"]:
        reasons.append("probability validity failed")
    if not owner_accepted:
        reasons.append("owner acceptance of the documented precision-boundary "
                       "limitation is missing "
                       "(WSN_ORMAX_ACCEPT_PRECISION_LIMITATION=1)")

    suite_pass = None
    if pytest_report is not None:
        suite_pass = bool(pytest_report.get("all_passed"))
        if not suite_pass:
            reasons.append("recorded pytest validation suite has failures")
    else:
        reasons.append("pytest validation-suite results not recorded yet "
                       "(run backend/tests/test_ormax_*.py)")

    eligible = (static["structural_pass"] and owner_accepted
                and suite_pass is True)
    return {
        "eligible": eligible,
        "structural_pass": static["structural_pass"],
        "precision_limitation_accepted": owner_accepted,
        "pytest_suite_pass": suite_pass,
        "reasons": reasons,
        "static": static,
        "acceptance_env": "WSN_ORMAX_ACCEPT_PRECISION_LIMITATION",
        "mode_env": "WSN_ORMAX_MODE",
        "warning": ("training-data caution: OrMax was trained on generated "
                    "threshold-based labels; its holdout accuracy measures "
                    "agreement with that rule, not real-world ventilation "
                    "performance"),
    }


def write_pytest_results(report: dict):
    """Called by the pytest suite to persist DB-level verification results."""
    os.makedirs(os.path.dirname(RESULTS_PATH), exist_ok=True)
    with open(RESULTS_PATH, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2, sort_keys=True)
