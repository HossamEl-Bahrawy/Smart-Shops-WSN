"""reading.py — L0 raw-payload parsing + physical validation (USL §8.1, Listing P2).

Schema/range/freshness/freeze/cadence gates. Nothing invalid reaches inference:
a sensor loss is an event, never normality.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field


VALID_SHOPS = (1, 2, 3)


def _finite_number(v) -> bool:
    return (
        isinstance(v, (int, float))
        and not isinstance(v, bool)
        and math.isfinite(float(v))
    )


@dataclass
class Reading:
    """Normalised, validated node report (nullable fields stay None)."""

    shop_id: int
    sequence_number: int
    timestamp: int                 # node epoch (0 = unsynchronised)
    customers: int | None
    current_a: float | None
    power_w: float | None
    temperature_c: float | None
    humidity_pct: float | None
    mq135_raw_adc: int | None
    fan_level: int | None
    people_in_total: int | None = None    # cumulative confirmed entries (additive §6.3)
    people_out_total: int | None = None   # cumulative confirmed exits (additive §6.3)
    received_at: int | None = None        # central receive time (set by engine)
    legacy_contract: bool = False         # True when IR counters absent
    schema_errors: list = field(default_factory=list)


def parse_payload(data: dict) -> tuple[Reading | None, str]:
    """Structural parse of a raw HTTP payload -> Reading. Returns (None, reason) on
    structural failure. Semantic/health checks happen in the health machine."""
    if not isinstance(data, dict):
        return None, "payload not a dict"
    required = ("shop_id", "sequence_number", "timestamp", "customers", "current_a",
                "power_w", "temperature_c", "humidity_pct", "mq135_raw_adc", "fan_level")
    for f in required:
        if f not in data:
            return None, f"missing field: {f}"
    sid = data["shop_id"]
    if not isinstance(sid, int) or isinstance(sid, bool) or sid not in VALID_SHOPS:
        return None, "shop_id invalid"
    seq = data["sequence_number"]
    if not isinstance(seq, int) or isinstance(seq, bool) or not 1 <= seq <= 65535:
        return None, "sequence_number invalid"
    ts = data["timestamp"]
    if not isinstance(ts, int) or isinstance(ts, bool) or ts < 0:
        return None, "timestamp invalid"
    r = Reading(
        shop_id=sid, sequence_number=seq, timestamp=ts,
        customers=data["customers"] if isinstance(data["customers"], int)
        and not isinstance(data["customers"], bool) and data["customers"] >= 0 else None,
        current_a=float(data["current_a"]) if _finite_number(data["current_a"]) else None,
        power_w=float(data["power_w"]) if _finite_number(data["power_w"]) else None,
        temperature_c=float(data["temperature_c"]) if _finite_number(data["temperature_c"]) else None,
        humidity_pct=float(data["humidity_pct"]) if _finite_number(data["humidity_pct"]) else None,
        mq135_raw_adc=int(data["mq135_raw_adc"])
        if isinstance(data["mq135_raw_adc"], int) and not isinstance(data["mq135_raw_adc"], bool)
        and 0 <= data["mq135_raw_adc"] <= 4095 else None,
        fan_level=int(data["fan_level"])
        if isinstance(data["fan_level"], int) and not isinstance(data["fan_level"], bool)
        and data["fan_level"] in (0, 1, 2) else None,
    )
    # additive IR counters (§6.3): optional; presence marks the v2 contract
    pit, pot = data.get("people_in_total"), data.get("people_out_total")
    if pit is not None and pot is not None:
        if (isinstance(pit, int) and not isinstance(pit, bool) and pit >= 0
                and isinstance(pot, int) and not isinstance(pot, bool) and pot >= 0):
            r.people_in_total, r.people_out_total = int(pit), int(pot)
        else:
            r.schema_errors.append("people_*_total invalid type/range")
            r.legacy_contract = True
            # keep None -> activity LIMITED (never zero-converted, C-10)
    else:
        r.legacy_contract = True
    return r, ""


def validate_physical(r: Reading, cfg) -> list[str]:
    """Range gates per datasheet/envelope (USL P2). Returns list of problem codes."""
    problems = []
    if r.temperature_c is not None and not (
            cfg.__dict__.get("_dht_lo", 0.0) <= r.temperature_c <= 50.0):
        problems.append("TEMP_OUT_OF_RANGE")
    if r.humidity_pct is not None and not (20.0 <= r.humidity_pct <= 90.0):
        problems.append("RH_OUT_OF_RANGE")
    if r.current_a is not None and not (0.0 <= r.current_a <= cfg.imax_worst_a):
        problems.append("CURRENT_OUT_OF_RANGE")       # C5 boundary (also negative sign)
    if r.shop_id == cfg.mq_shop_id:
        if r.mq135_raw_adc is None:
            problems.append("MQ135_MISSING_SHOP_MQ")  # presence rule (wire contract)
    else:
        if r.mq135_raw_adc is not None:
            problems.append("MQ135_PRESENT_NON_MQ_SHOP")
    if r.customers is None:
        problems.append("CUSTOMERS_INVALID")
    return problems
