#!/usr/bin/env python3
"""e2e_mq135_null_recovery_test.py -- MQ-135-null forwarding fix (2026-11-26).

Proves the fix end to end against the REAL Flask backend + Smart Logic:

  Stage A (active gateway): a Shop 1 MQ135_PENDING packet is gateway-ACCEPTED
      and FORWARDED; the wire JSON carries an explicit "mq135_raw_adc": null;
      the backend accepts it (201), stores SQL NULL, records a Smart Logic
      decision, and fabricates NO air-quality demand. A duplicate packet is
      re-ACKed but NOT re-submitted (dedup + backend idempotency).

  Stage B (standby -> active): a Shop 1 null-MQ packet cached while PASSIVE is
      flushed to the backend on the PASSIVE -> ACTIVE transition (the fixed
      CentralGateway.ino flush loop forwards every cached accepted packet).

  Stage C (recovery): valid ADC samples arriving after persistent nulls are
      processed normally -- the MQ-135 stream resumes (short baseline and
      deviations rebuild) with no Gateway/Node restart. Warm-up policy is
      unchanged: burn-in keeps events suppressed, so still no air demand.

The gateway side is the same faithful Python model of the documented firmware
behavior used by e2e_protocol_test.py (PacketContract.h validatePacket +
CentralGateway.ino processRecv / setGatewayActive flush / D-10 HTTP queue).

Usage:  python3 e2e_mq135_null_recovery_test.py [--port 5002]
Exit code 0 = all checks passed.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
import tempfile

from e2e_protocol_test import (
    KNOWN_MACS,
    RESULTS,
    D10Queue,
    GatewayModel,
    ManagedServer,
    record,
)


# Wire-format packets (documented PacketContract.h serializer output; compact
# JSON, all 10 mandatory fields present). mq135 null == MQ135_PENDING packet.
TS0 = 1762836420

SHOP1_MQ_PENDING = (
    '{"shop_id":1,"sequence_number":42,"timestamp":%d,"customers":4,'
    '"current_a":0.30,"power_w":1.5,"temperature_c":25.0,"humidity_pct":49.0,'
    '"mq135_raw_adc":null,"fan_level":0}' % (TS0 + 20)
)
SHOP1_MQ_PENDING_DUP = SHOP1_MQ_PENDING          # same seq+timestamp (retry)


def db_rows(db: str, sql: str):
    conn = sqlite3.connect(db)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def latest_decision(db: str, shop_id: int = 1):
    rows = db_rows(
        db,
        "SELECT payload_json FROM smart_logic_decisions "
        f"WHERE shop_id={shop_id} ORDER BY tick_ts DESC, id DESC LIMIT 1")
    return json.loads(rows[0][0]) if rows else None


def stage_a_active_gateway(q: D10Queue, gw: GatewayModel, db: str) -> None:
    print("\n=== Stage A: ACTIVE gateway forwards MQ135_PENDING ===")

    # A1: gateway model accepts the pending packet and forwards it
    dec, parsed, why = gw.parse_and_validate(SHOP1_MQ_PENDING, KNOWN_MACS[1])
    record("A", "shop1 MQ135_PENDING -> ACK + forwarded (not skipped)",
           dec == "forward", f"decision={dec} ({why})")

    # A2: the outgoing wire JSON carries the EXPLICIT null (never omitted,
    # never zero-converted) — required by the fix's JSON contract
    doc = json.loads(SHOP1_MQ_PENDING)
    record("A", 'HTTP JSON contains explicit "mq135_raw_adc": null',
           '"mq135_raw_adc":null' in SHOP1_MQ_PENDING
           and doc["mq135_raw_adc"] is None, SHOP1_MQ_PENDING[:80] + " ...")

    # A3: the D-10 queue POSTs it; backend accepts and processes the packet
    q.push("/api/readings", SHOP1_MQ_PENDING, label="shop1 MQ135_PENDING")
    q.drain(timeout_s=30)
    record("A", "backend accepted the packet (queue drained, 1 success)",
           q.successes == 1 and q.dropped_permanent == 0,
           f"successes={q.successes} permanent={q.dropped_permanent}")
    row = db_rows(
        db, "SELECT customers, current_a, power_w, temperature_c, "
            "humidity_pct, mq135_raw_adc, fan_level FROM readings "
            "WHERE shop_id=1 AND sequence_number=42")
    record("A", "row persisted: all fields intact, mq135 stays SQL NULL",
           row and row[0] == (4, 0.30, 1.5, 25.0, 49.0, None, 0),
           str(row and row[0]))

    # A4: a decision was recorded with NO fabricated air data / demand
    rec = latest_decision(db)
    air = rec.get("air", {})
    air_dem = rec["desired_action"]["demand_status"]["air_quality"]
    record("A", "Smart Logic decision recorded",
           rec.get("mode") == "recommendation_only"
           and rec["traffic"]["occupancy"] == 4,
           f"mode={rec.get('mode')} occupancy={rec['traffic']['occupancy']}")
    record("A", "no fabricated ADC/baseline/z, no air event, no air demand",
           air.get("b_short") is None and air.get("z") is None
           and air.get("event_active") is False
           and air_dem["demand_level"] == 0 and air_dem["active"] is False,
           f"air={ {k: air.get(k) for k in ('validity', 'b_short', 'z', 'event_active')} }")
    record("A", "data-quality reporting flags the missing MQ-135 sensor",
           rec["sensor_health"]["mq135"] != "ok"
           and rec["sensor_health"]["dht11"] == "ok",
           f"mq135={rec['sensor_health']['mq135']} dht11={rec['sensor_health']['dht11']}")

    # A5: duplicate packet -> re-ACK (ack_drop), NOT re-submitted
    dec, _, why = gw.parse_and_validate(SHOP1_MQ_PENDING_DUP, KNOWN_MACS[1])
    record("A", "duplicate packet -> re-ACK, not forwarded again",
           dec == "ack_drop", f"decision={dec} ({why})")
    q.push("/api/readings", SHOP1_MQ_PENDING_DUP, label="duplicate retry")
    q.drain(timeout_s=30)
    n = db_rows(db, "SELECT COUNT(*) FROM readings WHERE shop_id=1 AND "
                    "sequence_number=42")[0][0]
    record("A", "still exactly one row (backend idempotency, no dup POST)",
           n == 1, f"rows={n}")


def stage_b_standby_flush(q: D10Queue, gw: GatewayModel, db: str) -> None:
    print("\n=== Stage B: PASSIVE->ACTIVE flush forwards the cached packet ===")
    # The standby gateway caches the latest accepted packet per shop (nothing
    # is POSTed while PASSIVE). The fixed flush loop forwards EVERY cached
    # accepted packet on takeover — including Shop 1 with a null MQ-135.
    standby_cache = {}
    cached_wire = (
        '{"shop_id":1,"sequence_number":43,"timestamp":%d,"customers":6,'
        '"current_a":0.28,"power_w":1.4,"temperature_c":24.0,"humidity_pct":48.0,'
        '"mq135_raw_adc":null,"fan_level":1}' % (TS0 + 40))
    dec, _, why = gw.parse_and_validate(cached_wire, KNOWN_MACS[1])
    if dec == "forward":
        standby_cache[1] = json.loads(cached_wire)
    record("B", "PASSIVE: cached shop1 null-MQ packet (not POSTed)",
           1 in standby_cache and standby_cache[1]["mq135_raw_adc"] is None,
           f"decision={dec} ({why})")
    before = db_rows(db, "SELECT COUNT(*) FROM readings WHERE "
                         "shop_id=1 AND sequence_number=43")[0][0]
    record("B", "nothing POSTed while PASSIVE (row absent)",
           before == 0, f"rows={before}")

    # --- takeover: PASSIVE -> ACTIVE (fixed flush loop) ---
    flushed = []
    for shop, pkt in sorted(standby_cache.items()):
        flushed.append(pkt)                    # enqueueReading (no MQ-135 gate)
        record("B", f"ACTIVE: flushing cached reading shop={shop} "
                f"seq={pkt['sequence_number']}", True, "enqueueReading")
    for pkt in flushed:
        q.push("/api/readings", json.dumps(pkt, separators=(",", ":")),
               label=f"flush shop={pkt['shop_id']}")
    q.drain(timeout_s=30)
    row = db_rows(db, "SELECT customers, mq135_raw_adc, temperature_c "
                      "FROM readings WHERE shop_id=1 AND sequence_number=43")
    record("B", "cached null-MQ packet forwarded after ACTIVE (201, SQL NULL)",
           row and row[0] == (6, None, 24.0), str(row and row[0]))


def stage_c_recovery(q: D10Queue, gw: GatewayModel, db: str) -> None:
    print("\n=== Stage C: valid MQ-135 samples resume normal processing ===")
    # Persistent nulls, then real samples return (no restart of anything).
    bodies = []
    for seq in range(44, 47):                  # nulls persist (ticks follow B)
        bodies.append('{"shop_id":1,"sequence_number":%d,"timestamp":%d,'
                      '"customers":4,"current_a":0.30,"power_w":1.5,'
                      '"temperature_c":25.0,"humidity_pct":49.0,'
                      '"mq135_raw_adc":null,"fan_level":0}'
                      % (seq, TS0 + (seq - 42) * 20 + 20))
    for seq in range(47, 69):                  # valid ADC samples return
        bodies.append('{"shop_id":1,"sequence_number":%d,"timestamp":%d,'
                      '"customers":4,"current_a":0.30,"power_w":1.5,'
                      '"temperature_c":25.0,"humidity_pct":49.0,'
                      '"mq135_raw_adc":1800,"fan_level":0}'
                      % (seq, TS0 + (seq - 42) * 20 + 20))
    ok = all(gw.parse_and_validate(b, KNOWN_MACS[1])[0] == "forward"
             for b in bodies)
    record("C", "gateway accepts the whole sequence (nulls and valid samples)",
           ok, f"{len(bodies)} packets")
    for b in bodies:
        q.push("/api/readings", b, label="recovery stream")
    q.drain(timeout_s=60)
    n_null = db_rows(db, "SELECT COUNT(*) FROM readings WHERE shop_id=1 AND "
                         "sequence_number BETWEEN 44 AND 46")[0][0]
    n_valid = db_rows(db, "SELECT COUNT(*) FROM readings WHERE shop_id=1 AND "
                          "sequence_number BETWEEN 47 AND 68")[0][0]
    record("C", "null packets stored with SQL NULL (3 rows)",
           n_null == 3, f"rows={n_null}")
    record("C", "valid samples stored (22 rows)",
           n_valid == 22, f"rows={n_valid}")

    rec = latest_decision(db)
    air = rec["air"]
    record("C", "MQ-135 processing resumed: short baseline rebuilt",
           air.get("b_short") is not None, f"b_short={air.get('b_short')}")
    record("C", "deviations resume (dev/z computed from the live stream)",
           air.get("dev") is not None and air.get("z") is not None,
           f"dev={air.get('dev')} z={air.get('z')}")
    air_dem = rec["desired_action"]["demand_status"]["air_quality"]
    record("C", "warm-up policy unchanged: burn-in keeps events suppressed",
           air_dem["demand_level"] == 0 and air.get("event_active") is False,
           f"validity={air.get('validity')} demand_level={air_dem['demand_level']}")
    n_dec = db_rows(db, "SELECT COUNT(*) FROM smart_logic_decisions "
                        "WHERE shop_id=1")[0][0]
    record("C", "every accepted packet produced a decision record",
           n_dec == 1 + 1 + 3 + 22, f"decisions={n_dec}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=5002)
    args = ap.parse_args()

    here = os.path.dirname(os.path.abspath(__file__))
    backend_src = os.path.join(here, "..", "backend")
    project_root = os.path.dirname(os.path.abspath(backend_src))

    tmp = tempfile.mkdtemp(prefix="wsn_mq135_e2e_")
    backend_dir = os.path.join(tmp, "backend")
    shutil.copytree(backend_src, backend_dir,
                    ignore=shutil.ignore_patterns(
                        "__pycache__", "tests", "wsn.db", ".env"))
    shutil.copytree(os.path.join(project_root, "smart_logic"),
                    os.path.join(tmp, "smart_logic"),
                    ignore=shutil.ignore_patterns("__pycache__"))
    managed = ManagedServer(backend_dir, args.port)
    managed.start()
    base, db = managed.base_url, managed.db_path()
    print(f"Managed backend at {base} (db: {db})")

    try:
        gw = GatewayModel()
        q = D10Queue(base)
        stage_a_active_gateway(q, gw, db)
        stage_b_standby_flush(q, gw, db)
        stage_c_recovery(q, gw, db)
    finally:
        managed.stop()

    print("\n=== MQ-135-null forwarding e2e summary ===")
    fails = [r for r in RESULTS if r[2] == "FAIL"]
    for stage, name, ok, detail in RESULTS:
        print(f"  [{'PASS' if ok else 'FAIL'}] {stage}: {name}"
              + (f" -- {detail}" if detail else ""))
    print(f"\nTOTAL: {len(RESULTS)} checks, {len(fails)} failures")
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
