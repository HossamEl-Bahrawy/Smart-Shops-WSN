#!/usr/bin/env python3
"""
verify_firmware_integration.py
==============================
Static firmware integration checks (Smart Logic, 2026-10-21).

The Arduino toolchain is NOT available in this environment (recorded honestly
as RQ-31 BLOCKED_BY_MISSING_EVIDENCE in reports/requirements_traceability.csv),
so compilation cannot be executed here. This script performs the deterministic
static checks that ARE possible:

  1. Both PacketContract.h copies are byte-identical.
  2. Both copies carry the additive IR counter fields (§6.3).
  3. ShopNode.ino populates the counters from IRDirectionalCounter.
  4. SensorReadings.h increments totals only for valid directional transitions;
     an exit at zero occupancy is discarded before people_out_total changes.
  5. CentralGateway buildReadingJson forwards the counters.
  6. NodeConfig.h carries the owner-bound constants (ACS712-20A -> 100 mV/A
     per the 2026-10-22 hardware correction, fixed per-shop raw ADC zero
     constants + 0.05 A deadband, NOMINAL_DC_VOLTAGE_V 5.0).
  7. The node contains no local automatic fan policy or control-mode switch.
  8. Fan level changes are command-only; IR occupancy remains telemetry.
  9. MQ-135-null forwarding fix (2026-11-26): the gateway forwards EVERY
     accepted packet (explicit "mq135_raw_adc": null in the JSON), the
     PASSIVE->ACTIVE flush forwards cached null-MQ packets, and the
     backend contract accepts Shop 1 null or 0..4095.

Run:  python3 scripts/verify_firmware_integration.py
"""

import hashlib
import re
import sys

ROOT = "."
fails = []


def check(name, cond, detail=""):
    print(f"  [{'OK' if cond else 'FAIL'}] {name}" + (f" -- {detail}" if detail and not cond else ""))
    if not cond:
        fails.append(name)


def read(p):
    with open(f"{ROOT}/{p}", encoding="utf-8") as f:
        return f.read()


def main():
    node_pc = read("ShopNode/PacketContract.h")
    gw_pc = read("CentralGateway/PacketContract.h")
    ino = read("ShopNode/ShopNode.ino")
    sensors = read("ShopNode/SensorReadings.h")
    gw_ino = read("CentralGateway/CentralGateway.ino")
    node_cfg = read("ShopNode/NodeConfig.h")
    gw_cfg = read("CentralGateway/GatewayConfig.h")

    print("1) Mirrored contract copies")
    h_a = hashlib.sha256(node_pc.encode()).hexdigest()
    h_b = hashlib.sha256(gw_pc.encode()).hexdigest()
    check("PacketContract.h byte-identical on both sides", h_a == h_b)

    print("2) Additive IR counter fields (§6.3)")
    for token in ("K_PEOPLE_IN_TOTAL", "K_PEOPLE_OUT_TOTAL",
                  "has_people_in_total", "has_people_out_total",
                  "people_in_total", "people_out_total"):
        check(f"PacketContract.h defines/uses {token}",
              token in node_pc and token in gw_pc)
    check("counters are optional in parse (containsKey guard)",
          "doc.containsKey(Field::K_PEOPLE_IN_TOTAL)" in node_pc)

    print("3) Node packet build populates counters")
    check("buildPacket sets has_people_in_total = true",
          "p.has_people_in_total  = true" in ino)
    check("buildPacket sources inTotal()",
          "p.people_in_total      = ir_counter.inTotal();" in ino)
    check("buildPacket sources outTotal()",
          "p.people_out_total     = ir_counter.outTotal();" in ino)

    print("4) Counters increment only on confirmed directional events")
    entry = re.search(r"String _complete_entry\(\) \{(.*?)\n    \}", sensors, re.S)
    exitf = re.search(r"String _complete_exit\(\) \{(.*?)\n    \}", sensors, re.S)
    check("_complete_entry increments _in_total",
          entry is not None and "_in_total++" in entry.group(1))
    exit_body = exitf.group(1) if exitf else ""
    underflow_guard = exit_body.find("if (_count <= 0)")
    out_increment = exit_body.find("_out_total++")
    valid_decrement = exit_body.find("_count--")
    check("underflow exit is discarded before cumulative out increment",
          underflow_guard >= 0 and out_increment > underflow_guard
          and valid_decrement > underflow_guard
          and exit_body.find("return F(\"DISCARD\")") < out_increment)
    check("_complete_exit increments _out_total only after a real decrement",
          out_increment >= 0 and valid_decrement >= 0
          and out_increment > valid_decrement)
    # extract the tick() body (between its opening and the next method) and
    # verify the FSM body itself never touches the cumulative counters
    tick_m = re.search(r"String tick\(uint32_t now_ms\) \{(.*?)\n    \}\n\n    int32_t count\(\)", sensors, re.S)
    tick_body = tick_m.group(1) if tick_m else sensors
    check("no counter increments inside the tick() FSM body",
          "_in_total++" not in tick_body and "_out_total++" not in tick_body)

    print("5) Gateway forwards counters")
    check("buildReadingJson forwards people_in_total",
          "doc[Field::K_PEOPLE_IN_TOTAL]" in gw_ino)
    check("buildReadingJson forwards people_out_total",
          "doc[Field::K_PEOPLE_OUT_TOTAL]" in gw_ino)

    print("6) Owner-bound constants (§6.2; ACS712-20A correction 2026-10-22)")
    check("ACS712 sensitivity 100.0 mV/A (20 A variant)",
          "ACS712_VARIANT_SENSITIVITY_MV_PER_A   100.0f" in node_cfg)
    check("no 66.0f (30 A) sensitivity remains",
          "66.0f" not in node_cfg)
    check("185 mV/A placeholder removed", "185.0f" not in node_cfg)
    check("legacy ADC-count offset constant removed",
          "ACS712_ZERO_CURRENT_OFFSET_ADC" not in node_cfg
          and "ACS712_ZERO_CURRENT_OFFSET_ADC" not in sensors
          and "ACS712_ZERO_CURRENT_OFFSET_ADC" not in ino)
    check("fixed per-shop raw ADC zero values configured",
          "#define ACS712_ZERO_RAW_ADC                 1948.4f" in node_cfg
          and "#define ACS712_ZERO_RAW_ADC                 1998.6f" in node_cfg
          and "#define ACS712_ZERO_RAW_ADC                 1918.6f" in node_cfg)
    check("no boot-time calibration gate remains",
          "ACS712_CALIBRATION_READINGS" not in node_cfg
          and "ACS712_ZERO_NOMINAL_MV" not in node_cfg
          and "calibration_valid" not in sensors)
    check("per-shop ACS712 deadband configured (Shop 3 = 0.01 A; Shops 1/2 = 0.05 A)",
          "#if SHOP_ID == 3\n  #define ACS712_DEADBAND_A                      0.01f" in node_cfg
          and "#define ACS712_DEADBAND_A                      0.05f" in node_cfg)
    check("fixed-calibration reader uses raw analogRead + ADC_11db",
          "int sample = analogRead(_pin);" in sensors
          and "analogSetPinAttenuation(_pin, ADC_11db);" in sensors)
    check("ACS712 uses absolute baseline and absolute fan-load delta addition",
          "fabsf(_last_delta_raw * amps_per_count)" in sensors
          and "fabsf((raw_avg - _fan_off_reference_raw) * amps_per_count)" in sensors
          and "current_a = base_current_a + fan_delta_current_a;" in sensors
          and "current_a = fabsf(current_a);" not in sensors)
    check("ACS712 reader receives the actually applied fan level",
          "acs712.setFanLevel(fan.appliedLevel());" in ino)
    check("Node attaches raw ADC average to the same telemetry packet",
          "p.has_acs_raw_avg = acs712.diagnostic_available();" in ino
          and "p.acs_raw_avg =" in ino
          and "K_ACS_RAW_AVG" in node_pc)
    check("no separate ACS diagnostic frame or fragile scheduler remains",
          "tickAcsDiagnosticFrame" not in ino
          and "queueAcsDiagnosticFrame" not in ino
          and "ACS_DIAG_TYPE_VALUE" not in node_pc)
    check("Shop Node uses additive absolute fan-load calculation",
          "current_a = base_current_a + fan_delta_current_a;" in sensors
          and "current_a = fabsf(current_a);" not in sensors)
    check("Gateway has no ACS712 current calculation or ACS diagnostic logger",
          "logAcsRawFromTelemetry" not in gw_ino
          and "[GW][ACS]" not in gw_ino
          and "GW_ACS_" not in gw_cfg)
    check("Node drops only optional raw field if the payload reaches the limit",
          "serializeNodePacketForTx" in ino
          and "packet.has_acs_raw_avg = false" in ino
          and "json.length() > ESPNOW_PAYLOAD_LIMIT_BYTES" in ino)
    build_json_start = gw_ino.find("String buildReadingJson(")
    build_json_end = gw_ino.find("\n}", build_json_start)
    build_json_body = gw_ino[build_json_start:build_json_end] if build_json_start >= 0 and build_json_end >= 0 else ""
    check("Gateway does not forward raw ACS diagnostic field to Flask",
          "K_ACS_RAW_AVG" not in build_json_body)
    check("NOMINAL_DC_VOLTAGE_V = 5.0f (node)", "#define NOMINAL_DC_VOLTAGE_V   5.0f" in node_cfg)
    check("NOMINAL_DC_VOLTAGE_V = 5.0f (gateway)", "#define NOMINAL_DC_VOLTAGE_V   5.0f" in gw_cfg)

    print("7) Command-only node fan control (central authority)")
    check("no local auto-policy function or counter remains",
          "applyAutoFanForPeopleCount" not in ino
          and "g_last_auto_fan_count" not in ino)
    check("no compile-time LOCAL_AUTO/CENTRAL_AUTO switch remains",
          "NODE_CONTROL_MODE" not in node_cfg
          and "NODE_CONTROL_MODE" not in ino)
    check("IR event handler does not apply a fan level",
          "applyAutoFanForPeopleCount" not in ino
          and "ir_counter.count()" in ino)
    check("fan level is applied only from received command",
          "fan.applyLevel(c.fan_level)" in ino
          and "fan.applyLevel(level)" not in ino)
    fan_driver = read("ShopNode/FanController.h")
    check("fan driver initializes OFF as a safe boot state",
          "applyLevel(0);" in fan_driver)
    check("node logs command-only fan-control mode",
          "Fan control is command-only" in ino)

    print("8) MQ-135-null forwarding fix (2026-11-26)")
    check("no per-packet backend-forwardable MQ-135 classifier remains",
          "isBackendForwardableReading" not in gw_ino)
    check("no skip-on-null Flask POST branch remains",
          "skipping Flask reading POST" not in gw_ino)
    check("RX path enqueues EVERY accepted packet (null-MQ included)",
          "enqueueReading(pkt);" in gw_ino)
    check("PASSIVE cache stores every accepted packet unconditionally",
          "g_standby_latest[shop_index] = pkt;" in gw_ino
          and "|| !g_standby_have_latest[shop_index]" not in gw_ino)
    check("ACTIVE flush forwards cached packets without an MQ-135 gate",
          "enqueueReading(g_standby_latest[i]);" in gw_ino
          and "status only, reading not forwarded" not in gw_ino)
    check("buildReadingJson emits an explicit null for absent mq135",
          "doc[Field::K_MQ135_RAW_ADC] = nullptr;" in gw_ino)
    check("PacketContract serializer emits an explicit null for absent mq135",
          "doc[Field::K_MQ135_RAW_ADC] = nullptr;" in gw_pc)
    app_py = read("backend/app.py")
    check("backend accepts Shop 1 mq135 null or 0..4095 (or-null contract)",
          "from 0 to 4095 or null" in app_py
          and "if mq135 is not None:" in app_py)
    check("backend shops 2/3 rule unchanged (null only)",
          "mq135_raw_adc must be null for Shops 2 and 3" in app_py)

    print()
    if fails:
        print(f"RESULT: {len(fails)} CHECK(S) FAILED: {fails}")
        return 1
    print("RESULT: ALL STATIC FIRMWARE INTEGRATION CHECKS PASSED.")
    print("NOTE: this does NOT replace compilation; run arduino-cli against")
    print("docs/README_Arduino_IDE.md instructions when a toolchain exists.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
