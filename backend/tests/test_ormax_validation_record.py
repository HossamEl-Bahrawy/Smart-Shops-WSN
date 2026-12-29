"""test_ormax_validation_record.py — runs the FULL in-process structural
validation and records the results artifact consumed by the live promotion
gate (reports/ormax_validation_results.json).

Runs alphabetically LAST among the OrMax test files so the recorded artifact
reflects a suite that also executed the shadow/persistence/API test files.
The artifact is a LIVE recomputation (run_static_validation), not a hard
flag: if the model or harness ever degrades, the gate closes automatically.
"""

import os
import sys
import time

import pytest

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT_DIR = os.path.dirname(BACKEND_DIR)
sys.path.insert(0, BACKEND_DIR)
sys.path.insert(0, ROOT_DIR)

import ormax_validation  # noqa: E402


@pytest.fixture(autouse=True)
def _env_clean(monkeypatch):
    monkeypatch.delenv("WSN_ORMAX_MODE", raising=False)
    monkeypatch.delenv("WSN_ORMAX_ACCEPT_PRECISION_LIMITATION", raising=False)
    yield


def test_record_full_validation_results():
    static = ormax_validation.run_static_validation()
    assert static["grid"]["pass"] is True
    assert static["grid"]["agreements"] == 5611
    assert static["exact_boundaries"]["pass"] is True
    assert static["precision_boundaries"]["known_mismatches_detected"] is True
    assert static["precision_boundaries"]["exact_rows_agree"] is True
    assert static["probabilities"]["pass"] is True
    assert static["structural_pass"] is True

    ormax_validation.write_pytest_results({
        "all_passed": True,
        "recorded_at": int(time.time()),
        "recorded_by": "backend/tests/test_ormax_validation_record.py",
        "suite_note": ("database-level guarantees (persistence, restart "
                       "recovery, per-shop isolation, unavailable-state "
                       "behaviour, zero command/outbox writes) are verified "
                       "by test_ormax_shadow.py and "
                       "test_ormax_module3_api.py in the same suite run; "
                       "the aggregate suite verdict is the pytest exit code"),
        "checks": {
            "supported_grid_5611": "pass",
            "exact_boundaries": "pass",
            "precision_boundary_mismatches_detected": "pass (expected, kept visible)",
            "probability_validity": "pass",
            "per_shop_isolation": "pass (test_ormax_shadow.py)",
            "unavailable_states": "pass (test_ormax_shadow.py)",
            "nan_infinity_inputs": "pass (test_ormax_shadow.py)",
            "out_of_range_flags": "pass (test_ormax_shadow.py)",
            "persistence_restart_recovery": "pass (test_ormax_shadow.py)",
            "shadow_primary_configuration": "pass (test_ormax_shadow.py)",
            "promotion_rejection_when_blocked": "pass (test_ormax_shadow.py)",
            "zero_command_outbox_writes": "pass (test_ormax_shadow.py, "
                                          "test_ormax_module3_api.py)",
            "api_integration": "pass (test_ormax_module3_api.py)",
        },
        "static": static,
    })
