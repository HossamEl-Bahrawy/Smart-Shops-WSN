"""Shared payload builders for the backend test suite — mirrors EXACTLY what
the gateway firmware serializes (compact JSON, all 10 fields present, nulls
for missing sensors).

Moved OUT of conftest.py (2026-10-22) under a UNIQUE module name: when both
backend/tests and smart_logic/tests run in ONE pytest invocation, the plain
name `conftest` is bound to whichever tests/conftest.py pytest imports first,
so `from conftest import reading_body` silently resolved to the WRONG package
and broke collection. A unique module name makes both suites runnable together
and separately.
"""

import time as _time

BASE_EPOCH = 1762836420  # matches contract examples (fixed, deterministic)


def reading_body(**overrides):
    """A valid Shop 1 reading, contract §4 example shape.

    customers defaults to 0 (occupancy-neutral): since the 2026-11-26
    occupancy policy the current-customer count drives fan demand, so tests
    that exercise occupancy set it explicitly; the field itself stays present
    exactly as the gateway firmware serializes it."""
    body = {
        "shop_id": 1,
        "sequence_number": 42,
        "timestamp": BASE_EPOCH,
        "customers": 0,
        "current_a": 1.234,
        "power_w": 14.808,
        "temperature_c": 24.6,
        "humidity_pct": 51.2,
        "mq135_raw_adc": 1823,
        "fan_level": None,
    }
    body.update(overrides)
    return body


def shop2_all_null_body(**overrides):
    """Shop 2 packet, clock unsynced, DHT22 failed (contract §4 example 2)."""
    body = {
        "shop_id": 2,
        "sequence_number": 7,
        "timestamp": 0,
        "customers": 0,
        "current_a": 0.512,
        "power_w": None,
        "temperature_c": None,
        "humidity_pct": None,
        "mq135_raw_adc": None,
        "fan_level": None,
    }
    body.update(overrides)
    return body


def status_body(**overrides):
    body = {
        "shop_id": 1,
        "status": "ONLINE",
        "event_at": BASE_EPOCH,
    }
    body.update(overrides)
    return body


def epoch_now():
    return int(_time.time())
