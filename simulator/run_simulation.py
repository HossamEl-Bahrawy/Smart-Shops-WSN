#!/usr/bin/env python3
"""
run_simulation.py — Smart Shops WSN deterministic end-to-end simulator
(Smart Logic integration, 2026-10-21; MASTER prompt §8).

Drives the REAL backend ingestion path (Flask app -> validate_reading ->
SQLite -> smart_logic adapter -> USL engine -> decision/alert persistence ->
additive APIs). No ESP32 hardware is required; the ESP-NOW/HTTP radio hop is
represented by submitting the exact JSON the gateway forwards
(buildReadingJson contract).

Every generated record is labelled with a scenario tag and a deterministic
timestamp. Output: simulator/output/simulation_readings.csv (telemetry log),
simulation_decisions.csv, simulation_alerts.csv, simulation_summary.json.

Run:  python3 simulator/run_simulation.py [--auto]   (--auto also exercises the
      command lifecycle with a simulated gateway poll/result loop; default is
      shadow mode, which must never emit commands)
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sqlite3
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "backend"))

BASE_TS = 1762836400          # deterministic anchor (unix seconds)
DT = 20.0                     # verified firmware telemetry cadence (20 s)


# ---------------------------------------------------------------------------
class Simulator:
    """Deterministic synthetic telemetry through the real Flask path."""

    def __init__(self, auto_mode: bool, pdf_budget: bool = False):
        self.auto = auto_mode
        os.environ["WSN_SM_TICK_S"] = str(int(DT))
        os.environ["WSN_SM_MQ_BURN_IN_H"] = "0"       # deterministic scenario
        os.environ["WSN_SM_MQ_WARMUP_S"] = "60"
        # U_ACS budget selection (conflict C-02, RESOLVED 2026-10-22):
        #   default      -> installed ACS712-20A (100 mV/A), U_ACS by formula
        #                   (~0.625 W)
        #   --pdf-budget -> USL PDF reference budget (kappa=185 -> U_ACS 0.30 W),
        #                   documentation reproduction ONLY
        if pdf_budget:
            os.environ["WSN_SM_ACS_SENS"] = "0.185"
            os.environ["WSN_SM_U_ACS_W"] = "0.30"
        else:
            os.environ.pop("WSN_SM_ACS_SENS", None)
            os.environ.pop("WSN_SM_U_ACS_W", None)
        if auto_mode:
            os.environ["WSN_SM_MODE"] = "auto_command"
            os.environ["WSN_SM_FAN_VERIFIED"] = "1"
        self.tmpdir = tempfile.mkdtemp(prefix="wsn_sim_")
        self.db_path = os.path.join(self.tmpdir, "sim.db")
        os.environ["WSN_DATABASE_PATH"] = self.db_path
        import database
        database.DATABASE = self.db_path
        database.create_database()
        import app as backend_app
        backend_app.DATABASE = self.db_path
        import smart_logic_adapter
        smart_logic_adapter.adapter_for(self.db_path)
        backend_app.app.config["TESTING"] = True
        self.client = backend_app.app.test_client()
        self.seq = {1: 0, 2: 0, 3: 0}
        self.counters = {sid: [0, 0] for sid in (1, 2, 3)}
        self.readings_log = []
        self.now = BASE_TS

    # ------------------------------------------------------------------
    def reading(self, shop_id, current_a, temperature_c=24.0, humidity_pct=45.0,
                mq135_raw_adc=None, fan_level=0, entries=0, exits=0,
                customers=None, ts=None, power_w=None):
        """Submit one node report through POST /api/readings (the real path)."""
        self.seq[shop_id] += 1
        self.counters[shop_id][0] += max(0, entries)
        self.counters[shop_id][1] += max(0, exits)
        occ = customers if customers is not None \
            else max(0, self.counters[shop_id][0] - self.counters[shop_id][1])
        if power_w is None and current_a is not None:
            power_w = 5.0 * current_a
        payload = {
            "shop_id": shop_id, "sequence_number": self.seq[shop_id],
            "timestamp": int(self.now if ts is None else ts),
            "customers": occ, "current_a": current_a, "power_w": power_w,
            "temperature_c": temperature_c, "humidity_pct": humidity_pct,
            "mq135_raw_adc": mq135_raw_adc, "fan_level": fan_level,
            "people_in_total": self.counters[shop_id][0],
            "people_out_total": self.counters[shop_id][1],
        }
        resp = self.client.post("/api/readings", json=payload)
        rec = {"t": self.now, "shop_id": shop_id, "seq": payload["sequence_number"],
               "scenario": self.scenario, "http": resp.status_code,
               "current_a": current_a, "power_w": power_w, "temp": temperature_c,
               "in_total": self.counters[shop_id][0],
               "out_total": self.counters[shop_id][1]}
        body = resp.get_json(silent=True) or {}
        rec["duplicate"] = bool(body.get("duplicate"))
        self.readings_log.append(rec)
        self.now += DT
        return resp, payload

    # ------------------------------------------------------------------
    def step(self, n=1, **kw):
        """Advance n telemetry ticks on one shop."""
        out = []
        for _ in range(n):
            out.append(self.reading(**kw))
        return out

    def poll_gateway(self):
        """Simulated gateway control loop: poll + result (auto mode only)."""
        r = self.client.post("/api/control/commands/next", json={"gateway_id": "gw-01"})
        if r.status_code != 200:
            return None
        cmd = r.get_json()["command"]
        result = {
            "command_id": cmd["command_id"], "shop_id": cmd["shop_id"],
            "status": "EXECUTED", "applied_fan_level": cmd["fan_level"],
            "error": "", "executed_at": int(self.now),
        }
        self.client.post("/api/control/commands/result", json=result)
        return cmd


# ---------------------------------------------------------------------------
def run(auto_mode: bool, pdf_budget: bool = False) -> dict:
    sim = Simulator(auto_mode, pdf_budget=pdf_budget)
    log = sim.readings_log

    # --- S1: stable operations, all shops healthy (12 ticks = 4 min) --------
    sim.scenario = "S1_stable"
    for _ in range(12):
        sim.reading(1, current_a=0.50, mq135_raw_adc=150)
        sim.reading(2, current_a=0.28)
        sim.reading(3, current_a=0.30)

    # --- S2: people flow through Shop 2 (counters end-to-end) ---------------
    sim.scenario = "S2_people_flow"
    for i in range(6):
        sim.reading(2, current_a=0.28, entries=2 if i < 3 else 0,
                    exits=1 if i == 4 else 0)
        sim.reading(1, current_a=0.50, mq135_raw_adc=150)

    # --- S3: heat wave in Shop 2 -> thermal escalation ----------------------
    sim.scenario = "S3_heat_wave"
    for _ in range(14):
        sim.reading(2, current_a=0.28, temperature_c=28.8)
        sim.reading(1, current_a=0.50, mq135_raw_adc=152)

    # --- S4: manual override via the dashboard route ------------------------
    sim.scenario = "S4_manual_override"
    resp = sim.client.post("/api/control/commands",
                           json={"shop_id": 2, "fan_level": 2})
    assert resp.status_code == 201, resp.get_json()
    cmd = resp.get_json()
    if auto_mode:
        sim.poll_gateway()
    for _ in range(4):
        sim.reading(2, current_a=0.28, temperature_c=28.8)

    # --- S5: MQ-135 sustained event on Shop 1 (only shop equipped) ----------
    sim.scenario = "S5_mq_event"
    for _ in range(30):
        sim.reading(1, current_a=0.50, mq135_raw_adc=175)

    # --- S6: uncommanded +1.0 W load on Shop 3 ------------------------------
    sim.scenario = "S6_uncommanded_load"
    for _ in range(12):
        sim.reading(3, current_a=0.50)          # was 0.30 (1.5 W -> 2.5 W)

    # --- S7: invalid current observation (C5 path) --------------------------
    sim.scenario = "S7_invalid_current"
    sim.reading(3, current_a=None, power_w=None)
    sim.reading(3, current_a=-0.2)              # negative: invalid sign
    sim.reading(3, current_a=5.0)               # above I_max

    # --- S8: duplicate + out-of-order + counter reboot ----------------------
    sim.scenario = "S8_duplicates_and_reboot"
    sim.now -= DT                                # re-send the last timestamp
    sim.seq[3] -= 1                              # gateway retry, same sequence
    sim.counters[3] = [0, 0]                     # node reboot -> counters reset
    sim.reading(3, current_a=0.30)
    sim.reading(3, current_a=0.31, entries=1)

    # --- S9: node offline transition ----------------------------------------
    sim.scenario = "S9_offline"
    sim.client.post("/api/node_status",
                    json={"shop_id": 3, "status": "OFFLINE",
                          "event_at": int(sim.now)})
    for _ in range(3):
        sim.reading(1, current_a=0.50, mq135_raw_adc=150)
    sim.client.post("/api/node_status",
                    json={"shop_id": 3, "status": "ONLINE",
                          "event_at": int(sim.now)})
    sim.scenario = "S9_offline_recovery"
    sim.now += 200                                # long gap -> cold recovery
    sim.reading(3, current_a=0.30)

    # --- S10: legacy payload (no counters) ----------------------------------
    sim.scenario = "S10_legacy_payload"
    payload = {"shop_id": 2, "sequence_number": 900, "timestamp": int(sim.now),
               "customers": 4, "current_a": 0.28, "power_w": 1.4,
               "temperature_c": 24.0, "humidity_pct": 45.0,
               "mq135_raw_adc": None, "fan_level": 0}
    resp = sim.client.post("/api/readings", json=payload)
    assert resp.status_code == 201
    sim.now += DT

    # --- S11: MQ-135 must be REJECTED on Shops 2/3 (owner §6.1) -------------
    sim.scenario = "S11_mq_rejection"
    bad = {"shop_id": 2, "sequence_number": 901, "timestamp": int(sim.now),
           "customers": 0, "current_a": 0.28, "power_w": 1.4,
           "temperature_c": 24.0, "humidity_pct": 45.0,
           "mq135_raw_adc": 100, "fan_level": 0}
    resp = sim.client.post("/api/readings", json=bad)
    mq_rejected = resp.status_code == 422
    sim.now += DT

    # --- collect persisted engine outputs ------------------------------------
    conn = sqlite3.connect(sim.db_path)
    conn.row_factory = sqlite3.Row
    decisions = [dict(r) for r in conn.execute(
        "SELECT shop_id, tick_ts, payload_json FROM smart_logic_decisions "
        "ORDER BY tick_ts")]
    alerts = [dict(r) for r in conn.execute(
        "SELECT * FROM smart_logic_alerts ORDER BY first_seen_ts")]
    commands = [dict(r) for r in conn.execute(
        "SELECT command_id, shop_id, fan_level, status, applied_fan_level "
        "FROM control_commands ORDER BY id")]
    conn.close()

    recs = []
    for d in decisions:
        payload = json.loads(d["payload_json"])
        recs.append({
            "shop_id": d["shop_id"], "tick_ts": d["tick_ts"],
            "supervisor_state": payload.get("supervisor_state"),
            "alert_top_rule": (payload.get("alert_top") or {}).get("rule_id"),
            "alert_top_sev": (payload.get("alert_top") or {}).get("severity"),
            "consistency": payload.get("consistency"),
            "activity": payload.get("activity_state"),
            "mode": payload.get("mode"),
            "action": (payload.get("feasible_command") or {}).get("action"),
        })

    # --- write artefacts ------------------------------------------------------
    out_dir = os.path.join(ROOT, "simulator", "output")
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "simulation_readings.csv"), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(log[0].keys()))
        w.writeheader()
        w.writerows(log)
    with open(os.path.join(out_dir, "simulation_decisions.csv"), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(recs[0].keys()))
        w.writeheader()
        w.writerows(recs)
    with open(os.path.join(out_dir, "simulation_alerts.csv"), "w", newline="") as f:
        keys = ["shop_id", "rule_id", "severity", "condition_key", "status",
                "first_seen_ts", "last_seen_ts", "message"]
        w = csv.DictWriter(f, fieldnames=keys, extrasaction="ignore")
        w.writeheader()
        w.writerows(alerts)

    # additive API sanity (real routes)
    dec_api = sim.client.get("/api/decisions?shop_id=2&limit=3")
    alr_api = sim.client.get("/api/alerts?severity=WARN&limit=10")
    summary = {
        "mode": "auto_command" if auto_mode else "recommendation_only",
        "u_acs_budget": "pdf_reference_0.30W" if pdf_budget
        else "owner_20A_formula(≈0.625W)",
        "anchor_ts": BASE_TS, "dt_s": DT,
        "telemetry_submitted": len(log),
        "decisions_persisted": len(decisions),
        "alerts_persisted": len(alerts),
        "alerts_by_severity": _count(alerts, "severity"),
        "commands_created": len(commands),
        "commands_detail": commands,
        "mq_rejected_on_shop2": mq_rejected,
        "api_decisions_status": dec_api.status_code,
        "api_alerts_status": alr_api.status_code,
        "api_decisions_rows": len((dec_api.get_json() or {}).get("decisions", [])),
        "api_alerts_rows": len((alr_api.get_json() or {}).get("alerts", [])),
        "db_path": sim.db_path,
    }
    with open(os.path.join(out_dir, "simulation_summary.json"), "w") as f:
        json.dump(summary, f, indent=2)
    return summary


def _count(rows, key):
    out = {}
    for r in rows:
        out[r[key]] = out.get(r[key], 0) + 1
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--auto", action="store_true",
                    help="exercise auto_command mode with a simulated gateway")
    ap.add_argument("--pdf-budget", action="store_true",
                    help="run with the USL PDF reference budget (U_ACS=0.30 W, "
                         "kappa=185) instead of the installed ACS712-20A "
                         "(100 mV/A, U_ACS≈0.625 W)")
    args = ap.parse_args()
    s = run(args.auto, pdf_budget=args.pdf_budget)
    print(json.dumps(s, indent=2))
