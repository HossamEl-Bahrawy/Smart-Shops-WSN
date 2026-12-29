"""Engine-level scenarios — the USL §12 suite S1–S12 traced end-to-end through
process_reading(). White-box state injection is used only where the scenario
requires long history (MQ windows, budget integrator); all behaviour assertions
are black-box on the decision record."""

import pytest

from sm_helpers import base_payload

from smart_logic import SmartLogicEngine
from smart_logic import budget as budget_mod
from smart_logic.mq135 import MQ135State
from smart_logic.spec_config import SmartLogicConfig
from smart_logic.store import InMemoryStore


def ref_engine(**kw):
    cfg = SmartLogicConfig.usl_reference()
    for k, v in kw.items():
        setattr(cfg, k, v)
    cfg.recompute_derived()
    return SmartLogicEngine(cfg=cfg, store=InMemoryStore())


def stream(eng, sid, n, t0, **payload_kw):
    recs = []
    for i in range(n):
        kw = {"seq": i + 1}
        kw.update(payload_kw)
        recs.append(eng.process_reading(
            base_payload(shop_id=sid, **kw),
            now=t0 + i * eng.cfg.decision_tick_s))
    return recs


# ---------------------------------------------------------------------------
def test_s1_empty_shop_healthy(engine_factory=None):
    eng = ref_engine()
    p = base_payload(shop_id=2, current_a=0.28)          # 1.40 W vs E=1.45
    p["people_in_total"], p["people_out_total"] = 0, 0
    recs = stream(eng, 2, 2, 0.0, current_a=0.28,
                  people_in_total=0, people_out_total=0)
    rec = recs[-1]                                       # tick 2: baseline known
    assert rec["consistency"] == "consistent"
    assert rec["residual_w"] == pytest.approx(-0.05)
    assert rec["alert_top"]["rule_id"] == "D1"
    assert rec["measured_power_w"]["value"] == pytest.approx(1.40)
    assert rec["expected_power_w"]["interval"] == [1.1, 1.8]   # LED ON commanded
    assert rec["energy"]["p_sys_w"] > 0                     # never collapses to 0


def test_s2_activity_without_heat():
    """P2 lesson, restated for the 2026-11-26 occupancy policy: the ENTRY RATE
    alone never commands a fan. 10 confirmed entries with the reported count
    contradicting the derived accumulator -> occupancy inconsistent -> the
    last validated count (0) is held -> no occupancy demand; the rate only
    moves activity/LED features."""
    eng = ref_engine()
    # counters: 0 baseline (count validated), then 10 confirmed entries -> rate 10/window
    stream(eng, 2, 1, 0.0, current_a=0.28,
           people_in_total=0, people_out_total=0, customers=0)
    recs = stream(eng, 2, 2, 5.0, current_a=0.28, seq=2,
                  people_in_total=10, people_out_total=0, customers=0)
    last = recs[-1]
    assert last["traffic"]["rate_5min"] == 10.0
    assert last["traffic"]["consistency"] == "inconsistent"
    ds = last["desired_action"]["demand_status"]["occupancy"]
    assert ds["validity"] == "held" and ds["count"] == 0
    assert last["desired_action"]["required_fan_level"] == 0
    # activity alone never commands a fan (P2 lesson)
    assert last["desired_action"]["fan_level"] == 0
    assert last["alert_top"]["severity"] in ("none", "INFO")


def test_occupancy_count_drives_fan_independently_of_rate():
    """The complement of the P2 lesson: a validated CURRENT customer count
    drives the fan even when the entry rate is zero (nobody moved in the
    window) — the rate is never a substitute for the count, and the count is
    never a substitute for the rate (LED service unchanged)."""
    eng = ref_engine()
    recs = stream(eng, 2, 14, 0.0, current_a=0.28, customers=10,
                  temperature_c=24.0)
    last = recs[-1]
    assert last["traffic"]["rate_5min"] == 0.0          # no movement
    ds = last["desired_action"]["demand_status"]["occupancy"]
    assert ds["count"] == 10 and ds["demand_level"] == 2
    assert ds["validity"] == "ok" and ds["source"] == "reported"
    assert last["desired_action"]["required_fan_level"] == 2
    assert last["desired_action"]["fan_level"] == 2     # dashboard-facing
    assert last["feasible_command"]["executable_fan_level"] == 2


def test_s3_sustained_heat_fan_recommendation():
    eng = ref_engine()
    # T̃ (causal EMA, τ=9 s) needs several ticks to cross T_on=28 from 24 —
    # then n_env=3 persistence on the SMOOTHED value (USL R2)
    recs = stream(eng, 2, 14, 0.0, temperature_c=28.5, current_a=0.28,
                  people_in_total=10, people_out_total=0)
    last = recs[-1]
    assert last["environment"]["escalated"] is True
    # thermal escalation requires MEDIUM (1) on the executable 0..2 scale
    assert last["desired_action"]["fan_level"] == 1
    # decision consistency: the recommendation targets the SAME level
    assert last["feasible_command"]["target_state"]["fan"] == 1
    # first emission is RECOMMENDATION; the standing recommendation is ACTIVE
    assert last["feasible_command"]["action"] in (
        "RECOMMENDATION", "RECOMMENDATION_ACTIVE")
    assert any(r["feasible_command"]["action"] == "RECOMMENDATION"
               for r in recs)
    assert last["supervisor_state"] == "VENTILATING"
    # priced reference did NOT move (recommendation-only, nothing commanded)
    assert last["expected_power_w"]["interval"] == [1.1, 1.8]


def test_s4_commanded_switch_no_anomaly():
    issued = []

    def cb(sid, level, reason, key):
        issued.append((sid, level, reason))
        return f"cmd-{len(issued):06d}"

    cfg = SmartLogicConfig.usl_reference()
    cfg.dispatch_mode = "auto_command"
    cfg.fan_physically_verified = True
    # T_verify is an engineering value (Table 10-4); at dt=5 s the telemetry
    # needs 3 samples for the median to cross 0.12 A, so 15 s is used here
    # (a 10 s window with a 20 s field cadence is the C-04 labelled case).
    cfg.t_verify_s = 15.0
    eng = SmartLogicEngine(cfg=cfg, store=InMemoryStore(), command_callback=cb)
    stream(eng, 2, 3, 0.0, current_a=0.28)               # quiet
    issued_at = None
    rec_issued = None
    for i in range(14):
        rec = eng.process_reading(base_payload(
            shop_id=2, seq=10 + i, temperature_c=28.5, current_a=0.28),
            now=15 + i * 5.0)
        if rec["feasible_command"]["action"] == "ISSUED":
            issued_at = 15 + i * 5.0
            rec_issued = rec
            break
    assert issued and issued_at is not None, "auto mode must issue the command"
    # Problem B: the callback receives the EXECUTABLE PWM level (thermal
    # escalation -> MEDIUM = 1), the record tracks the same level, and the
    # verification target equals it — decision == feasibility == tracking ==
    # queued command.
    assert issued[0][1] == 1
    assert rec_issued["desired_action"]["fan_level"] == 1
    assert rec_issued["feasible_command"]["target_state"]["fan"] == 1
    # the verification cycle armed on the issuing tick targets the same level
    # (record's command_verification is captured before issuance -> idle there)
    assert eng.shops[2].sup.verification["target_fan"] == 1
    assert eng.shops[2].sup.commanded_fan == 1
    # node executes: current steps +0.2 A (direction-consistent with any
    # level > 0; delta 0.2 A >= delta_i_cmd 0.12 A)
    ver_states = []
    for j in range(4):
        rec = eng.process_reading(base_payload(
            shop_id=2, seq=30 + j, current_a=0.48),
            now=issued_at + (j + 1) * 5.0)
        ver_states.append(rec["command_verification"]["state"])
        # commanded switch must never manufacture an anomaly
        assert not (rec["alert_top"]["rule_id"] == "D14"
                    and rec["alert_top"]["severity"] == "WARN")
    assert "VERIFIED" in ver_states
    last = rec
    # repriced for the commanded state: fan MEDIUM (0.66 W = 1.0 W x 66 %)
    # + LED ON (0.5 W) on the shop-2 band [0.6, 1.3] -> [1.76, 2.46]
    assert last["expected_power_w"]["interval"] == \
        pytest.approx([1.76, 2.46])
    assert last["expected_power_w"]["state"] == {"fan": "ON", "led": "ON"}


def test_s5_uncommanded_plus_1w_sustained():
    eng = ref_engine()
    stream(eng, 2, 3, 0.0, current_a=0.28)
    recs = stream(eng, 2, 9, 15.0, current_a=0.49)       # +1.0 W uncommanded
    alarmed = [r for r in recs if r["ewma"]["alarm"]]
    assert alarmed, "persistent +1.0 W must raise the EWMA chart alarm"
    first = alarmed[0]
    warn = [r for r in recs
            if r["alert_top"]["rule_id"] == "D14"
            and r["alert_top"]["severity"] == "WARN"]
    assert warn
    # honest wording: no cause identified
    assert "cause not identified" in warn[0]["alert_top"]["message"]
    tick_index = recs.index(first)
    assert tick_index >= 5        # Table 9-2: exceed at t=5, alarm t=7 (index 6)


def test_s6_single_tick_spike_info_only():
    eng = ref_engine()
    stream(eng, 2, 3, 0.0, current_a=0.28)
    rec = eng.process_reading(base_payload(shop_id=2, seq=10,
                                           current_a=0.73), now=15.0)
    # r = +2.2 W: expectation step fires (2.2 > 1.95)
    assert rec["anomaly_flags"]["step_exp"] is True
    assert not rec["ewma"]["alarm"]                       # chart barely moves
    # after the spike passes, no WARN may persist
    rec2 = eng.process_reading(base_payload(shop_id=2, seq=11,
                                            current_a=0.28), now=20.0)
    assert rec2["alert_top"]["severity"] != "WARN"


def test_s7_mq_event_precautionary_floor():
    cfg = SmartLogicConfig.usl_reference()
    cfg.mq_burn_in_h = 0.0        # deterministic scenario: hardware burned in
    cfg.mq_warmup_s = 60.0
    eng = SmartLogicEngine(cfg=cfg, store=InMemoryStore())
    rt = eng.shops[1]
    # white-box: preload MQ stream history so validity == ok deterministically
    rt.air = MQ135State()
    t0 = 0.0
    for i in range(200):
        rt.air.samples.append((t0 + i * 5.0, 150))
    rt.air.stream_start_ts = t0
    rt.air.last_ts = t0 + 199 * 5.0
    eng.process_reading(base_payload(shop_id=1, seq=1, current_a=0.5,
                                     mq135_raw_adc=150), now=1000.0)
    recs = stream(eng, 1, 30, 1005.0, current_a=0.5, mq135_raw_adc=160)
    assert recs[-1]["air"]["validity"] == "ok"
    assert recs[-1]["air"]["event_active"], "sustained +10-count step -> event"
    mq_alerts = [a for a in recs[-1]["alerts"] if a["rule_id"] in ("D2", "D3")]
    assert mq_alerts and mq_alerts[0]["severity"] == "INFO"
    assert "no concentration claim" in mq_alerts[0]["message"]


def test_s8_sensor_loss_and_conflict():
    eng = ref_engine()
    stream(eng, 2, 2, 0.0, current_a=0.28, temperature_c=24.0)
    stream(eng, 3, 2, 0.0, current_a=0.30, temperature_c=24.0)
    stream(eng, 1, 2, 0.0, current_a=0.50, temperature_c=30.8,
           mq135_raw_adc=150)
    rec1 = eng.process_reading(base_payload(
        shop_id=1, seq=10, current_a=0.50, temperature_c=30.8,
        mq135_raw_adc=150), now=20.0)
    d7 = [a for a in rec1["alerts"] if a["rule_id"] == "D7"]
    assert d7 and "median of valid" in d7[0]["message"]
    # node 2 DHT11 goes silent (NaN -> None): DATA_QUALITY, never normal
    rec2 = eng.process_reading(base_payload(shop_id=2, seq=10,
                                            temperature_c=None,
                                            humidity_pct=None,
                                            current_a=0.28), now=25.0)
    top = rec2["alert_top"]
    assert top["severity"] == "DATA_QUALITY"
    assert "never imputed" in top["message"]


def test_s9_occupancy_inconsistency_uncertain():
    eng = ref_engine()
    stream(eng, 2, 2, 0.0, current_a=0.28, people_in_total=5,
           people_out_total=0, customers=5)
    # counters derived O=5, reported customers=25 -> inconsistent
    rec = eng.process_reading(base_payload(shop_id=2, seq=10,
                                           current_a=0.28,
                                           people_in_total=5,
                                           people_out_total=0,
                                           customers=25), now=15.0)
    assert rec["traffic"]["consistency"] == "inconsistent"
    d16 = [a for a in rec["alerts"] if a["rule_id"] == "D16"]
    assert d16 and d16[0]["severity"] == "INFO"
    assert rec["activity_state"] == "UNCERTAIN"


def test_s10_budget_cannot_support_service():
    eng = ref_engine()
    stream(eng, 2, 2, 0.0, current_a=0.28, temperature_c=28.5)
    eng.shops[2].budget.e_used_wh = 9.8                    # late day
    recs = stream(eng, 2, 14, 10.0, seq=10, temperature_c=28.5,
                  current_a=0.28)
    rec = recs[-1]
    assert rec["feasible_command"]["action"].startswith("BLOCKED")
    assert rec["constraints"]
    s5 = [c for c in rec["constraints"] if c["gate"] == "S5"]
    assert s5 and "remaining=" in s5[0]["reason"]


def test_s11_backend_restart_mid_operation(tmp_path=None):
    from smart_logic.store import SQLiteStore
    import tempfile, os
    db = os.path.join(tempfile.mkdtemp(), "wsn.db")
    cfg = SmartLogicConfig.usl_reference()
    eng = SmartLogicEngine(cfg=cfg, store=SQLiteStore(db))
    stream(eng, 2, 3, 0.0, current_a=0.28, people_in_total=2,
           people_out_total=0)
    eng2 = SmartLogicEngine(cfg=cfg, store=SQLiteStore(db))
    rec = eng2.process_reading(base_payload(shop_id=2, seq=10,
                                            current_a=0.28), now=20.0)
    # envelope correct from first post-restart tick; EWMA cold start
    assert rec["ewma"]["t"] == 1
    assert rec["consistency"] in ("consistent", "inconsistent")
    assert rec["expected_power_w"]["midpoint"] == pytest.approx(1.45)


def test_s12_z1_shadow_outcomes():
    eng = ref_engine()
    # (a) quiet branch then a sustained +0.2 A step: local step fires at onset;
    # the EWMA crosses the Z1 band a few cycles later, within T_assoc=2 of the
    # (persisting) local step -> Z_CORROBORATE (shadow: logged, non-decisional)
    stream(eng, 2, 25, 0.0, current_a=0.20)
    recs = stream(eng, 2, 8, 125.0, current_a=0.40, seq=30)
    states = [r["z1_shadow"]["state"] for r in recs]
    # the sustained step is seen by the shadow channel; whether the EWMA band
    # crossing still associates with a local step (T_assoc=2) decides
    # Z_CORROBORATE vs Z_OUT_OF_BAND_JUMP — both are INFO-only shadow outcomes
    assert "Z_CORROBORATE" in states or "Z_OUT_OF_BAND_JUMP" in states
    assert recs[-1]["z1_shadow"]["decisional"] is False
    # (b) commanded transition kept out of the Z1 window by T_settle
    eng.shops[2].sup.verification = {"awaiting": True, "issued_ts": 165.0,
                                     "command_id": "cmd-x", "target_fan": 1}
    rec2 = eng.process_reading(base_payload(shop_id=2, seq=40,
                                            current_a=0.40), now=167.0)
    assert rec2["z1_shadow"]["state"] == "Z_SILENT"
    # (c) noisy branch: dispersion inflates -> Z_DEGRADED (unit-covered); and a
    # single-cycle spike on a quiet branch cannot manufacture a Z1 jump
    eng2 = ref_engine()
    stream(eng2, 2, 25, 0.0, current_a=0.20)
    rec3 = eng2.process_reading(base_payload(shop_id=2, seq=30,
                                             current_a=0.40), now=130.0)
    assert rec3["z1_shadow"]["state"] == "Z_SILENT"   # absolute checks govern


def test_mq_shop_scoping_owner_decision():
    """RQ-01: only Shop 1 processes MQ-135; Shops 2/3 NOT_INSTALLED."""
    eng = ref_engine()
    rec2 = eng.process_reading(base_payload(shop_id=2, current_a=0.28),
                               now=0.0)
    assert rec2["air"]["validity"] == "not_installed"
    assert rec2["sensor_health"]["mq135"] == "not_installed"
    rec3 = eng.process_reading(base_payload(shop_id=3, current_a=0.30),
                               now=5.0)
    assert rec3["sensor_health"]["mq135"] == "not_installed"
    rec1 = eng.process_reading(base_payload(shop_id=1, current_a=0.5,
                                            mq135_raw_adc=150), now=10.0)
    assert rec1["sensor_health"]["mq135"] != "not_installed"


def test_shadow_default_never_issues_commands():
    """RQ-11: recommendation mode creates zero commands (with a spy callback)."""
    issued = []
    eng = ref_engine()
    eng.command_callback = lambda *a, **k: issued.append(a) or "cmd-x"
    stream(eng, 2, 6, 0.0, temperature_c=33.5, current_a=0.28)   # safety heat
    assert issued == []                       # no physical command in shadow
    # decisions ARE generated with the executable 0..2 scale
    last = eng.process_reading(base_payload(shop_id=2, seq=7,
                                            temperature_c=33.5,
                                            current_a=0.28), now=30.0)
    assert last["desired_action"]["fan_level"] == 2
    assert last["feasible_command"]["action"] in (
        "RECOMMENDATION", "RECOMMENDATION_ACTIVE")
    assert issued == []                       # still zero commands


# ---------------------------------------------------------------------------
# Auto-command dispatch on the two-speed fan scale
# ---------------------------------------------------------------------------
def test_auto_dispatch_safety_heat_issues_level_2():
    """Safety heat dispatches HIGH (2), with all control records aligned."""
    issued = []

    def cb(sid, level, reason, key):
        issued.append((sid, level, reason))
        return "cmd-000001"

    cfg = SmartLogicConfig.usl_reference()
    cfg.dispatch_mode = "auto_command"
    cfg.fan_physically_verified = True
    eng = SmartLogicEngine(cfg=cfg, store=InMemoryStore(), command_callback=cb)
    recs = stream(eng, 2, 14, 0.0, temperature_c=33.5, current_a=0.28)
    assert issued and issued[0][1] == 2, "safety heat must dispatch level 2"
    assert all(lvl == 2 for _, lvl, _ in issued)
    last = recs[-1]
    assert last["desired_action"]["fan_level"] == 2
    assert last["feasible_command"]["target_state"]["fan"] == 2
    # verification cycle tracks the same executable level
    assert eng.shops[2].sup.verification["target_fan"] == 2
    assert eng.shops[2].sup.commanded_fan == 2      # supervisor-tracked level


def test_auto_dispatch_thermal_issues_medium_level_1():
    """Thermal escalation dispatches MEDIUM (1)."""
    issued = []

    def cb(sid, level, reason, key):
        issued.append((sid, level, reason))
        return "cmd-000001"

    cfg = SmartLogicConfig.usl_reference()
    cfg.dispatch_mode = "auto_command"
    cfg.fan_physically_verified = True
    eng = SmartLogicEngine(cfg=cfg, store=InMemoryStore(), command_callback=cb)
    stream(eng, 2, 3, 0.0, current_a=0.28)
    issued_at = None
    for i in range(14):
        rec = eng.process_reading(base_payload(
            shop_id=2, seq=10 + i, temperature_c=28.5, current_a=0.28),
            now=15 + i * 5.0)
        if rec["feasible_command"]["action"] == "ISSUED":
            issued_at = 15 + i * 5.0
            break
    assert issued, "thermal demand must issue a command in auto mode"
    assert issued[0][1] == 1, "MEDIUM must be dispatched as level 1"
    assert eng.shops[2].sup.commanded_fan == 1


def test_auto_dispatch_blocked_decision_never_calls_callback():
    """S10 exhausted budget in AUTO mode: BLOCKED record, callback never
    fires — a blocked decision must never produce an executable command."""
    issued = []

    def cb(sid, level, reason, key):
        issued.append((sid, level, reason))
        return "cmd-000001"

    cfg = SmartLogicConfig.usl_reference()
    cfg.dispatch_mode = "auto_command"
    cfg.fan_physically_verified = True
    eng = SmartLogicEngine(cfg=cfg, store=InMemoryStore(), command_callback=cb)
    stream(eng, 2, 2, 0.0, current_a=0.28, temperature_c=28.5)
    eng.shops[2].budget.e_used_wh = 9.8                    # late day
    recs = stream(eng, 2, 14, 10.0, seq=10, temperature_c=28.5,
                  current_a=0.28)
    assert recs[-1]["feasible_command"]["action"].startswith("BLOCKED")
    assert recs[-1]["constraints"], "block reason must be recorded"
    assert issued == [], "blocked decisions must not create commands"


def test_auto_dispatch_manual_override_blocks_issuance_s3():
    """Failed safety gate S3 (manual override) prevents dispatch."""
    issued = []

    def cb(sid, level, reason, key):
        issued.append((sid, level, reason))
        return "cmd-000001"

    cfg = SmartLogicConfig.usl_reference()
    cfg.dispatch_mode = "auto_command"
    cfg.fan_physically_verified = True
    cfg.manual_override_ttl_s = 3600.0
    eng = SmartLogicEngine(cfg=cfg, store=InMemoryStore(), command_callback=cb)
    stream(eng, 2, 3, 0.0, current_a=0.28)
    eng.notify_manual_command(2, 1, now=20.0)     # operator action, 1 h TTL
    recs = stream(eng, 2, 12, 25.0, seq=10, temperature_c=33.5,
                  current_a=0.28)
    assert any(r["feasible_command"]["action"] == "BLOCKED_S3" for r in recs)
    assert issued == [], "failed gates must prevent dispatch"
    # the manual level is mirrored on the executable scale, not collapsed
    assert eng.shops[2].sup.commanded_fan == 1


def test_auto_dispatch_unverified_fan_blocks_issuance_s4():
    """Failed safety gate S4 (actuator never physically verified) prevents
    dispatch even in auto mode — the MASTER §6.5 rule."""
    issued = []

    def cb(sid, level, reason, key):
        issued.append((sid, level, reason))
        return "cmd-000001"

    cfg = SmartLogicConfig.usl_reference()
    cfg.dispatch_mode = "auto_command"
    cfg.fan_physically_verified = False           # explicit: NOT verified
    eng = SmartLogicEngine(cfg=cfg, store=InMemoryStore(), command_callback=cb)
    recs = stream(eng, 2, 14, 0.0, temperature_c=33.5, current_a=0.28)
    assert any(r["feasible_command"]["action"] == "BLOCKED_S4" for r in recs)
    assert issued == []


def test_manual_command_result_mirrors_executable_level():
    """Node CMD_RESULT applied_fan_level (0..2) is mirrored as-is."""
    eng = ref_engine()
    eng.notify_manual_command(2, 2, now=0.0)
    assert eng.shops[2].sup.commanded_fan == 2
    eng.notify_command_result(2, "cmd-x", "EXECUTED", 2, now=1.0)
    # no verification tracking was armed (manual path), so the mirror remains HIGH.
    assert eng.shops[2].sup.commanded_fan == 2


# ---------------------------------------------------------------------------
# Required vs executable level under an S5 energy-budget shortfall
# (2026-11-25 review): required = demand-derived, executable = Supervisor
# selection after safety + budget evaluation; the record must report the
# shortfall explicitly and the Dashboard-facing recommendation must be the
# EXECUTABLE level.
# ---------------------------------------------------------------------------
def _s5_need_wh(eng, sid, fan_level, led):
    """S5 system requirement (Wh) for one candidate level, computed with the
    engine's own envelope helpers (mirrors the dispatch budget_check)."""
    shops_states = {s: {"env": eng._shop_envelope(s)} for s in eng.shops}
    p_lo, p_hi = budget_mod.system_envelope_for_state(
        shops_states, {sid: (fan_level, led)}, eng.cfg)
    return p_hi * eng.cfg.w_req_h


def _exhaust_budget_between(eng, sid, accept_level, reject_level):
    """White-box budget injection: remaining energy accepts `accept_level`
    but rejects EVERY `reject_level` state at the S5 gate.

    Both bounds use the led=0 (cheapest) variants: rejecting the cheapest
    rejected-level state rejects all its led variants (S5 need is monotonic
    in power), and accepting the cheapest accepted-level state leaves the
    occupancy-preferred led variant affordable too when it fits. This matters
    because during safety heat the Supervisor legitimately prefers an
    affordable HIGH with LED off (safety deficit 0) over MEDIUM with LED on
    (deficit 1) — violations rank above lighting service — so "reject HIGH"
    must cover both LED variants for the scenario to select MEDIUM."""
    need_ok = _s5_need_wh(eng, sid, accept_level, 0)
    need_rej = _s5_need_wh(eng, sid, reject_level, 0)
    assert need_rej > need_ok
    remaining = (need_ok + need_rej) / 2.0
    eng.shops[sid].budget.e_used_wh = eng.cfg.e_usable_wh - remaining
    return remaining


def test_shortfall_safety_heat_executable_medium_auto():
    """Required HIGH (2), budget rejects HIGH but accepts MEDIUM (1)."""
    issued = []

    def cb(sid, level, reason, key):
        issued.append((sid, level, reason))
        return "cmd-000001"

    cfg = SmartLogicConfig.usl_reference()
    cfg.dispatch_mode = "auto_command"
    cfg.fan_physically_verified = True
    eng = SmartLogicEngine(cfg=cfg, store=InMemoryStore(), command_callback=cb)
    # NO quiet baseline: the first hot sample seeds the EMA at 33.5 C so the
    # safety flag (safety_n >= n_env) fires together with escalation — the
    # issuing tick has the SAFETY demand active (required level 2), which is
    # the scenario under test.
    _exhaust_budget_between(eng, 2, accept_level=1, reject_level=2)
    recs = stream(eng, 2, 14, 0.0, temperature_c=33.5,
                  current_a=0.28)                       # safety heat
    rec_issued = next((r for r in recs
                       if r["feasible_command"]["action"] == "ISSUED"), None)
    assert rec_issued is not None, "auto mode must issue the affordable level"
    sec = rec_issued["feasible_command"]
    # executable level selected by the Supervisor after budget evaluation
    assert sec["target_state"]["fan"] == 1
    assert sec["executable_fan_level"] == 1
    assert issued and issued[0][1] == 1, "MEDIUM level 1 dispatched"
    assert eng.shops[2].sup.commanded_fan == 1
    assert rec_issued["command_verification"]["state"] == "idle" or \
        eng.shops[2].sup.verification["target_fan"] == 1
    # required level stays 2, on both record sections, for monitoring
    assert sec["required_fan_level"] == 2
    assert rec_issued["desired_action"]["required_fan_level"] == 2
    # Dashboard-facing actionable recommendation is the EXECUTABLE level
    assert rec_issued["desired_action"]["fan_level"] == 1
    # explicit shortfall: safety/ventilation shortfall, energy-budget reason
    sf = sec["shortfall"]
    assert sf is not None
    assert sf["type"] == "ventilation"
    assert sf["required_fan_level"] == 2 and sf["executable_fan_level"] == 1
    assert sf["reason"] == "energy_budget" and sf["gate"] == "S5"
    assert any(c["gate"] == "S5" and "energy-budget" in c["reason"]
               for c in rec_issued["constraints"])
    # the required HIGH ventilation is NOT described as fully satisfied
    assert sec["violations"][0] != 0
    for r in recs:
        fc = r["feasible_command"]
        if fc.get("required_fan_level") == 2:
            assert fc.get("executable_fan_level") != 2, \
                "no record may present the required HIGH as executable"
            assert fc["violations"][0] != 0


def test_shortfall_safety_heat_executable_medium_shadow():
    """Same shortfall in recommendation-only mode: decisions generated, the
    Dashboard-facing recommendation is the executable 1, no command issued
    (default mode untouched — auto_command stays disabled outside tests)."""
    issued = []
    eng = ref_engine()
    eng.command_callback = lambda *a, **k: issued.append(a) or "cmd-x"
    _exhaust_budget_between(eng, 2, accept_level=1, reject_level=2)
    recs = stream(eng, 2, 14, 0.0, temperature_c=33.5,
                  current_a=0.28)
    last = recs[-1]
    sec = last["feasible_command"]
    assert sec["action"] in ("RECOMMENDATION", "RECOMMENDATION_ACTIVE",
                             "hold")
    assert sec["executable_fan_level"] == 1
    assert sec["required_fan_level"] == 2
    assert sec["shortfall"]["reason"] == "energy_budget"
    assert sec["shortfall"]["gate"] == "S5"
    assert last["desired_action"]["fan_level"] == 1      # Dashboard-facing
    assert last["desired_action"]["required_fan_level"] == 2
    assert issued == []                                  # zero commands


def test_shortfall_all_nonzero_levels_budget_rejected_blocks():
    """Safety heat with a budget too small for ANY nonzero level: OFF is
    hard-gated, MEDIUM/HIGH both S5-rejected -> explicit BLOCKED record,
    executable level None, energy-budget shortfall, and NO fan command."""
    issued = []

    def cb(sid, level, reason, key):
        issued.append((sid, level, reason))
        return "cmd-000001"

    cfg = SmartLogicConfig.usl_reference()
    cfg.dispatch_mode = "auto_command"
    cfg.fan_physically_verified = True
    eng = SmartLogicEngine(cfg=cfg, store=InMemoryStore(), command_callback=cb)
    need_medium = _s5_need_wh(eng, 2, 1, 1)
    floor_need = _s5_need_wh(eng, 2, 0, 0)
    eng.shops[2].budget.e_used_wh = eng.cfg.e_usable_wh - min(need_medium,
                                                              floor_need) / 2.0
    recs = stream(eng, 2, 14, 0.0, temperature_c=33.5,
                  current_a=0.28)
    blocked = [r for r in recs
               if r["feasible_command"]["action"] == "BLOCKED"]
    assert blocked, "decision must be explicitly BLOCKED"
    sec = blocked[-1]["feasible_command"]
    assert sec["executable_fan_level"] is None
    assert sec["required_fan_level"] == 2
    assert sec["shortfall"]["reason"] == "energy_budget"
    assert sec["shortfall"]["gate"] == "S5"
    assert sec["shortfall"]["executable_fan_level"] is None
    assert blocked[-1]["desired_action"]["fan_level"] == 2   # required shown
    assert blocked[-1]["desired_action"]["required_fan_level"] == 2
    assert any(c["gate"] == "S5" for c in blocked[-1]["constraints"])
    assert issued == [], "a blocked decision must never create a command"


# ---------------------------------------------------------------------------
# 2026-11-26 occupancy policy — engine-level scenarios (requirement §7)
# ---------------------------------------------------------------------------
def air_active_engine(t0=1000.0):
    """Shop-1 engine with MQ validity ok; stream mq=160 ticks to raise the
    event (same proven seeding as the S-suite MQ test)."""
    cfg = SmartLogicConfig.usl_reference()
    cfg.mq_burn_in_h = 0.0
    cfg.mq_warmup_s = 60.0
    eng = SmartLogicEngine(cfg=cfg, store=InMemoryStore())
    rt = eng.shops[1]
    rt.air = MQ135State()
    for i in range(200):
        rt.air.samples.append((t0 + i * 5.0, 150))
    rt.air.stream_start_ts = t0
    rt.air.last_ts = t0 + 199 * 5.0
    eng.process_reading(base_payload(shop_id=1, seq=1, current_a=0.5,
                                     customers=0, mq135_raw_adc=150),
                        now=t0 + 1000.0)
    return eng, t0 + 1005.0


def test_occupancy_matrix_end_to_end():
    """0/1/2/3/6/7/10 customers, occupancy alone: required == dashboard-facing
    level == executable level; demand_status carries the validated count."""
    for count, expected in ((0, 0), (1, 1), (2, 1), (3, 1), (6, 1),
                            (7, 2), (10, 2)):
        eng = ref_engine()
        recs = stream(eng, 2, 12, 0.0, current_a=0.28, customers=count,
                      temperature_c=24.0)
        last = recs[-1]
        ds = last["desired_action"]["demand_status"]
        assert ds["occupancy"]["count"] == count
        assert ds["occupancy"]["demand_level"] == expected
        assert ds["occupancy"]["validity"] == "ok"
        assert ds["required_fan_level"] == expected, count
        da = last["desired_action"]
        assert da["required_fan_level"] == expected
        assert da["fan_level"] == expected          # dashboard-facing executable
        assert da["executable_fan_level"] == expected
        assert da["fan_level_shortfall"] is False
        assert da["shortfall_reason"] is None
        assert da["dispatchable"] is True
        assert last["feasible_command"]["executable_fan_level"] == expected


def test_occupancy_missing_never_treated_as_zero():
    eng = ref_engine()
    recs = stream(eng, 2, 6, 0.0, current_a=0.28, customers=None,
                  temperature_c=24.0)
    last = recs[-1]
    ds = last["desired_action"]["demand_status"]["occupancy"]
    assert ds["validity"] == "unavailable"
    assert ds["count"] is None and ds["demand_level"] is None
    assert ds["active"] is False
    assert last["desired_action"]["required_fan_level"] == 0
    assert last["desired_action"]["fan_level_shortfall"] is False


def test_occupancy_inconsistent_holds_last_validated_count():
    eng = ref_engine()
    stream(eng, 2, 2, 0.0, current_a=0.28, customers=4,      # 4 validated
           temperature_c=24.0)
    # counters: (100,0) re-baselines, then +30 confirmed entries -> derived 30
    # vs reported 4 -> mismatch beyond the §6.3 tolerance -> inconsistent
    recs = stream(eng, 2, 4, 10.0, seq=3, current_a=0.28, customers=4,
                  temperature_c=24.0, people_in_total=100, people_out_total=0)
    recs = stream(eng, 2, 2, 30.0, seq=7, current_a=0.28, customers=4,
                  temperature_c=24.0, people_in_total=130, people_out_total=0)
    last = recs[-1]
    assert last["traffic"]["consistency"] == "inconsistent"
    ds = last["desired_action"]["demand_status"]["occupancy"]
    assert ds["validity"] == "held" and ds["count"] == 4
    assert ds["demand_level"] == 1                            # held count drives
    assert last["desired_action"]["required_fan_level"] == 1


def test_occupancy_counter_reset_holds_customers():
    eng = ref_engine()
    stream(eng, 2, 2, 0.0, current_a=0.28, customers=8,      # 8 validated
           temperature_c=24.0, people_in_total=30, people_out_total=10)
    # reboot: cumulative totals DROP (30 -> 2) -> epoch change, not events
    recs = stream(eng, 2, 3, 10.0, seq=3, current_a=0.28, customers=8,
                  temperature_c=24.0, people_in_total=2, people_out_total=0)
    reset_rec = recs[0]                    # reset_detected only on the reset tick
    assert reset_rec["traffic"].get("reset_detected") is True
    ds = reset_rec["desired_action"]["demand_status"]["occupancy"]
    assert ds["validity"] == "held" and ds["count"] == 8      # never zeroed
    assert ds["hold_reason"] == "counter_reset"
    assert reset_rec["desired_action"]["required_fan_level"] == 2
    # the hold persists on later ticks (reason becomes the newest blocker)
    assert recs[-1]["desired_action"]["demand_status"]["occupancy"]["count"] == 8
    assert recs[-1]["desired_action"]["required_fan_level"] == 2


def test_combined_occupancy_and_thermal_is_high():
    eng = ref_engine()
    eng.cfg.dispatch_mode = "auto_command"
    eng.cfg.fan_physically_verified = True
    issued = []
    eng.command_callback = lambda s, l, r, k: issued.append((s, l)) or "cmd-x"
    recs = stream(eng, 2, 14, 0.0, current_a=0.28, customers=4,
                  temperature_c=28.5)
    last = recs[-1]
    ds = last["desired_action"]["demand_status"]
    assert ds["occupancy"]["demand_level"] == 1
    assert ds["thermal"]["active"] is True
    assert ds["active_categories"] == 2
    assert ds["escalation_step_applied"] is True
    assert ds["required_fan_level"] == 2                      # capped at HIGH
    assert last["desired_action"]["fan_level"] == 2
    assert issued and issued[-1][1] == 2


def test_combined_thermal_and_air_is_high():
    eng, t0 = air_active_engine()
    recs = stream(eng, 1, 32, t0, current_a=0.5, customers=0,
                  temperature_c=28.5, mq135_raw_adc=160)
    last = recs[-1]
    assert last["air"]["event_active"] and last["air"]["validity"] == "ok"
    ds = last["desired_action"]["demand_status"]
    assert ds["thermal"]["active"] and ds["air_quality"]["active"]
    assert ds["occupancy"]["active"] is False
    assert ds["active_categories"] == 2
    assert ds["required_fan_level"] == 2                      # escalation step
    assert last["desired_action"]["fan_level"] == 2


def test_combined_occupancy_and_air_is_high():
    eng, t0 = air_active_engine()
    recs = stream(eng, 1, 32, t0, current_a=0.5, customers=4,
                  temperature_c=24.0, mq135_raw_adc=160)
    last = recs[-1]
    ds = last["desired_action"]["demand_status"]
    assert ds["occupancy"]["active"] and ds["air_quality"]["active"]
    assert ds["required_fan_level"] == 2
    assert last["desired_action"]["fan_level"] == 2


def test_combined_all_three_and_safety():
    eng, t0 = air_active_engine()
    recs = stream(eng, 1, 32, t0, current_a=0.5, customers=8,
                  temperature_c=28.5, mq135_raw_adc=160)
    last = recs[-1]
    ds = last["desired_action"]["demand_status"]
    assert ds["active_categories"] == 3
    assert ds["base_required_level"] == 2
    assert ds["escalation_step_applied"] is False             # capped at 2
    assert ds["required_fan_level"] == 2
    # safety heat forces HIGH with occupancy present
    eng2, t1 = air_active_engine()
    recs2 = stream(eng2, 1, 32, t1, current_a=0.5, customers=8,
                   temperature_c=33.5, mq135_raw_adc=160)
    ds2 = recs2[-1]["desired_action"]["demand_status"]
    assert ds2["safety_heat"]["active"] is True
    assert ds2["required_fan_level"] == 2
    assert recs2[-1]["desired_action"]["fan_level"] == 2


def test_air_warmup_makes_no_fabricated_demand():
    eng = ref_engine()                                        # cold MQ: warmup
    recs = stream(eng, 1, 4, 0.0, current_a=0.5, customers=0,
                  mq135_raw_adc=2500)
    last = recs[-1]
    assert last["air"]["validity"] in ("warmup", "burn_in", "ok", "untrusted")
    ds = last["desired_action"]["demand_status"]["air_quality"]
    assert ds["active"] is False and ds["demand_level"] == 0
    assert last["desired_action"]["required_fan_level"] == 0


def test_air_invalid_readings_make_no_fabricated_demand():
    eng = ref_engine()
    recs = stream(eng, 1, 4, 0.0, current_a=0.5, customers=0,
                  mq135_raw_adc=None)                         # missing on MQ shop
    last = recs[-1]
    ds = last["desired_action"]["demand_status"]["air_quality"]
    assert ds["active"] is False and ds["demand_level"] == 0
    assert last["desired_action"]["required_fan_level"] == 0


# ---------------------------------------------------------------------------
# Per-level energy budgeting: S5 distinguishes OFF / MEDIUM / HIGH, and the
# budget-ladder scenarios dispatch the strongest AFFORDABLE level (§5/§7).
# ---------------------------------------------------------------------------
def _need(eng, sid, fan, led=0):
    return _s5_need_wh(eng, sid, fan, led)


def test_s5_distinguishes_modeled_costs_of_medium_and_high():
    eng = ref_engine()
    n_medium, n_high = _need(eng, 2, 1), _need(eng, 2, 2)
    assert n_high - n_medium == pytest.approx(eng.cfg.fan_power_w(2)
                                               - eng.cfg.fan_power_w(1))
    assert n_high > n_medium  # S5 distinguishes the two running levels


def test_budget_ladder_permits_high():
    """Fresh budget, 8 customers: HIGH is affordable and dispatched."""
    eng = ref_engine()
    eng.cfg.dispatch_mode = "auto_command"
    eng.cfg.fan_physically_verified = True
    issued = []
    eng.command_callback = lambda s, l, r, k: issued.append((s, l)) or "cmd-x"
    recs = stream(eng, 2, 12, 0.0, current_a=0.28, customers=8,
                  temperature_c=24.0)
    last = recs[-1]
    assert last["feasible_command"]["executable_fan_level"] == 2
    assert last["feasible_command"]["outcome"] == "OK"
    assert issued and issued[-1][1] == 2
    assert last["desired_action"]["fan_level_shortfall"] is False


def test_budget_ladder_permits_off_only():
    """Below the minimum MEDIUM requirement with no safety heat: OFF is the executable
    level; the unmet occupancy demand is reported, never dispatched."""
    eng = ref_engine()
    eng.cfg.dispatch_mode = "auto_command"
    eng.cfg.fan_physically_verified = True
    issued = []
    eng.command_callback = lambda s, l, r, k: issued.append((s, l)) or "cmd-x"
    eng.shops[2].budget.e_used_wh = eng.cfg.e_usable_wh - (
        _need(eng, 2, 0) + _need(eng, 2, 1)) / 2.0
    recs = stream(eng, 2, 12, 0.0, current_a=0.28, customers=8,
                  temperature_c=24.0)
    last = recs[-1]
    sec = last["feasible_command"]
    assert sec["outcome"] == "ENERGY_SHED"
    assert sec["executable_fan_level"] == 0
    assert sec["shortfall"]["reason"] == "energy_budget"
    assert sec["violations"][3] > 0        # occupancy under-ventilation deficit
    assert last["desired_action"]["fan_level"] == 0
    assert last["desired_action"]["fan_level_shortfall"] is True
    # the fan stays OFF; a LED-state command may still be issued (commanded
    # led 1 -> 0), but no nonzero fan level is ever dispatched
    assert all(level == 0 for _, level in issued)


def test_acs712_measured_energy_accounting_vs_candidate_estimates():
    """Consumption history integrates the ACS712-based system power; the S5
    candidate costs stay envelope estimates, independent of measurements."""
    eng_a = ref_engine()
    recs_a = stream(eng_a, 2, 4, 0.0, current_a=0.28, customers=0,
                    temperature_c=24.0)
    eng_b = ref_engine()
    recs_b = stream(eng_b, 2, 4, 0.0, current_a=0.60, customers=0,
                    temperature_c=24.0)
    ra, rb = recs_a[-1], recs_b[-1]
    assert ra["measured_power_w"]["value"] == pytest.approx(5.0 * 0.28)
    assert rb["measured_power_w"]["value"] == pytest.approx(5.0 * 0.60)
    assert ra["measured_power_w"]["current_a"] == 0.28
    # measured current drives the consumption history
    assert rb["energy"]["e_used_wh"] > ra["energy"]["e_used_wh"]
    # ... while the S5 candidate need is an envelope estimate, measurement-independent
    assert _need(eng_a, 2, 2) == _need(eng_b, 2, 2)
    prov = ra["energy"]["p_sys_provenance"]
    assert prov["nodes"][2] == "measured"          # ACS712-backed node power
    assert prov["gateways"] == "state_model_estimate"
    assert all(v == "estimate" for k, v in prov["nodes"].items() if k != 2)


def test_occupancy_nonzero_startup_baseline_after_backend_restart():
    """Requirement F — a fresh Backend observes a Node whose cumulative IR
    counters are already nonzero (100 in / 92 out) with 8 customers reported.
    The derived occupancy must anchor to the accepted reported count (8, not
    0), keep tracking validated deltas (9 after one entry) and keep the
    fan-policy demand HIGH while customers reporting is missing."""
    eng = ref_engine()
    recs = stream(eng, 2, 2, 0.0, current_a=0.28, customers=8,
                  temperature_c=24.0, people_in_total=100, people_out_total=92)
    ds = recs[-1]["desired_action"]["demand_status"]
    assert ds["occupancy"]["count"] == 8 and ds["occupancy"]["validity"] == "ok"
    assert ds["occupancy"]["source"] == "reported"
    assert recs[-1]["traffic"]["occupancy_derived"] == 8    # anchored, not 0
    assert recs[-1]["traffic"]["consistency"] == "consistent"
    assert ds["required_fan_level"] == 2                    # 8 -> HIGH demand
    # next packets without a valid customers field: derived fallback continues
    recs2 = stream(eng, 2, 2, 10.0, seq=3, current_a=0.28, customers=None,
                   temperature_c=24.0, people_in_total=101, people_out_total=92)
    last = recs2[-1]
    assert last["traffic"]["occupancy_derived"] == 9        # anchor + deltas
    ds2 = last["desired_action"]["demand_status"]
    assert ds2["occupancy"]["count"] == 9
    assert ds2["occupancy"]["source"] == "derived"
    assert ds2["occupancy"]["demand_level"] == 2
    assert ds2["required_fan_level"] == 2                   # demand preserved
    da = last["desired_action"]
    assert da["required_fan_level"] == 2
    assert da["fan_level"] == 2                             # dashboard-facing
    assert da["fan_level_shortfall"] is False
    assert da["dispatchable"] is True
