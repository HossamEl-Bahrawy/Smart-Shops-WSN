#!/usr/bin/env python3
"""
verify_packet_size.py
=====================
Standalone check that the canonical packet, serialized as compact JSON, fits
within the 250-byte ESP-NOW payload budget. This mirrors the firmware's
`serializePacketToJson()` output in ShopNode/PacketContract.h.

Smart Logic integration (2026-10-21): the contract gains two OPTIONAL fields,
`people_in_total` / `people_out_total` (cumulative confirmed IR counters,
MASTER §6.3). The check now covers both the legacy 10-field v1 contract and
the 12-field v2 contract, including the uint32 worst case (4294967295) for
the counters.

The serialized form is identical to the ArduinoJson output because:
  - field names are ASCII,
  - field order is insertion order (Python 3.7+ dicts and ArduinoJson's
    JsonObject both preserve insertion order),
  - separators are (",", ":") with no whitespace,
  - nulls are emitted as the JSON literal `null`,
  - floats are emitted with default repr (ArduinoJson uses the same default
    precision; small differences may exist in the last decimal but not in
    byte count to within a few bytes).

Run:
    python3 scripts/verify_packet_size.py
"""

import json
import sys

ESPNOW_PAYLOAD_LIMIT_BYTES = 250

# Legacy v1 field order (Hesham v2.0 section 5.1)
FIELDS_IN_ORDER = [
    "shop_id",
    "sequence_number",
    "timestamp",
    "customers",
    "current_a",
    "power_w",
    "temperature_c",
    "humidity_pct",
    "mq135_raw_adc",
    "fan_level",
]

# v2 additive counters (Smart Logic §6.3) — appended, so legacy parsers that
# key by name are unaffected and ArduinoJson insertion order matches.
COUNTER_FIELDS = ["people_in_total", "people_out_total"]
ACS_DIAGNOSTIC_FIELD = "r"  # rounded raw ADC average (0..4095), optional on legacy nodes


def build_packet(shop_id, with_mq135, with_fan, with_power, with_temp_hum,
                 with_counters=True, counters=None):
    p = {
        "shop_id": shop_id,
        "sequence_number": 42,
        "timestamp": 1762836420,
        "customers": 3,
        "current_a": 1.234 if True else None,
        "power_w": 14.808 if with_power else None,
        "temperature_c": 24.6 if with_temp_hum else None,
        "humidity_pct": 51.2 if with_temp_hum else None,
        "mq135_raw_adc": 1823 if with_mq135 else None,
        "fan_level": 0 if with_fan else None,
    }
    if with_counters:
        cin, cout = counters or (7, 2)
        p["people_in_total"] = cin
        p["people_out_total"] = cout
    # Re-order to canonical order (Python dicts since 3.7 preserve insertion)
    ordered = {k: p[k] for k in FIELDS_IN_ORDER}
    for k in COUNTER_FIELDS:
        if k in p:
            ordered[k] = p[k]
    # New ShopNode firmware adds this one-byte-key field so the Gateway can
    # diagnose ACS712 from the same telemetry frame (no extra ESP-NOW send).
    ordered[ACS_DIAGNOSTIC_FIELD] = 4095
    return ordered


def serialize_compact(packet: dict) -> bytes:
    return json.dumps(packet, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def main():
    scenarios = [
        ("v2 Shop 1, all sensors, no fan (worst-case size)", 1, True,  False, True, True, (7, 2)),
        ("v2 Shop 1, all sensors + fan wired",               1, True,  True,  True, True, (7, 2)),
        ("v2 Shop 2, MQ-135 null, no fan",                   2, False, False, True, True, (7, 2)),
        ("v2 Shop 3, MQ-135 null, no fan",                   3, False, False, True, True, (7, 2)),
        ("v2 Shop 2, all-null nullable fields",              2, False, False, False, False, (7, 2)),
        ("v2 Shop 1, uint32 WORST-CASE counters",            1, True,  True,  True, True, (4294967295, 4294967295)),
        ("v1 legacy Shop 1 (no counters, old firmware)",     1, True,  False, True, True, None),
    ]

    print(f"ESP-NOW payload limit: {ESPNOW_PAYLOAD_LIMIT_BYTES} bytes\n")
    all_ok = True
    for label, sid, mq, fan, power, th, counters in scenarios:
        with_counters = counters is not None
        p = build_packet(sid, mq, fan, power, th,
                         with_counters=with_counters, counters=counters)
        b = serialize_compact(p)
        size = len(b)
        pct = 100.0 * size / ESPNOW_PAYLOAD_LIMIT_BYTES
        status = "OK" if size <= ESPNOW_PAYLOAD_LIMIT_BYTES else "OVER LIMIT"
        if size > ESPNOW_PAYLOAD_LIMIT_BYTES:
            all_ok = False
        print(f"  {label}")
        print(f"    -> {size} bytes ({pct:.1f}% of budget)  [{status}]")
        print(f"    -> {b.decode('utf-8')}")
        print()

    if all_ok:
        print("RESULT: ALL SCENARIOS WITHIN ESP-NOW PAYLOAD BUDGET.")
        return 0
    else:
        print("RESULT: AT LEAST ONE SCENARIO EXCEEDS THE ESP-NOW PAYLOAD BUDGET.")
        return 1


if __name__ == "__main__":
    sys.exit(main())
