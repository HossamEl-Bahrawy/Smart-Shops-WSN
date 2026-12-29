"""engine.py — USL decision-tick pipeline (Listing P1) + P10 restart recovery.

process_reading() executes L0→L1→L2→L3→L4 exactly once per accepted node
report. The engine is Flask-independent; the backend adapter invokes it on the
real ingestion path. No stage can silently pass a fault downstream: the worst
case is always an honest downgrade (estimate, UNCERTAIN, DATA_QUALITY, BLOCKED).
"""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field

from . import budget as budget_mod
from . import current as current_mod
from . import detectors as det_mod
from . import dht11 as dht_mod
from . import fusion as fusion_mod
from . import hardware as hw_meta
from . import health as health_mod
from . import hw_power as hw_mod
from . import ir_counter as ir_mod
from . import mq135 as mq_mod
from . import power as power_mod
from . import supervisor as sup_mod
from . import z1_channel as z1_mod
from .hardware import imax_for_shop, installed_sensors
from .reading import parse_payload
from .records import DecisionRecord
from .spec_config import SmartLogicConfig
from .store import InMemoryStore, state_to_snapshot


# Snapshots created before the 60-second policy stored only the expiry time
# and used a 30-minute default. This constant is used once to translate those
# legacy expiries while preserving the original manual-command timestamp.
LEGACY_MANUAL_OVERRIDE_TTL_S = 1800.0


@dataclass
class ShopRuntime:
    shop_id: int
    env: dht_mod.EnvState = field(default_factory=dht_mod.EnvState)
    air: mq_mod.MQ135State | None = None
    ir: ir_mod.IRState = field(default_factory=ir_mod.IRState)
    occ: ir_mod.OccupancyState = field(default_factory=ir_mod.OccupancyState)
    cur: current_mod.CurrentState = field(default_factory=current_mod.CurrentState)
    det: det_mod.DetectorState = field(default_factory=det_mod.DetectorState)
    z1: z1_mod.Z1State = field(default_factory=z1_mod.Z1State)
    budget: budget_mod.BudgetState = field(default_factory=budget_mod.BudgetState)
    health: health_mod.HealthVector = field(default_factory=health_mod.HealthVector)
    sup: sup_mod.SupervisorState = field(default_factory=sup_mod.SupervisorState)
    # Module 3 (2026-12-04): hardware-aware power & energy state (no AI).
    # Extends the SAME electrical path; verdicts/energy live in the record's
    # `hw_power` section and persist via the standard snapshot.
    hw: hw_mod.HWPowerState = field(default_factory=hw_mod.HWPowerState)
    first_seen: dict = field(default_factory=dict)
    last_packet_ts: float | None = None
    node_online: bool = True
    last_offline_notified: bool = False
    last_measured_p: float | None = None
    last_measured_ts: float | None = None
    last_local_step: bool = False
    last_z1_state: str = "Z_DEGRADED"
    env_hold_until_valid: bool = False


class SmartLogicEngine:
    """One engine instance owns all three shops and the shared registries."""

    ALGO_VERSION = "smart_logic-1.0.0"

    def __init__(self, cfg: SmartLogicConfig | None = None, store=None,
                 command_callback=None, schedule=None, gateway_backup_active=True):
        self.cfg = cfg or SmartLogicConfig.integrated_default()
        self.cfg.recompute_derived()
        self.store = store or InMemoryStore()
        self.command_callback = command_callback   # fn(shop_id, fan_level, reason, key)->command_id|None
        self.schedule = schedule
        self.gateway_backup_active = gateway_backup_active
        self.shops: dict[int, ShopRuntime] = {}
        self._restore_all()

    # ------------------------------------------------------------------
    # P10 — restart recovery (declared initialisations; command log replayed)
    # ------------------------------------------------------------------
    def _restore_all(self):
        for sid in (1, 2, 3):
            rt = ShopRuntime(shop_id=sid)
            if sid == self.cfg.mq_shop_id:
                rt.air = mq_mod.MQ135State()
            snap = self.store.load_state(sid)
            migrated_legacy_override = False
            if snap and isinstance(snap, dict):
                try:
                    migrated_legacy_override = self._restore_shop(rt, snap["state"])
                except Exception:
                    rt = ShopRuntime(shop_id=sid)   # corrupt -> declared reinit
                    if sid == self.cfg.mq_shop_id:
                        rt.air = mq_mod.MQ135State()
            self.shops[sid] = rt
            if migrated_legacy_override:
                # Persist the converted expiry immediately so the legacy 30-minute
                # timestamp is never reinterpreted on subsequent restarts.
                self._persist(sid)

    def _restore_shop(self, rt: ShopRuntime, s: dict) -> bool:
        def fill(obj, data):
            for k, v in (data or {}).items():
                if hasattr(obj, k):
                    setattr(obj, k, v)
        fill(rt.env, s.get("env"))
        if rt.air is not None:
            fill(rt.air, s.get("air"))
            if rt.air.event is not None:
                rt.air.event = mq_mod.MQEvent(**{
                    k: v for k, v in rt.air.event.items()
                }) if isinstance(rt.air.event, dict) else rt.air.event
        fill(rt.ir, s.get("ir"))
        fill(rt.cur, s.get("current"))
        fill(rt.det, s.get("detectors"))
        fill(rt.z1, s.get("z1"))
        fill(rt.budget, s.get("budget"))
        fill(rt.hw, s.get("hw"))   # Module 3 additive (absent -> cold state)
        fill(rt.sup, s.get("supervisor"))
        migrated_legacy_override = False
        if (rt.sup.manual_override_until is not None
                and rt.sup.manual_override_started_at is None):
            # Pre-change snapshots have an expiry but no start time. The old
            # shipped default was 1800 s; recover the command time and shorten
            # its expiry to the new 60-second policy without extending it.
            old_expiry = float(rt.sup.manual_override_until)
            command_started_at = old_expiry - LEGACY_MANUAL_OVERRIDE_TTL_S
            rt.sup.manual_override_started_at = command_started_at
            rt.sup.manual_override_until = (
                command_started_at + float(self.cfg.manual_override_ttl_s)
            )
            migrated_legacy_override = True
        if isinstance(s.get("health"), dict) and "sensors" in s["health"]:
            for name, h in s["health"]["sensors"].items():
                if name in rt.health.sensors:
                    fill(rt.health.sensors[name], h)
        rt.node_online = bool(s.get("node_online", True))
        # P10 declared initialisations after restore:
        rt.det.z, rt.det.t, rt.det.over = 0.0, 0, 0          # EWMA cold start
        rt.det.mask_ticks_left = 0
        rt.z1.window.clear()                                  # Z1 window cleared
        rt.sup.verification = {}                              # no blind re-issue
        return migrated_legacy_override

    def _persist(self, sid: int):
        rt = self.shops[sid]
        snap = state_to_snapshot(sid, {
            "env": rt.env, "air": rt.air, "ir": rt.ir, "current": rt.cur,
            "detectors": rt.det, "z1": rt.z1, "budget": rt.budget,
            "hw": rt.hw,
            "supervisor": rt.sup,
            "health": {"sensors": {k: asdict(v)
                                   for k, v in rt.health.sensors.items()}},
            "node_online": rt.node_online,
        })
        snap["algorithm_version"] = self.ALGO_VERSION
        self.store.save_state(sid, snap)

    # ------------------------------------------------------------------
    def _shop(self, sid: int) -> ShopRuntime:
        if sid not in self.shops:
            self._restore_all()
        return self.shops[sid]

    # ------------------------------------------------------------------
    # Manual override + command results (adapter callbacks)
    # ------------------------------------------------------------------
    def notify_manual_command(self, shop_id: int, fan_level: int, now: float | None = None):
        now = now if now is not None else time.time()
        rt = self._shop(shop_id)
        rt.sup.manual_override_started_at = now
        rt.sup.manual_override_until = now + self.cfg.manual_override_ttl_s
        rt.sup.commanded_fan = sup_mod.capability_map(fan_level)
        # manual action supersedes any in-flight automatic verification
        current_mod.clear_pre_command(rt.cur)
        rt.sup.verification = {}
        self._persist(shop_id)

    def notify_command_result(self, shop_id: int, command_id: str, status: str,
                              applied_level: int | None, now: float | None = None):
        """Device CMD_RESULT: device acknowledgement is evidence, never proof of
        physical operation by itself — the electrical verification continues."""
        rt = self._shop(shop_id)
        ver = rt.sup.verification
        if ver.get("command_id") != command_id:
            return
        ver["device_result"] = status
        if applied_level is not None:
            rt.sup.commanded_fan = sup_mod.capability_map(applied_level)
        self._persist(shop_id)

    def acknowledge_alarm(self, shop_id: int, now: float | None = None,
                          operator: str = "operator"):
        rt = self._shop(shop_id)
        if rt.sup.fsm == sup_mod.ALARM_LATCH:
            rt.sup.fsm = rt.sup.pre_alarm_fsm or sup_mod.NORMAL
            rt.sup.alarm_ack_required = False
            self._persist(shop_id)
            return True
        return False

    # ==================================================================
    # P1 — decision tick per accepted reading
    # ==================================================================
    def process_reading(self, payload: dict, now: float | None = None) -> dict:
        now = now if now is not None else time.time()
        reading, why = parse_payload(payload)
        if reading is None:
            return {"rejected": True, "reason": why, "tick_ts": now}
        sid = reading.shop_id
        rt = self._shop(sid)
        cfg = self.cfg
        trace: list = []

        # ---- offline gap handling (freshness gate) -----------------------
        gap = None
        if rt.last_packet_ts is not None:
            gap = now - rt.last_packet_ts
        was_offline = (not rt.node_online) or (
            gap is not None and gap > cfg.derived["fresh_gap_s"])
        if was_offline:
            z1_mod.z1_reset(rt.z1)                       # hygiene rule 3
            trace.append(f"offline_gap_recovered ({gap and round(gap, 1)} s); "
                         "windows restarted cold")
        rt.node_online = True
        rt.health.node_online = True

        # ---- L0 validation & health --------------------------------------
        health_snap = health_mod.update_health(
            rt.health, reading, now, cfg, rt.first_seen)
        invalid_current = "acs712" in (rt.health.blocking() or [])

        # ---- L1 perception & conditioning ---------------------------------
        env = dht_mod.process_env(rt.env, reading.temperature_c,
                                  reading.humidity_pct, now, cfg)
        if reading.shop_id == cfg.mq_shop_id and rt.air is not None:
            air = mq_mod.process_mq135(rt.air, reading.mq135_raw_adc, now, cfg)
        else:
            air = {"validity": "not_installed", "event_active": False,
                   "b_short": None, "b_long": None, "z": None}
        traffic = ir_mod.process_ir(rt.ir, reading.people_in_total,
                                    reading.people_out_total, reading.customers,
                                    now, cfg)
        # Current-customer occupancy validation (2026-11-26 occupancy policy):
        # the fan policy consumes the validated CURRENT count, never the
        # 5-minute entry rate; missing/invalid/inconsistent/reset readings
        # hold the last validated count (occ_hold_s) and then contribute no
        # demand — they are never treated as zero customers.
        occ_view = ir_mod.process_occupancy(rt.occ, traffic, now, cfg)
        cur_valid = (reading.current_a is not None and not invalid_current)
        cond = current_mod.condition_current(rt.cur, reading.current_a,
                                             cur_valid, now, cfg)

        # ---- L2 state estimation & power reference ------------------------
        # commanded_fan is the executable PWM level 0..2 (or None = unknown);
        # node-reported levels are already validated to 0..2 by parse_payload,
        # and capability_map is the identity on that scale.
        f_cmd = rt.sup.commanded_fan
        if f_cmd is None and reading.fan_level is not None:
            f_cmd = sup_mod.capability_map(reading.fan_level)
            rt.sup.commanded_fan = f_cmd
        led_on = bool(cfg.led_present[sid - 1])
        envl = power_mod.scpe_envelope(sid, f_cmd if f_cmd is not None else 0,
                                       led_on, cfg)
        p_meas = (power_mod.measured_power(reading.current_a, cfg.v_bus_v)
                  if cur_valid else None)
        r = power_mod.residual(p_meas, envl)
        consist = power_mod.interval_gate(p_meas, envl, cfg)

        # ---- Module 3: hardware-aware electrical intelligence (no AI) -----
        # Same conditioned current, same tick, same record; extends (never
        # replaces) the SCPE/EWMA/Z1 electrical path above/below. Computes
        # the calibrated expected-current range, the hardware-aware verdict
        # and the measured-energy integration (gap rule identical to
        # budget). `commanded_level=None` (unknown) is normalised to OFF
        # inside hw_power.tick, exactly like the SCPE envelope call above.
        hw_out = hw_mod.tick(
            rt.hw, shop_id=sid, current_a=reading.current_a,
            cur_valid=cur_valid, commanded_level=f_cmd, now=now, cfg=cfg)

        # sustained envelope excess (C3) — masked cycles pause the counter
        if not det_mod.masked(rt.det):
            rt.det.sustained_excess = det_mod.update_sustained_excess(
                rt.det, p_meas, envl, cfg.derived["n_sust"])
        if p_meas is not None:
            rt.last_measured_p, rt.last_measured_ts = p_meas, now

        # commanded-OFF ceiling check (C2 -> D13)
        off_current_sustained = (
            f_cmd == 0 and p_meas is not None
            and reading.current_a > cfg.i_off_ceiling_a
            and rt.det.sustained_excess >= cfg.derived["n_sust"])

        # system power assembly + energy integration (E13)
        p_sys, prov = self._system_power(sid, envl, p_meas, now)
        budget = budget_mod.integrate_energy(rt.budget, p_sys, now, cfg)

        # ---- L3 detection & fusion ----------------------------------------
        rt.sup.tick += 1
        masked = det_mod.masked(rt.det)
        chart_event = None
        if cur_valid and r is not None and not masked:
            det_out = det_mod.update_chart(rt.det, r, cfg.u_tot(sid), cfg)
            chart_event = det_out.get("event")
            det_mod.tick_mask(rt.det)
        else:
            det_mod.tick_mask(rt.det)
            det_out = {"z": rt.det.z, "limit": rt.det.last_limit,
                       "alarm": rt.det.alarm, "held": True}
        command_this_cycle = bool(rt.sup.verification.get("awaiting"))
        local_step = current_mod.local_step(reading.current_a, cond["i_med"],
                                            command_this_cycle, cfg)
        # T_assoc = 2 cycles: a Z1 jump may associate with a local step that
        # fired on this or the immediately preceding cycle
        local_step_recent = bool(getattr(rt, "last_local_step", False)
                                 or local_step)
        rt.last_local_step = local_step
        z1_out = z1_mod.z1_channel(rt.z1, cond["i_med"], cond["i_ewma"],
                                   cur_valid, local_step_recent,
                                   now, rt.sup.verification.get("issued_ts"),
                                   cfg)
        # edge-trigger the degraded notification (a warming-up Z1 window is
        # expected for the first N_min ticks and must not spam DATA channels)
        z1_out["just_degraded"] = (z1_out["state"] == z1_mod.Z_DEGRADED
                                   and rt.last_z1_state != z1_mod.Z_DEGRADED)
        rt.last_z1_state = z1_out["state"]

        t_hats = {s: self.shops[s].env.t_hat
                  for s in self.shops if self.shops[s].env.t_hat is not None}
        conflict = dht_mod.cross_sensor_conflict(t_hats, cfg)

        ev = {
            "shop_id": sid, "ts": now,
            "health": health_snap, "blocking": rt.health.blocking(),
            "node_online": True,
            "env": env, "air": air, "traffic": traffic,
            "consistent": consist,
            "sustained_excess_n": rt.det.sustained_excess,
            "n_sust": cfg.derived["n_sust"],
            "chart_event": chart_event, "step_exp": det_out.get("step_exp", False),
            "local_step": local_step, "z1": z1_out,
            "verification": rt.sup.verification,
            "manual_active": bool(rt.sup.manual_override_until
                                  and now < rt.sup.manual_override_until),
            "conflict": conflict if sid in conflict["offenders"] else {"conflict": False},
        }
        alerts = fusion_mod.fuse(ev, cfg)
        top = fusion_mod.top_alert(alerts)
        blocked_caps = fusion_mod.blocked_capabilities(alerts)

        # ---- L4 supervision, dispatch, energy ------------------------------
        activity = ir_mod.classify_activity(traffic, now, cfg, self.schedule)
        thermal_demand = bool(env.get("escalated")) and not env.get("held")
        safety_heat = bool(env.get("safety")) and not env.get("held")
        air_floor = bool(air.get("event_active")
                         and air.get("validity") == "ok")

        energy_ratio = (rt.budget.e_used_wh / cfg.e_usable_wh
                        if cfg.e_usable_wh > 0 else 0.0)
        fsm_ctx = {
            "safety_heat": safety_heat,
            "thermal_demand": thermal_demand,
            "air_floor": air_floor,
            "thermal_escalation_cleared_pending": False,
            "vent_cleared": (not safety_heat and not thermal_demand
                             and not air_floor),
            "health_degraded": rt.health.degraded_any(),
            "top_severity": top.severity if top else "none",
            "energy_used_ratio": energy_ratio,
        }
        fsm_out = sup_mod.advance_fsm(rt.sup, fsm_ctx, now, cfg)

        # Required level — central Supervisor policy over the four independent
        # demand categories: current-customer occupancy (0 -> OFF, 1-6 -> MEDIUM,
        # 7+ -> HIGH), sustained thermal escalation (min MEDIUM), valid MQ-135
        # event (min MEDIUM), safety heat (forces HIGH). Two or more active
        # categories add ONE escalation step, capped at 2;
        # the entry rate is never counted as a second occupancy demand.
        occupancy_count = occ_view.get("count")
        occupancy_demand = (sup_mod.occupancy_fan_level(occupancy_count)
                            if occ_view.get("demand_ready") else None)
        required_fan, demand_core = sup_mod.compute_required_level(
            safety_heat, thermal_demand, air_floor, occupancy_demand)
        demand_status = {
            "occupancy": {"count": occupancy_count,
                          "validity": occ_view.get("validity"),
                          "source": occ_view.get("source"),
                          "hold_reason": occ_view.get("hold_reason"),
                          "demand_level": occupancy_demand,
                          "active": bool(occupancy_demand)},
            "thermal": {"active": thermal_demand,
                        "demand_level": demand_core["thermal_demand_level"]},
            "air_quality": {"active": air_floor,
                            "demand_level": demand_core["air_demand_level"],
                            "validity": air.get("validity")},
            "safety_heat": {"active": safety_heat},
            "active_categories": demand_core["active_categories"],
            "escalation_step_applied": demand_core["escalation_step_applied"],
            "base_required_level": demand_core["base_required_level"],
            "required_fan_level": required_fan,
        }
        desired = {"fan_level": required_fan, "led": None,
                   "demand_status": demand_status}

        def budget_check(candidate, expected_mid):
            shops_states = {s: {"online": self.shops[s].node_online}
                            for s in self.shops}
            verdict = budget_mod.budget_feasible(
                rt.budget,
                {s: {**v, "env": self._shop_envelope(s)} for s, v in shops_states.items()},
                {sid: candidate}, cfg)
            return verdict["feasible"]

        disp = sup_mod.dispatch(
            {"shop_id": sid, "safety_heat": safety_heat, "air_floor": air_floor,
             "thermal_demand": thermal_demand, "activity": activity,
             "occupancy_demand": occupancy_demand,
             "required_level": required_fan,
             "escalation_applied": demand_core["escalation_step_applied"]},
            cfg, (rt.sup.commanded_fan or 0, rt.sup.commanded_led), budget_check)

        # verification progression (command cycle) BEFORE new issuance
        ver_state = self._progress_verification(rt, reading, now, cfg, trace)

        command_section, constraints = self._issue_or_block(
            rt, disp, desired, req_fan=required_fan, activity=activity,
            blocked_caps=blocked_caps, thermal_demand=thermal_demand,
            safety_heat=safety_heat, air_floor=air_floor, env=env,
            now=now, cfg=cfg, trace=trace, sid=sid)

        # Required vs executable distinction — canonical decision fields
        # (2026-11-26 contract §6):
        #  * desired_action.required_fan_level — the level the active demand
        #    categories require (monitoring; preserved even when unmet);
        #  * desired_action.fan_level — the Dashboard-facing actionable
        #    recommendation: the level the Supervisor actually selected after
        #    safety + energy-budget evaluation (the Dashboard reads exactly
        #    this field, api.js recommendedLevel);
        #  * desired_action.executable_fan_level — the selected executable
        #    level (None when the dispatch is BLOCKED);
        #  * desired_action.fan_level_shortfall / shortfall_reason — an
        #    unsatisfied required level is reported (ENERGY_SHED via
        #    feasible_command.outcome, reason "energy_budget"; full block via
        #    action BLOCKED), never misrepresented as satisfied;
        #  * desired_action.dispatchable — the supervisor could dispatch the
        #    selected level (no gate or budget block).
        desired["required_fan_level"] = required_fan
        shortfall = command_section.get("shortfall")
        if disp.get("feasible"):
            desired["fan_level"] = command_section["target_state"]["fan"]
        desired["executable_fan_level"] = command_section.get(
            "executable_fan_level")
        exec_level = desired["executable_fan_level"]
        if exec_level is None:
            blocked = True
        else:
            blocked = str(command_section.get("action", "")).startswith(
                "BLOCKED")
        if exec_level is None or exec_level < required_fan:
            desired["fan_level_shortfall"] = True
            desired["shortfall_reason"] = ((shortfall or {}).get("reason")
                                           if shortfall else "blocked")
        else:
            desired["fan_level_shortfall"] = False
            desired["shortfall_reason"] = None
        desired["dispatchable"] = bool(disp.get("feasible")) and not blocked

        record = DecisionRecord(
            shop_id=sid, tick_ts=now,
            activity_state=activity,
            sensor_health=health_snap,
            expected_power_w={
                "interval": [envl.p_lo, envl.p_hi], "midpoint": envl.mid,
                "state": {"fan": "ON" if envl.fan_on else "OFF",
                          "led": "ON" if led_on else "OFF"},
                "u_est_w": envl.u_est, "u_acs_w": envl.u_acs, "u_tot_w": envl.u_tot,
                "provenance": "specification_envelope",
            },
            measured_power_w=({"value": p_meas, "v_bus_assumed": cfg.v_bus_v,
                               "current_a": reading.current_a}
                              if p_meas is not None else
                              {"value": None, "reason": "invalid_or_missing_current"}),
            residual_w=r, consistency=consist,
            ewma={"z": det_out.get("z"), "limit_t": det_out.get("limit"),
                  "t": rt.det.t, "alarm": rt.det.alarm,
                  "masked": masked, "sustained_excess_n": rt.det.sustained_excess},
            anomaly_flags={"ewma_drift": rt.det.alarm,
                           "step_exp": det_out.get("step_exp", False),
                           "local_step": local_step,
                           "interval_violation": consist == "inconsistent",
                           "off_current_sustained": bool(off_current_sustained)},
            z1_shadow=dict(z1_out),
            environment={k: (round(v, 3) if isinstance(v, float) else v)
                         for k, v in env.items()},
            air={k: v for k, v in air.items() if k not in ("b_long",)},
            traffic={k: v for k, v in traffic.items()},
            alerts=[a.to_dict() for a in alerts],
            alert_top=(top.to_dict() if top else {}),
            desired_action=desired,
            feasible_command=command_section,
            command_verification=ver_state,
            energy={
                "p_sys_w": round(p_sys, 3), "p_sys_provenance": prov,
                "e_used_wh": round(rt.budget.e_used_wh, 4),
                "integrated_this_tick_wh": round(budget["integrated_wh"], 5),
                "gap_skipped": budget["gap_skipped"],
                "energy_used_ratio": round(energy_ratio, 4),
                "battery_model": rt.budget.battery_model,
                "provenance": "theoretical_estimated_unverified",
            },
            constraints=constraints,
            mode=cfg.dispatch_mode,
            supervisor_state=rt.sup.fsm,
            hw_power=hw_out,
            config_snapshot=cfg.provenance_snapshot(),
            trace=trace,
        )
        rt.last_packet_ts = now
        self._persist(sid)
        return record.to_dict()

    # ------------------------------------------------------------------
    def _shop_envelope(self, sid: int):
        """Node-class band + current commanded loads (for system envelope)."""
        rt = self.shops[sid]
        fan = rt.sup.commanded_fan if rt.sup.commanded_fan is not None else 0
        lo, hi = self.cfg.envelope(sid, fan, bool(self.cfg.led_present[sid - 1]))
        return (lo, hi)

    def _system_power(self, sid: int, envl, p_meas, now: float):
        """E13 assembly: measured nodes + SCPE-midpoint estimates for offline
        nodes + gateway state model. Provenance classes never blended silently."""
        parts, prov = [], {"nodes": {}, "gateways": "state_model_estimate"}
        total = 0.0
        for s in (1, 2, 3):
            rt = self.shops[s]
            if s == sid and p_meas is not None:
                total += p_meas
                prov["nodes"][s] = "measured"
                continue
            fresh = (rt.last_measured_ts is not None
                     and now - rt.last_measured_ts <= self.cfg.derived["fresh_gap_s"]
                     and rt.node_online)
            if fresh and rt.last_measured_p is not None:
                total += rt.last_measured_p
                prov["nodes"][s] = "measured_cached"
            else:
                lo, hi = self._shop_envelope(s)
                total += (lo + hi) / 2.0
                prov["nodes"][s] = "estimate"
        gw = budget_mod.gateway_power(True, self.gateway_backup_active, self.cfg)
        total += gw["primary_w"] + gw["backup_w"]
        return total, prov

    # ------------------------------------------------------------------
    def _progress_verification(self, rt: ShopRuntime, reading, now: float,
                               cfg, trace) -> dict:
        """Command cycle AWAIT_VERIFY resolution (D7/E13; conflict C-04)."""
        ver = rt.sup.verification
        if not ver.get("awaiting"):
            return {"state": "idle"}
        issued = ver.get("issued_ts", now)
        latency = now - issued
        target = ver.get("target_fan")
        cur_valid = reading.current_a is not None and \
            "acs712" not in (rt.health.blocking() or [])
        if cur_valid and rt.cur.ewma is not None and \
                rt.cur.pre_command_ewma is not None:
            delta = rt.cur.ewma - rt.cur.pre_command_ewma
            direction_ok = (delta >= cfg.delta_i_cmd_a) if target and target > 0 \
                else (delta <= -cfg.delta_i_cmd_a)
            if direction_ok:
                ver.update(awaiting=False, state="VERIFIED",
                           delta_a=round(delta, 4), latency_s=round(latency, 2))
                if latency > cfg.t_verify_s:
                    ver["verification_delayed_by_cadence"] = True
                current_mod.clear_pre_command(rt.cur)
                trace.append(f"command {ver.get('command_id')} VERIFIED "
                             f"delta={delta:.3f} A latency={latency:.1f}s")
                return dict(ver)
        window = max(cfg.t_verify_s, cfg.decision_tick_s)
        if latency < window:
            return {"state": "AWAIT_VERIFY",
                    "command_id": ver.get("command_id"),
                    "elapsed_s": round(latency, 2)}
        # window expired without direction-consistent delta
        if not cur_valid:
            ver.update(awaiting=False, state="UNVERIFIED",
                       reason="no_feedback_path")
            current_mod.clear_pre_command(rt.cur)
            return dict(ver)
        delta = (rt.cur.ewma - rt.cur.pre_command_ewma
                 if rt.cur.pre_command_ewma is not None else None)
        if ver.get("device_result") == "EXECUTED" and delta is not None \
                and abs(delta) < cfg.delta_i_cmd_a and target and target > 0:
            # commanded ON, device ack, but no current step -> C1 execution failure
            if ver.get("retries", 0) < 1:
                ver["retries"] = ver.get("retries", 0) + 1
                ver["state"] = "RETRY_PENDING"
                trace.append("C1 fired: commanded ON without current step; "
                             "one retry permitted")
                return dict(ver)
            ver.update(awaiting=False, state="FAILED",
                       reason="C1_commanded_without_current")
            current_mod.clear_pre_command(rt.cur)
            return dict(ver)
        ver.update(awaiting=False, state="UNVERIFIED",
                   reason="no_direction_consistent_delta",
                   delta_a=(round(delta, 4) if delta is not None else None))
        current_mod.clear_pre_command(rt.cur)
        return dict(ver)

    # ------------------------------------------------------------------
    def _issue_or_block(self, rt: ShopRuntime, disp: dict, desired: dict,
                        req_fan: int, activity: str, blocked_caps: list,
                        thermal_demand, safety_heat, air_floor, env,
                        now: float, cfg, trace, sid: int):
        """Gates S1–S5 + command issuance / honest BLOCKED record.

        `req_fan` is the centrally computed required level (Supervisor demand
        policy incl. occupancy and the multi-category escalation step)."""
        constraints: list = []
        if not disp.get("feasible"):
            # reason-coded blocked decision: include the budget shortfall when
            # the cause is S5 infeasibility (S10 scenario output contract)
            shops_states = {s: {"env": self._shop_envelope(s)} for s in self.shops}
            floor_v = budget_mod.budget_feasible(
                rt.budget, shops_states, {sid: (False, False)}, cfg)
            reason_txt = (disp.get("blocked") or "infeasible")
            if not floor_v["feasible"]:
                reason_txt += (f"; S5 shortfall: remaining="
                               f"{floor_v['remaining_wh']}Wh, floor needs "
                               f"{floor_v['required_wh']}Wh for W_req="
                               f"{cfg.w_req_h}h")
                constraints.append({"gate": "S5", "reason": reason_txt})
            else:
                constraints.append({"gate": "dispatch", "reason": reason_txt})
            # Nothing is executable: the required level is reported for
            # monitoring, the executable level is explicitly None, and the
            # dispatch shortfall (if any) is carried verbatim.
            return {"action": "BLOCKED", "reason": reason_txt,
                    "outcome": "BLOCKED",
                    "shed_order": disp.get("shed_order"),
                    "required_fan_level": req_fan,
                    "executable_fan_level": None,
                    "shortfall": disp.get("shortfall"),
                    "desired_fan_level": req_fan}, constraints

        best = disp["best"]
        f_des, led_des = best["desired"]
        f_exec, led_exec = best["mapped"]
        target_key = f"{f_exec}:{led_exec}"
        current_key = f"{rt.sup.commanded_fan or 0}:{rt.sup.commanded_led}"
        needs_change = target_key != current_key
        shortfall = disp.get("shortfall")
        if shortfall:
            # explicit, top-level trace of the ventilation shortfall (e.g.
            # required HIGH rejected by the energy budget, MEDIUM selected)
            constraints.append({"gate": shortfall.get("gate", "S5"),
                                "reason": shortfall.get("detail")})
        section = {
            "action": "none", "target_state": {"fan": f_exec, "led": led_exec},
            "desired_fan_level": f_des,
            "required_fan_level": req_fan,
            "executable_fan_level": f_exec,
            "shortfall": shortfall,
            "outcome": "ENERGY_SHED" if shortfall else "OK",
            "changed": needs_change,
            "violations": list(best["violations"]),
            "expected_power_mid_w": best["expected_mid_w"],
            "n_feasible": disp.get("n_feasible"),
        }
        if not needs_change:
            section["action"] = "hold"
            return section, constraints

        # manual override priority (S3)
        manual_active = bool(rt.sup.manual_override_until
                             and now < rt.sup.manual_override_until)
        # gate context
        blocking = set(rt.health.blocking() or [])
        if "dht11" in blocking and (thermal_demand or safety_heat):
            gates = {"S1": (False, "dht11_health_blocks_thermal_command")}
        else:
            gates = {"S1": (True, "ok")}
        persist_n = rt.env.escalated_n if thermal_demand else cfg.derived["n_env"]
        dwell_ok = (rt.sup.last_change_tick is None or
                    (rt.sup.tick - rt.sup.last_change_tick)
                    >= cfg.derived["dwell_ticks"])
        gates["S2"] = (dwell_ok and (persist_n >= cfg.derived["n_env"]
                                     or safety_heat),
                       f"dwell={dwell_ok} persist={persist_n}")
        gates["S3"] = (not manual_active,
                       "manual_override_active" if manual_active else "ok")
        s4_ok = (cfg.dispatch_mode != "auto_command"
                 or cfg.fan_physically_verified)
        gates["S4"] = (s4_ok,
                       "pwm_capability_known" if s4_ok
                       else "actuator_presence_unverified")

        shops_states = {s: {"env": self._shop_envelope(s)} for s in self.shops}
        # S5 evaluates the SAME candidate the dispatch selected: the
        # executable PWM level (int 0..2), not a boolean fan-on flag.
        budget_v = budget_mod.budget_feasible(
            rt.budget, shops_states, {sid: (f_exec, led_exec == 1)}, cfg)
        gates["S5"] = (budget_v["feasible"],
                       "feasible" if budget_v["feasible"]
                       else f"need={budget_v['required_wh']}Wh "
                            f"remaining={budget_v['remaining_wh']}Wh")

        for gate in ("S1", "S2", "S3", "S4", "S5"):
            ok, reason = gates[gate]
            if not ok:
                constraints.append({"gate": gate, "reason": reason})
                section["action"] = f"BLOCKED_{gate}"
                section["outcome"] = "BLOCKED"
                section["block_reason"] = reason
                if safety_heat or thermal_demand or air_floor:
                    trace.append(f"ventilation demand blocked by {gate}: {reason}")
                return section, constraints

        # gates cleared -> issue (command) or recommend (shadow)
        reason = ("safety_heat" if safety_heat else
                  "air_floor" if air_floor else
                  "thermal_escalation" if thermal_demand else "policy_dispatch")
        mandatory = safety_heat
        if cfg.dispatch_mode == "auto_command" and self.command_callback:
            key = f"{sid}:{target_key}:{int(now // max(1.0, cfg.decision_tick_s))}"
            if key != rt.sup.last_decision_key:
                # Problem B fix: the command carries the EXECUTABLE PWM level
                # (f_exec) the supervisor selected and tracks — never the raw
                # desired level. desired == executable by construction now
                # (identity capability map), but the dispatched value is the
                # mapped one so decision, feasibility, tracking, queue,
                # gateway and node all agree on one number.
                cmd_id = self.command_callback(sid, f_exec, reason, key)
                rt.sup.last_decision_key = key
                if cmd_id:
                    current_mod.freeze_pre_command(rt.cur)
                    rt.sup.verification = {
                        "awaiting": True, "state": "AWAIT_VERIFY",
                        "command_id": cmd_id, "issued_ts": now,
                        "target_fan": f_exec, "mandatory": mandatory,
                        "retries": rt.sup.verification.get("retries", 0)
                        if rt.sup.verification.get("state") == "RETRY_PENDING"
                        else 0,
                    }
                    rt.sup.commanded_fan = f_exec
                    rt.sup.commanded_led = led_exec
                    rt.sup.last_change_tick = rt.sup.tick
                    section.update(action="ISSUED", command_id=cmd_id,
                                   reason=reason)
        else:
            # RECOMMENDATION_ONLY (shadow): the priced reference does NOT move
            # (nothing was commanded); the recommendation stands until the
            # target state changes — duplicates suppressed by decision key.
            key = f"rec:{sid}:{target_key}"
            if key != rt.sup.last_decision_key:
                rt.sup.last_decision_key = key
                section.update(action="RECOMMENDATION", reason=reason)
            else:
                section["action"] = "RECOMMENDATION_ACTIVE"
        if rt.sup.verification.get("state") == "RETRY_PENDING":
            rt.sup.verification["state"] = "AWAIT_VERIFY"
            section["retry"] = True
        return section, constraints

    # ==================================================================
    # Offline transition (POST /api/node_status OFFLINE)
    # ==================================================================
    def process_offline(self, shop_id: int, now: float | None = None) -> dict:
        now = now if now is not None else time.time()
        rt = self._shop(shop_id)
        rt.node_online = False
        rt.health.node_online = False
        z1_mod.z1_reset(rt.z1)
        # Alert-lifecycle fix (2026-10-22): the OFFLINE transition must carry a
        # real Alert object in the record's alerts collection — not only the
        # alert_top summary. Previously alert_top was populated while
        # record.alerts stayed empty, so the adapter (which persists
        # record["alerts"]) silently dropped the offline alert: decisions were
        # written with a D10 headline that existed in no alert table. The
        # condition_key "{shop}:D10:offline" matches fusion.fuse()'s family-0
        # rule so a reading-tick D10 and this offline alert dedup into ONE
        # incident. The backend persists it in the same transaction as the
        # node_status row (durable, deduped by the alert UNIQUE key); the
        # ONLINE transition resolves it (adapter policy).
        offline_ev = {"shop_id": shop_id, "ts": now, "node_online": False}
        alerts = fusion_mod.fuse(offline_ev, self.cfg)
        top = fusion_mod.top_alert(alerts)
        record = DecisionRecord(
            shop_id=shop_id, tick_ts=now,
            sensor_health=rt.health.snapshot(),
            alerts=[a.to_dict() for a in alerts],
            alert_top=(top.to_dict() if top else {}),
            supervisor_state=rt.sup.fsm, mode=self.cfg.dispatch_mode,
            config_snapshot=self.cfg.provenance_snapshot(),
            trace=["node_status OFFLINE transition"],
        )
        self._persist(shop_id)
        return record.to_dict()

    # ------------------------------------------------------------------
    def state_snapshot(self, shop_id: int) -> dict:
        rt = self._shop(shop_id)
        return {
            "shop_id": shop_id,
            "supervisor_state": rt.sup.fsm,
            "commanded_fan": rt.sup.commanded_fan,
            "node_online": rt.node_online,
            "e_used_wh": round(rt.budget.e_used_wh, 4),
            "ewma_z": rt.det.z, "ewma_t": rt.det.t,
            "sustained_excess_n": rt.det.sustained_excess,
            "health": rt.health.snapshot(),
        }
