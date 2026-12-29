"""Shared helpers for the smart_logic test suite.

Moved OUT of conftest.py (2026-10-22) under a UNIQUE module name: when both
backend/tests and smart_logic/tests run in ONE pytest invocation, the plain
name `conftest` is bound to whichever tests/conftest.py pytest imports first,
so `from conftest import base_payload` silently resolved to the WRONG package
(backend/tests/conftest.py) and broke collection. A unique module name makes
both suites runnable together and separately.
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))   # project root -> import smart_logic

from smart_logic import SmartLogicConfig, SmartLogicEngine   # noqa: E402
from smart_logic.store import InMemoryStore                  # noqa: E402


@pytest.fixture()
def ref_cfg():
    """USL PDF documentation configuration (dt=5 s, U_ACS=0.30)."""
    return SmartLogicConfig.usl_reference()


@pytest.fixture()
def own_cfg():
    """Owner-bound configuration (dt=20 s, installed ACS712-20A variant =
    100 mV/A per the 2026-10-22 hardware correction, U_ACS by formula)."""
    return SmartLogicConfig.integrated_default()


def base_payload(shop_id=2, seq=1, ts=1762836420, customers=0,
                 current_a=0.28, power_w=None, temperature_c=24.0,
                 humidity_pct=45.0, mq135_raw_adc=None, fan_level=0,
                 people_in_total=None, people_out_total=None):
    if power_w is None:
        power_w = 5.0 * current_a if current_a is not None else None
    p = {"shop_id": shop_id, "sequence_number": seq, "timestamp": ts,
         "customers": customers, "current_a": current_a, "power_w": power_w,
         "temperature_c": temperature_c, "humidity_pct": humidity_pct,
         "mq135_raw_adc": mq135_raw_adc, "fan_level": fan_level}
    if people_in_total is not None:
        p["people_in_total"] = people_in_total
        p["people_out_total"] = people_out_total or 0
    return p


@pytest.fixture()
def payload_factory():
    return base_payload


@pytest.fixture()
def engine_factory():
    def make(cfg, command_callback=None, schedule=None):
        return SmartLogicEngine(cfg=cfg, store=InMemoryStore(),
                                command_callback=command_callback,
                                schedule=schedule)
    return make
