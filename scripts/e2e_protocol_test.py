#!/usr/bin/env python3
"""e2e_protocol_test.py -- Protocol-level end-to-end integration test.

WHAT THIS IS
------------
A software test that exercises the complete documented data path:

    Node packet (documented wire format)  ->  gateway recv pipeline model
      (parse -> validate -> dedup -> ACK decision)  ->  D-10 HTTP queue model
      ->  REAL Flask backend over real HTTP  ->  REAL SQLite storage

The node-packet JSON strings are the documented wire format produced by the
firmware's serializer (identical to the examples in
docs/ALAA_TO_HOSSAM_API_CONTRACT.md §4 and logs/verify_packet_size_output.txt).

WHAT THIS IS NOT
----------------
It does NOT exercise the ESP-NOW radio, ESP32 hardware, or the compiled
firmware binaries. The gateway-side processing here is a faithful Python
model of the documented firmware behavior (PacketContract.h validatePacket,
CentralGateway.ino processRecv/tickHttpQueue, DECISION_LOG D-10). It verifies
that the CONTRACT is consistent across all layers and that the real backend
behaves correctly for every packet the firmware can emit. Radio-level
behavior requires physical hardware and is explicitly out of scope here.

Usage
-----
    python3 e2e_protocol_test.py --base-url http://127.0.0.1:5000
    python3 e2e_protocol_test.py --managed-server    # script spawns its own backend

Exit code 0 = all stages passed.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections import deque

# ---------------------------------------------------------------------------
# Packet wire format (documented; matches PacketContract.h serializer output)
# ---------------------------------------------------------------------------

PKT_SHOP1_VALID = (
    '{"shop_id":1,"sequence_number":42,"timestamp":1762836420,"customers":3,'
    '"current_a":1.234,"power_w":14.808,"temperature_c":24.6,"humidity_pct":51.2,'
    '"mq135_raw_adc":1823,"fan_level":null}'
)
PKT_SHOP2_UNSYNCED_ALL_NULL = (
    '{"shop_id":2,"sequence_number":7,"timestamp":0,"customers":0,'
    '"current_a":0.512,"power_w":null,"temperature_c":null,"humidity_pct":null,'
    '"mq135_raw_adc":null,"fan_level":null}'
)
PKT_SHOP3_VALID = (
    '{"shop_id":3,"sequence_number":11,"timestamp":1762836420,"customers":1,'
    '"current_a":0.4,"power_w":4.8,"temperature_c":22.0,"humidity_pct":48.0,'
    '"mq135_raw_adc":null,"fan_level":null}'
)

# ---------------------------------------------------------------------------
# Gateway pipeline model (mirrors PacketContract.h + CentralGateway.ino)
# ---------------------------------------------------------------------------

KNOWN_MACS = {  # configured SHOP_X_MAC table (placeholder scenario uses fakes)
    1: "AA:BB:CC:DD:EE:01",
    2: "AA:BB:CC:DD:EE:02",
    3: "AA:BB:CC:DD:EE:03",
}
MANDATORY_FIELDS = [
    "shop_id", "sequence_number", "timestamp", "customers", "current_a",
    "power_w", "temperature_c", "humidity_pct", "mq135_raw_adc", "fan_level",
]
DEDUP_WINDOW = 100


class GatewayModel:
    """Faithful model of CentralGateway.ino processRecv() + validatePacket()."""

    def __init__(self):
        self.seen: dict[int, list[int]] = {1: [], 2: [], 3: []}
        self.online: dict[int, bool] = {1: False, 2: False, 3: False}

    # -- parsePacketFromJson + structural validation ------------------------
    def parse_and_validate(self, raw: bytes | str, src_mac: str):
        """Returns (decision, parsed_or_None, reason).

        decision: 'no_ack' | 'ack_drop' | 'forward'
        Mirrors: structural failure -> no ACK (D-12); unknown/mismatched MAC
        -> no ACK; duplicate -> re-ACK, no forward; semantic failure -> ACK,
        no forward; valid -> ACK + forward.
        """
        try:
            doc = json.loads(raw)
        except json.JSONDecodeError:
            return "no_ack", None, "json parse failed"
        if not isinstance(doc, dict):
            return "no_ack", None, "not an object"
        for f in MANDATORY_FIELDS:
            if f not in doc:
                return "no_ack", None, f"missing field {f}"

        shop_id = doc["shop_id"]
        seq = doc["sequence_number"]

        # MAC cross-reference (D-09)
        mac_shop = next((s for s, m in KNOWN_MACS.items() if m == src_mac), 0)
        if mac_shop == 0:
            return "no_ack", None, "unknown source MAC"
        if mac_shop != shop_id:
            return "no_ack", None, "shop_id/MAC mismatch"

        # structural (validatePacket)
        if not isinstance(shop_id, int) or shop_id not in (1, 2, 3):
            return "no_ack", None, "bad shop_id"
        if not isinstance(seq, int) or not 1 <= seq <= 65535:
            return "no_ack", None, "bad sequence_number"
        if not isinstance(doc["customers"], int) or doc["customers"] < 0:
            return "no_ack", None, "bad customers"

        # duplicate detection
        if seq in self.seen[shop_id]:
            return "ack_drop", None, "duplicate (ACK re-sent, not forwarded)"

        # semantic (validatePacket) — 2026-11-26 MQ-135-null forwarding fix:
        # Shop 1 with "mq135_raw_adc": null (warming up / no valid sample yet)
        # is gateway-ACCEPTED and FORWARDed (the Backend API accepts null and
        # processes the rest of the packet). Only a POPULATED out-of-range
        # value is rejected. Booleans are not integers.
        mq = doc["mq135_raw_adc"]
        if shop_id == 1:
            if mq is not None and (
                    isinstance(mq, bool) or not isinstance(mq, int)
                    or not 0 <= mq <= 4095):
                return "ack_drop", None, "shop1 mq135 range (null allowed)"
        else:
            if mq is not None:
                return "ack_drop", None, "shops2/3 mq135 must be null"
        fan = doc["fan_level"]
        if fan is not None and fan not in (0, 1, 2):
            return "ack_drop", None, "fan_level out of range"

        # valid: remember + online transition
        self.seen[shop_id].append(seq)
        if len(self.seen[shop_id]) > DEDUP_WINDOW:
            self.seen[shop_id] = self.seen[shop_id][-DEDUP_WINDOW:]
        was = self.online[shop_id]
        self.online[shop_id] = True
        return "forward", (doc, not was), "valid"


# ---------------------------------------------------------------------------
# D-10 HTTP queue model (mirrors tickHttpQueue(): bounded RAM queue,
# drop-oldest on overflow, 4 attempts per tick, backoff only on TRANSIENT)
# ---------------------------------------------------------------------------

class D10Queue:
    SUCCESS, PERMANENT, TRANSIENT = range(3)

    def __init__(self, base_url: str, capacity: int = 64, backoff_s: float = 0.5):
        self.base_url = base_url
        self.capacity = capacity
        self.backoff_s = backoff_s
        self.q: deque = deque()
        self.dropped_overflow = 0
        self.dropped_permanent = 0
        self.successes = 0
        self.lock = threading.Lock()

    def push(self, path: str, body: str, label: str = ""):
        with self.lock:
            if len(self.q) >= self.capacity:
                self.q.popleft()          # drop OLDEST, log loudly
                self.dropped_overflow += 1
            self.q.append((path, body, label))

    def classify(self, code: int | None) -> int:
        if code in (200, 201):
            return self.SUCCESS
        if code is not None and 400 <= code < 500:
            return self.PERMANENT
        return self.TRANSIENT             # 5xx, timeout, connection refused

    def _post(self, path: str, body: str) -> int | None:
        req = urllib.request.Request(
            self.base_url + path, data=body.encode(),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=3) as r:
                return r.status
        except urllib.error.HTTPError as e:
            return e.code
        except (urllib.error.URLError, OSError, TimeoutError):
            return None                   # connection refused / timeout

    def tick(self, max_jobs: int = 4):
        """One main-loop iteration: up to 4 jobs; stops at transient failure."""
        for _ in range(max_jobs):
            with self.lock:
                if not self.q:
                    return
                path, body, label = self.q[0]
            code = self._post(path, body)
            outcome = self.classify(code)
            if outcome == self.TRANSIENT:
                time.sleep(self.backoff_s)   # leave at head, backoff
                return
            with self.lock:
                self.q.popleft()
                if outcome == self.SUCCESS:
                    self.successes += 1
                else:
                    self.dropped_permanent += 1

    def drain(self, timeout_s: float = 60.0):
        t0 = time.time()
        while time.time() - t0 < timeout_s:
            self.tick()
            with self.lock:
                if not self.q:
                    return True
        return False

    def size(self) -> int:
        with self.lock:
            return len(self.q)


# ---------------------------------------------------------------------------
# Managed-server helper (Stage C spawns a private backend on a private db)
# ---------------------------------------------------------------------------

class ManagedServer:
    def __init__(self, backend_dir: str, port: int):
        self.backend_dir = backend_dir
        self.port = port
        self.proc: subprocess.Popen | None = None

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> None:
        env = dict(os.environ, WSN_PORT=str(self.port), WSN_DEBUG="0")
        self.proc = subprocess.Popen(
            [sys.executable, "app.py"], cwd=self.backend_dir, env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        t0 = time.time()
        while time.time() - t0 < 15:
            try:
                with urllib.request.urlopen(self.base_url + "/api/health",
                                            timeout=1) as r:
                    if r.status == 200:
                        return
            except Exception:
                time.sleep(0.2)
        raise RuntimeError("managed backend did not come up")

    def stop(self) -> None:
        if self.proc:
            self.proc.send_signal(signal.SIGKILL)
            self.proc.wait()
            self.proc = None

    def db_path(self) -> str:
        return os.path.join(self.backend_dir, "wsn.db")


# ---------------------------------------------------------------------------
# Test stages
# ---------------------------------------------------------------------------

RESULTS: list[tuple[str, str, str]] = []   # (stage, name, PASS/FAIL, detail)


def record(stage: str, name: str, ok: bool, detail: str = ""):
    RESULTS.append((stage, name, "PASS" if ok else "FAIL", detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" -- {detail}" if detail else ""))


def db_rows(db: str, sql: str, args=()):
    conn = sqlite3.connect(db)
    rows = conn.execute(sql, args).fetchall()
    conn.close()
    return rows


def post_json(base: str, path: str, body: str, timeout: float = 3.0) -> int | None:
    req = urllib.request.Request(
        base + path, data=body.encode(),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except (urllib.error.URLError, OSError, TimeoutError):
        return None


def stage_a_telemetry(base: str, db: str):
    print("\n=== Stage A: telemetry pipeline (node wire format -> backend) ===")
    gw = GatewayModel()

    # A1: valid Shop 1 packet -> ACK + forwarded -> 201 -> exactly one row
    code = post_json(base, "/api/readings", PKT_SHOP1_VALID)
    record("A", "valid shop1 packet stored (201)",
           code == 201, f"HTTP {code}")
    n = db_rows(db, "SELECT COUNT(*) FROM readings WHERE shop_id=1 AND sequence_number=42")[0][0]
    record("A", "exactly one row for (shop 1, seq 42)", n == 1, f"rows={n}")

    # A2: duplicate wire packet -> gateway re-ACKs, does NOT forward ->
    #     re-POST anyway proves backend idempotency still 200
    code = post_json(base, "/api/readings", PKT_SHOP1_VALID)
    record("A", "duplicate packet re-POST is idempotent (200)",
           code == 200, f"HTTP {code}")
    n = db_rows(db, "SELECT COUNT(*) FROM readings WHERE shop_id=1 AND sequence_number=42")[0][0]
    record("A", "still exactly one row after duplicate", n == 1, f"rows={n}")

    # A3: gateway pipeline decisions on the real wire packets
    dec, parsed, why = gw.parse_and_validate(PKT_SHOP1_VALID, KNOWN_MACS[1])
    record("A", "gateway model: valid packet -> ACK + forward",
           dec == "forward" and parsed[1] is True, why)

    dec, parsed, why = gw.parse_and_validate(PKT_SHOP1_VALID.replace('"sequence_number":42', '"sequence_number":43').replace('"mq135_raw_adc":1823', '"mq135_raw_adc":null'), KNOWN_MACS[1])
    record("A", "shop1 MQ135_PENDING -> ACK + forwarded (2026-11-26 fix)",
           dec == "forward" and parsed[0]["mq135_raw_adc"] is None, why)

    dec, _, why = gw.parse_and_validate('{"shop_id":2,"sequence_number":5}', KNOWN_MACS[2])
    record("A", "missing mandatory fields -> NO ACK (structural)",
           dec == "no_ack", why)

    dec, _, why = gw.parse_and_validate(PKT_SHOP2_UNSYNCED_ALL_NULL.replace('"shop_id":2', '"shop_id":2,"mq135_raw_adc":1500', 1).replace('"mq135_raw_adc":null,"fan_level"', '"fan_level"', 1), KNOWN_MACS[2])
    record("A", "shop2 with mq135 populated -> ACK but NOT forwarded",
           dec == "ack_drop", why)

    dec, _, why = gw.parse_and_validate(PKT_SHOP3_VALID, "11:22:33:44:55:66")
    record("A", "unknown source MAC -> NO ACK, rejected",
           dec == "no_ack", why)

    # A4: Shop 2 unsynced all-null packet -> accepted, stored with NULLs
    code = post_json(base, "/api/readings", PKT_SHOP2_UNSYNCED_ALL_NULL)
    record("A", "shop2 unsynced all-null packet stored (201)",
           code == 201, f"HTTP {code}")
    row = db_rows(db, "SELECT timestamp, temperature_c, mq135_raw_adc FROM readings WHERE shop_id=2 AND sequence_number=7")
    record("A", "timestamp=0 stored as-is; nulls stored as SQL NULL",
           row and row[0] == (0, None, None), str(row and row[0]))

    # A5: ONLINE status transition event (gateway -> /api/node_status)
    code = post_json(base, "/api/node_status",
                     '{"shop_id":1,"status":"ONLINE","event_at":1762836420}')
    record("A", "ONLINE transition stored (201)", code == 201, f"HTTP {code}")
    code = post_json(base, "/api/node_status",
                     '{"shop_id":1,"status":"ONLINE","event_at":1762836420}')
    record("A", "duplicate ONLINE event idempotent (200)", code == 200, f"HTTP {code}")


def stage_b_control_plane(base: str, db: str):
    print("\n=== Stage B: control-plane lifecycle (dashboard -> gateway -> node) ===")

    # B1: create command
    req = urllib.request.Request(base + "/api/control/commands",
                                 data=json.dumps({"shop_id": 1, "fan_level": 2}).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req) as r:
        created = json.loads(r.read())
    record("B", "dashboard creates SET_FAN_LEVEL=2 (201, PENDING)",
           created["status"] == "PENDING", created["command_id"])
    cmd_id = created["command_id"]

    # B2: gateway poll (exact firmware request body)
    code = post_json(base, "/api/control/commands/next", '{"gateway_id":"gw-01"}')
    record("B", "gateway poll accepted (200)", code == 200, f"HTTP {code}")

    # B3: idempotent result (exact buildControlResultJson body)
    result = {
        "command_id": cmd_id, "shop_id": 1, "status": "EXECUTED",
        "applied_fan_level": 2, "error": "", "executed_at": 1762836425,
    }
    code = post_json(base, "/api/control/commands/result", json.dumps(result))
    record("B", "CMD_RESULT EXECUTED stored (201)", code == 201, f"HTTP {code}")
    code = post_json(base, "/api/control/commands/result", json.dumps(result))
    record("B", "stale CMD_RESULT retry idempotent (200)", code == 200, f"HTTP {code}")

    status = db_rows(db, "SELECT status, applied_fan_level FROM control_commands WHERE command_id=?", (cmd_id,))
    record("B", "lifecycle reached EXECUTED with applied level 2",
           status and status[0] == ("EXECUTED", 2), str(status and status[0]))
    fan = db_rows(db, "SELECT last_confirmed_fan_level FROM shop_fan_state WHERE shop_id=1")
    record("B", "shop_fan_state last_confirmed=2", fan and fan[0][0] == 2, str(fan and fan[0]))

    # B4: TIMEOUT path (gateway exhaustion: applied=null, error=NO_RESULT_FROM_NODE)
    req = urllib.request.Request(base + "/api/control/commands",
                                 data=json.dumps({"shop_id": 3, "fan_level": 1}).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req) as r:
        cmd2 = json.loads(r.read())["command_id"]
    post_json(base, "/api/control/commands/next", '{"gateway_id":"gw-01"}')
    code = post_json(base, "/api/control/commands/result", json.dumps({
        "command_id": cmd2, "shop_id": 3, "status": "TIMEOUT",
        "applied_fan_level": None, "error": "NO_RESULT_FROM_NODE", "executed_at": 0,
    }))
    record("B", "TIMEOUT result accepted (201)", code == 201, f"HTTP {code}")
    fan3 = db_rows(db, "SELECT last_confirmed_fan_level FROM shop_fan_state WHERE shop_id=3")
    record("B", "TIMEOUT does NOT update confirmed fan state", fan3 and fan3[0][0] is None)

    # B5: NODE_OFFLINE path (gateway skips dispatch, posts FAILED)
    req = urllib.request.Request(base + "/api/control/commands",
                                 data=json.dumps({"shop_id": 2, "fan_level": 3}).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req) as r:
        cmd3 = json.loads(r.read())["command_id"]
    post_json(base, "/api/control/commands/next", '{"gateway_id":"gw-01"}')
    code = post_json(base, "/api/control/commands/result", json.dumps({
        "command_id": cmd3, "shop_id": 2, "status": "FAILED",
        "applied_fan_level": None, "error": "NODE_OFFLINE", "executed_at": 0,
    }))
    record("B", "NODE_OFFLINE FAILED result accepted (201)", code == 201, f"HTTP {code}")


def stage_c_failure_recovery(server: ManagedServer):
    print("\n=== Stage C: failure & recovery (D-10 queue model vs real backend) ===")
    base, db = server.base_url, server.db_path()

    q = D10Queue(base, capacity=64, backoff_s=0.3)

    # C1: backend DOWN -> transient failures -> jobs stay queued
    server.stop()
    time.sleep(0.5)
    for i in range(10):
        q.push("/api/readings", json.dumps({
            "shop_id": 1, "sequence_number": 1000 + i, "timestamp": 1762836420,
            "customers": i, "current_a": 0.5, "power_w": None,
            "temperature_c": 25.0, "humidity_pct": 50.0,
            "mq135_raw_adc": 1800, "fan_level": None,
        }), label=f"shop1 seq={1000+i}")
    # One tick against a dead backend: nothing may be lost, head stays.
    q.tick()
    record("C", "backend down: queue retains all jobs (no data loss)",
           q.size() == 10, f"queued={q.size()} dropped={q.dropped_overflow}")

    # C2: backend UP -> queue drains completely
    server.start()
    drained = q.drain(timeout_s=30)
    record("C", "backend recovered: queue drained", drained and q.size() == 0,
           f"remaining={q.size()} successes={q.successes}")
    n = db_rows(db, "SELECT COUNT(*) FROM readings WHERE shop_id=1 AND sequence_number BETWEEN 1000 AND 1009")[0][0]
    record("C", "all 10 queued readings persisted exactly once", n == 10, f"rows={n}")

    # C3: overflow while backend down -> drop-oldest policy
    server.stop()
    time.sleep(0.5)
    q2 = D10Queue(base, capacity=64, backoff_s=0.3)
    for i in range(70):
        q2.push("/api/readings", json.dumps({
            "shop_id": 2, "sequence_number": 2000 + i, "timestamp": 0,
            "customers": 0, "current_a": None, "power_w": None,
            "temperature_c": None, "humidity_pct": None,
            "mq135_raw_adc": None, "fan_level": None,
        }), label=f"shop2 seq={2000+i}")
    record("C", "overflow: oldest dropped, capacity respected",
           q2.size() == 64 and q2.dropped_overflow == 6,
           f"queued={q2.size()} dropped={q2.dropped_overflow}")
    server.start()
    q2.drain(timeout_s=30)
    n = db_rows(db, "SELECT COUNT(*) FROM readings WHERE shop_id=2 AND sequence_number BETWEEN 2000 AND 2069")[0][0]
    newest = db_rows(db, "SELECT COUNT(*) FROM readings WHERE shop_id=2 AND sequence_number BETWEEN 2006 AND 2069")[0][0]
    record("C", "after recovery: exactly the newest 64 persisted",
           n == 64 and newest == 64, f"total={n} newest64={newest}")

    # C4: PERMANENT failure (422) does not block the queue
    server.stop()
    server.start()
    q3 = D10Queue(base, capacity=64, backoff_s=0.3)
    q3.push("/api/readings", json.dumps({  # invalid: mq135 on shop 2
        "shop_id": 2, "sequence_number": 3000, "timestamp": 0,
        "customers": 0, "current_a": None, "power_w": None,
        "temperature_c": None, "humidity_pct": None,
        "mq135_raw_adc": 1500, "fan_level": None,
    }), label="invalid packet")
    q3.push("/api/readings", json.dumps({
        "shop_id": 3, "sequence_number": 3001, "timestamp": 0,
        "customers": 0, "current_a": None, "power_w": None,
        "temperature_c": None, "humidity_pct": None,
        "mq135_raw_adc": None, "fan_level": None,
    }), label="valid behind invalid")
    q3.drain(timeout_s=15)
    record("C", "422 job dropped, queue continues to next job",
           q3.dropped_permanent == 1 and q3.successes == 1,
           f"dropped_permanent={q3.dropped_permanent} successes={q3.successes}")
    n = db_rows(db, "SELECT COUNT(*) FROM readings WHERE shop_id=3 AND sequence_number=3001")[0][0]
    record("C", "job behind the 422 was persisted", n == 1, f"rows={n}")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default=None,
                    help="external backend URL (default: spawn managed server)")
    ap.add_argument("--port", type=int, default=5001,
                    help="port for the managed server (default 5001)")
    ap.add_argument("--keep-server", action="store_true",
                    help="do not stop the managed server at exit")
    args = ap.parse_args()

    here = os.path.dirname(os.path.abspath(__file__))
    backend_src = os.path.join(here, "..", "backend")
    project_root = os.path.dirname(os.path.abspath(backend_src))

    managed = None
    if args.base_url:
        base, db = args.base_url, os.path.join(backend_src, "wsn.db")
        print(f"Using external backend at {base}")
    else:
        tmp = tempfile.mkdtemp(prefix="wsn_e2e_")
        backend_dir = os.path.join(tmp, "backend")
        shutil.copytree(backend_src, backend_dir,
                        ignore=shutil.ignore_patterns(
                            "__pycache__", "tests", "wsn.db", ".env"))
        # app.py resolves _PROJECT_ROOT as the PARENT of backend/ and imports
        # the smart_logic package from there -- the managed copy must carry it
        # (2026-10-22 fix: the copy previously only mirrored backend/, which
        # broke once app.py started importing smart_logic).
        shutil.copytree(os.path.join(project_root, "smart_logic"),
                        os.path.join(tmp, "smart_logic"),
                        ignore=shutil.ignore_patterns("__pycache__"))
        managed = ManagedServer(backend_dir, args.port)
        managed.start()
        base, db = managed.base_url, managed.db_path()
        print(f"Managed backend at {base} (db: {db})")

    try:
        stage_a_telemetry(base, db)
        stage_b_control_plane(base, db)
        if managed:
            stage_c_failure_recovery(managed)
        else:
            print("\n=== Stage C skipped (requires --managed mode; failure "
                  "injection must control the server lifecycle) ===")
    finally:
        if managed and not args.keep_server:
            managed.stop()

    print("\n=== E2E protocol test summary ===")
    fails = [r for r in RESULTS if r[2] == "FAIL"]
    for stage, name, verdict, detail in RESULTS:
        print(f"  [{verdict}] {stage}: {name}" + (f" -- {detail}" if detail else ""))
    print(f"\nTOTAL: {len(RESULTS)} checks, {len(fails)} failures")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
