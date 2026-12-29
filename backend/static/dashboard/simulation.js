/* simulation.js — DEMO MODE simulation provider (Phase 1, 2026-10-22).
   Generates plausible, bounded, internally consistent readings for the three
   real shops entirely in the browser and emits the SAME view-model contract
   as the REAL adapter (api.js). Isolation guarantees:
     - no fetch/network calls for data, no DB writes, no hardware commands;
     - simulated alert rule ids are prefixed "SIM-" so they can never be
       mistaken for real Smart Logic alerts;
     - every consumer renders the persistent DEMO banner while active.

   Documented simulation assumptions (NOT verified sensor behavior):
     - node bus fixed at 5.0 V  ->  power_w = 5.0 x current_a (mirrors the
       project's owner binding V_BUS = 5.0);
     - current bounded to ACS712-20A-plausible magnitudes (<= 21 A);
     - MQ-135 exists on Shop 1 only (Shops 2/3 are NOT_INSTALLED);
     - cumulative people counters are simulated and clearly labelled. */

import { SHOP_IDS, SHOP_NAMES, emit, state } from './core.js';

const TICK_MS = 2500;
const HISTORY_MAX = 120;          // bounded per-shop history
const FRESH_THRESHOLD_S = 30;     // mirrors backend dashboard summary

const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));
const walk = (v, step, lo, hi) => clamp(v + (Math.random() * 2 - 1) * step, lo, hi);

/* Per-shop walk seeds (plausible indoor retail ranges). */
function seedShop(shopId) {
  return {
    shopId,
    name: SHOP_NAMES[shopId],
    temperatureC: 26.5 + shopId * 0.9 + Math.random(),
    humidityPct: 48 + shopId * 2 + Math.random() * 3,
    currentA: [2.4, 1.7, 3.0][shopId - 1] + Math.random() * 0.3,
    mq135RawAdc: 640 + Math.random() * 60,   // shop 1 only
    customers: Math.floor(Math.random() * 6),
    peopleInTotal: 0,
    peopleOutTotal: 0,
    nodeOnline: true,
    receivedAt: Math.floor(Date.now() / 1000),
    sequenceNumber: Math.floor(Math.random() * 60000) + 1,
  };
}

function seedAlerts() {
  const now = Math.floor(Date.now() / 1000);
  const mk = (id, shopId, ruleId, severity, status, message, ageS, extra = {}) => ({
    id, shopId, ruleId, severity, status, message,
    firstSeenTs: now - ageS - 90, lastSeenTs: now - ageS,
    occurrences: extra.occurrences ?? 1,
    acknowledgedAt: status !== 'active' ? now - ageS + 30 : null,
    resolvedAt: status === 'resolved' ? now - ageS + 120 : null,
    simulated: true,
  });
  return [
    mk(9001, 1, 'SIM-TEMP-HIGH', 'WARN', 'active',
       'Simulated: temperature above the comfort band for 3 consecutive ticks', 40, { occurrences: 2 }),
    mk(9002, 3, 'SIM-HUMIDITY-LOW', 'WARN', 'acknowledged',
       'Simulated: relative humidity below the configured band (dry air)', 300),
    mk(9003, 1, 'SIM-CURRENT-SPIKE', 'CRITICAL', 'active',
       'Simulated: electrical current exceeded the simulated load envelope', 12),
    mk(9004, 2, 'SIM-DATA-GAP', 'DATA_QUALITY', 'active',
       'Simulated: readings paused mid-episode; freshness degraded', 90),
    mk(9005, 1, 'SIM-AIR-EVENT', 'INFO', 'resolved',
       'Simulated: MQ-135 raw-ADC rise episode opened and closed (uncalibrated)', 900),
  ];
}

class SimulationProvider {
  constructor() {
    this.timer = null;
    this.runState = 'STOPPED';       // STOPPED | RUNNING | PAUSED
    this.scenario = 'normal';
    this.shops = new Map(SHOP_IDS.map((id) => [id, seedShop(id)]));
    this.history = new Map(SHOP_IDS.map((id) => [id, []]));
    this.alerts = [];
    this.commands = [];              // simulated command lifecycle records
    this.tickCount = 0;
    this.frozenReceivedAt = null;    // used by the stale scenario
  }

  /* ------------------------------ controls ------------------------------ */
  start() {
    if (this.runState === 'RUNNING') return;
    this.runState = 'RUNNING';
    if (this.scenario === 'alerts' && this.alerts.length === 0) this.alerts = seedAlerts();
    this.schedule();
    this.emitState();
  }
  pause() {
    if (this.runState !== 'RUNNING') return;
    this.runState = 'PAUSED';
    clearTimeout(this.timer);
    this.timer = null;
    this.emitState();
  }
  resume() {
    if (this.runState !== 'PAUSED') return;
    this.runState = 'RUNNING';
    this.schedule();
    this.emitState();
  }
  reset() {
    // Predictable reset: re-seed values, clear history/alerts/commands and
    // counters, return scenario to Normal, keep current run state.
    this.shops = new Map(SHOP_IDS.map((id) => [id, seedShop(id)]));
    this.history = new Map(SHOP_IDS.map((id) => [id, []]));
    this.alerts = [];
    this.commands = [];
    this.tickCount = 0;
    this.frozenReceivedAt = null;
    if (this.scenario !== 'normal') {
      this.scenario = 'normal';
      emit('scenario:changed', 'normal');
    }
    this.emitState();
  }
  setScenario(scenario) {
    this.scenario = scenario;
    if (scenario === 'alerts') {
      // Predictable: selecting "Simulated alert records" always loads the
      // representative simulated set (all rule ids are SIM-* prefixed).
      this.alerts = seedAlerts();
    } else if (scenario === 'empty_history') {
      for (const id of SHOP_IDS) this.history.set(id, []);
    } else if (scenario === 'offline') {
      this.shops.get(3).nodeOnline = false;
      this.pushOfflineAlert();
    } else if (scenario === 'normal') {
      for (const s of this.shops.values()) s.nodeOnline = true;
    }
    this.emitState();
  }
  schedule() {
    clearTimeout(this.timer);
    this.timer = setTimeout(() => this.tick(), TICK_MS);
  }

  /* -------------------------------- tick -------------------------------- */
  tick() {
    if (this.runState !== 'RUNNING') return;
    this.tickCount += 1;
    const nowS = Math.floor(Date.now() / 1000);

    for (const id of SHOP_IDS) {
      const s = this.shops.get(id);
      s.sequenceNumber = (s.sequenceNumber % 65535) + 1;
      s.temperatureC = walk(s.temperatureC, 0.22, 21.0, 34.0);
      s.humidityPct = walk(s.humidityPct, 0.7, 36, 70);
      s.currentA = walk(s.currentA, 0.14, 0.5, 5.6);

      if (id === 1) s.mq135RawAdc = Math.round(walk(s.mq135RawAdc, 16, 120, 1600));

      /* occupancy: occasional entry/exit events; cumulative counters grow */
      if (Math.random() < 0.35) {
        const entering = Math.random() < 0.55;
        const n = 1 + Math.floor(Math.random() * 2);
        s.customers = clamp(s.customers + (entering ? n : -n), 0, 14);
        if (entering) s.peopleInTotal += n; else s.peopleOutTotal += n;
      }

      /* scenarios */
      if (this.scenario === 'offline' && id === 3) s.nodeOnline = false;
      if (this.scenario === 'stale' && id === 3) {
        this.frozenReceivedAt = this.frozenReceivedAt || nowS - FRESH_THRESHOLD_S - 5;
        s.receivedAt = this.frozenReceivedAt;              // timestamps frozen
      } else {
        s.receivedAt = nowS;
      }

      /* history (bounded; empty_history scenario keeps buffers cleared) */
      if (this.scenario !== 'empty_history') {
        const buf = this.history.get(id);
        buf.push(this.readingVM(s, nowS));
        while (buf.length > HISTORY_MAX) buf.shift();
      }
    }

    /* auto-generate occasional simulated threshold alerts in Normal mode */
    if (this.scenario === 'normal' && Math.random() < 0.06) {
      this.pushAutoAlert();
    }

    /* advance simulated command lifecycle */
    this.advanceCommands(nowS);

    this.emitState();
    this.schedule();
  }

  pushAutoAlert() {
    const shopIds = SHOP_IDS;
    const sid = shopIds[Math.floor(Math.random() * shopIds.length)];
    const templates = [
      { ruleId: 'SIM-TEMP-HIGH', severity: 'WARN', message: 'Simulated: temperature crossed the simulated comfort ceiling' },
      { ruleId: 'SIM-HUMIDITY-LOW', severity: 'WARN', message: 'Simulated: humidity below the simulated band floor' },
      { ruleId: 'SIM-OCCUPANCY-PEAK', severity: 'INFO', message: 'Simulated: occupancy reached the simulated peak band' },
    ];
    const t = templates[Math.floor(Math.random() * templates.length)];
    const nowS = Math.floor(Date.now() / 1000);
    const existing = this.alerts.find((a) => a.ruleId === t.ruleId && a.shopId === sid && a.status !== 'resolved');
    if (existing) {
      existing.lastSeenTs = nowS;
      existing.occurrences += 1;
    } else {
      this.alerts.unshift({
        id: 9000 + Math.floor(Math.random() * 100000),
        shopId: sid, ruleId: t.ruleId, severity: t.severity, status: 'active',
        message: t.message, firstSeenTs: nowS, lastSeenTs: nowS,
        occurrences: 1, acknowledgedAt: null, resolvedAt: null, simulated: true,
      });
    }
    if (this.alerts.length > 40) this.alerts.pop();
  }

  pushOfflineAlert() {
    const nowS = Math.floor(Date.now() / 1000);
    const existing = this.alerts.find((a) => a.ruleId === 'SIM-NODE-OFFLINE' && a.shopId === 3 && a.status === 'active');
    if (existing) { existing.lastSeenTs = nowS; return; }
    this.alerts.unshift({
      id: 9000 + Math.floor(Math.random() * 100000),
      shopId: 3, ruleId: 'SIM-NODE-OFFLINE', severity: 'CRITICAL', status: 'active',
      message: 'Simulated: Shop 3 node reported OFFLINE (simulated gateway transition)',
      firstSeenTs: nowS, lastSeenTs: nowS, occurrences: 1,
      acknowledgedAt: null, resolvedAt: null, simulated: true,
    });
  }

  /* --------------------- simulated command lifecycle --------------------- */
  requestFanLevel(shopId, fanLevel) {
    // DEMO ONLY: creates a simulated command that advances over ticks.
    // Never touches the real control API or hardware.
    const nowS = Math.floor(Date.now() / 1000);
    const cmd = {
      command_id: `sim-cmd-${String(this.commands.length + 1).padStart(4, '0')}`,
      shop_id: shopId, command_type: 'SET_FAN_LEVEL', fan_level: fanLevel,
      status: 'PENDING', applied_fan_level: null, error: '',
      issued_at: nowS, created_at: nowS, dispatched_at: null, completed_at: null,
      simulated: true,
      _advanceAt: nowS + 2,        // PENDING -> DISPATCHED after ~2 ticks
      _executeAt: nowS + 4,        // DISPATCHED -> EXECUTED/FAILED after ~4
    };
    this.commands.unshift(cmd);
    const fan = this.shops.get(shopId);
    fan.requestedLevel = fanLevel;
    fan.requestedAt = nowS;
    fan.requestedCommandId = cmd.command_id;
    this.emitState();
    return cmd;
  }

  advanceCommands(nowS) {
    for (const c of this.commands) {
      if (c.status === 'PENDING' && nowS >= c._advanceAt) {
        c.status = 'DISPATCHED';
        c.dispatched_at = nowS;
      } else if (c.status === 'DISPATCHED' && nowS >= c._executeAt) {
        // ~10% simulated failure so FAILED handling stays inspectable.
        if (Math.random() < 0.10) {
          c.status = 'FAILED';
          c.error = 'Simulated node execution failure (demo scenario)';
          c.completed_at = nowS;
        } else {
          c.status = 'EXECUTED';
          c.applied_fan_level = c.fan_level;
          c.completed_at = nowS;
          const s = this.shops.get(c.shop_id);
          s.confirmedLevel = c.fan_level;
          s.confirmedAt = nowS;
          s.fanLevel = c.fan_level;
        }
      }
    }
    this.commands = this.commands.slice(0, 30);
  }

  acknowledgeAlert(alertId) {
    const a = this.alerts.find((x) => x.id === alertId && x.status === 'active');
    if (!a) return false;
    a.status = 'acknowledged';
    a.acknowledgedAt = Math.floor(Date.now() / 1000);
    this.emitState();
    return true;
  }
  resolveAlert(alertId) {
    const a = this.alerts.find((x) => x.id === alertId && (x.status === 'active' || x.status === 'acknowledged'));
    if (!a) return false;
    a.status = 'resolved';
    a.resolvedAt = Math.floor(Date.now() / 1000);
    this.emitState();
    return true;
  }

  /* ---------------------------- view-model map --------------------------- */
  readingVM(s, nowS) {
    const missing = this.scenario === 'missing_field' && s.shopId === 2;
    const invalid = this.scenario === 'invalid_value' && s.shopId === 3;
    const currentA = invalid ? -0.72 : s.currentA;   // negative = invalid path
    return {
      ts: s.receivedAt,
      receivedAt: s.receivedAt,
      sequenceNumber: s.sequenceNumber,
      temperatureC: { v: round1(s.temperatureC), valid: true },
      humidityPct: missing ? { v: null, valid: false } : { v: round1(s.humidityPct), valid: true },
      currentA: { v: invalid ? currentA : round2(currentA), valid: !invalid },
      powerW: invalid ? { v: null, valid: false } : { v: round2(5.0 * currentA), valid: true },
      mq135: s.shopId === 1 ? { state: 'OK', v: Math.round(s.mq135RawAdc) } : { state: 'NOT_INSTALLED' },
      customers: s.customers,
      peopleInTotal: s.peopleInTotal,
      peopleOutTotal: s.peopleOutTotal,
      fanLevel: s.fanLevel ?? null,
    };
  }

  snapshot() {
    const nowS = Math.floor(Date.now() / 1000);
    const shops = {};
    for (const id of SHOP_IDS) {
      const s = this.shops.get(id);
      const buf = this.history.get(id);
      const age = nowS - s.receivedAt;
      const offline = this.scenario === 'offline' && id === 3;
      const recommended = demoFanRecommendation(s.temperatureC, s.customers);
      const smartPending = this.scenario === 'pending_integration';
      const lastStatusEvent = offline
        ? { status: 'OFFLINE', event_at: s.receivedAt - 40, stored_at: s.receivedAt - 40 }
        : { status: 'ONLINE', event_at: s.receivedAt - 20, stored_at: s.receivedAt - 20 };
      shops[id] = {
        shopId: id, name: s.name,
        dataState: offline ? 'NO_DATA' : (age > FRESH_THRESHOLD_S ? 'STALE' : 'RECENT'),
        readingAgeSeconds: age,
        nodeOnline: offline ? false : true,
        lastNodeStatus: lastStatusEvent,
        reading: this.readingVM(s, nowS),
        history: buf.slice(),
        fan: {
          recommendedLevel: smartPending ? null : recommended.level,
          recommendedReason: smartPending ? null : recommended.reason,
          recommendedPwm: smartPending ? null : recommended.pwm,
          recommendedRule: smartPending ? null : recommended.rule,
          mode: smartPending ? null : 'recommendation_only',   // mirrors shadow default
          requestedLevel: s.requestedLevel ?? null,
          requestedAt: s.requestedAt ?? null,
          requestedCommandId: s.requestedCommandId ?? null,
          confirmedLevel: s.confirmedLevel ?? null,
          confirmedAt: s.confirmedAt ?? null,
          commands: this.commands.filter((c) => c.shop_id === id).map(stripPrivate),
          integrationPending: smartPending,
          simulatedLifecycle: true,
        },
        occupancy: demoOccupancyVM(s, buf, nowS, smartPending),
        fanLogic: demoFanLogicVM(s, smartPending),
        ormax: demoOrmaxVM(s, smartPending),
        power: demoPowerVM(s, id, smartPending),
        smartLogic: {
          available: !smartPending,
          integrationPending: smartPending,
          supervisorState: smartPending ? null : 'NORMAL',
          health: smartPending ? null : {
            dht11: 'ok', acs712: 'ok', mq135: id === 1 ? 'ok' : 'not_installed',
            ir_pair: 'ok',
          },
          commandedFan: smartPending ? null : null,  // shadow mode: engine issues no commands
          ewmaT: smartPending ? null : round2(s.temperatureC),
          ewmaZ: smartPending ? null : 0.2,
          eUsedWh: smartPending ? null : round2(5.0 * s.currentA * (this.tickCount * (TICK_MS / 1000)) / 3600),
          latestDecision: smartPending ? null : {
            id: this.tickCount, shop_id: id, tick_ts: nowS, created_at: nowS,
            decision: {
              activity_state: s.customers > 8 ? 'HIGH' : (s.customers > 2 ? 'MEDIUM' : 'LOW'),
              air: { validity: id === 1 ? 'valid' : 'not_installed', z: id === 1 ? 0.3 : null },
              comfort: { temperature_c: round1(s.temperatureC), humidity_pct: round1(s.humidityPct) },
              power: { current_a: round2(s.currentA), power_w: round2(5.0 * s.currentA) },
              recommended_fan: recommended.level,
              recommended_fan_reason: recommended.reason,
              simulated: true,
            },
          },
        },
      };
    }
    return {
      generatedAt: nowS,
      source: 'DEMO',
      apiHealthy: null,          // irrelevant in demo; UI shows simulation chip
      shops,
      alerts: this.alerts.slice(),
      commands: this.commands.map(stripPrivate),
      processing: {
        simulated: true,
        ledger: { PROCESSED: this.tickCount * 3, PENDING: 0, FAILED: 0, RETRY_PENDING: 0, DEAD: 0 },
        alerts: { active: this.alerts.filter((a) => a.status === 'active').length },
      },
    };
  }

  emitState() {
    state.simState = this.runState;
    state.simTickCount = this.tickCount;
    state.simReadingCount = this.tickCount * 3;
    emit('sim:state', {
      runState: this.runState, tickCount: this.tickCount,
      readingCount: this.tickCount * 3, scenario: this.scenario,
    });
    if (this.runState !== 'STOPPED') emit('snapshot', this.snapshot());
  }
}

function stripPrivate(c) {
  const { _advanceAt, _executeAt, ...rest } = c;
  return rest;
}
function round1(v) { return Math.round(v * 10) / 10; }
function round2(v) { return Math.round(v * 100) / 100; }

/* Simulated Automatic-Fan-Logic recommendation on the REAL 0..2 scale,
   derived from the exact baseline rules evaluated on the simulated inputs
   (temperature + current occupancy). Clearly a simulation aid — the
   authoritative engine lives in the backend; DEMO never calls it. */
function demoFanRecommendation(tempC, customers) {
  if (tempC >= 30 || customers >= 6) {
    const dueTo = tempC >= 30 && customers >= 6 ? 'temperature and occupancy'
      : tempC >= 30 ? 'temperature' : 'occupancy';
    return { level: 2, pwm: 1023, rule: 'HIGH',
             reason: `Simulated HIGH: ${dueTo} threshold reached (>= 30 °C or >= 6 customers)` };
  }
  if (tempC < 25 && customers <= 2) {
    return { level: 0, pwm: 0, rule: 'OFF',
             reason: 'Simulated OFF: temperature < 25 °C and <= 2 customers' };
  }
  return { level: 1, pwm: 675, rule: 'MEDIUM',
           reason: 'Simulated MEDIUM: neither HIGH nor OFF conditions satisfied' };
}

export const simulation = new SimulationProvider();

/* =====================================================================
   DEMO Occupancy Intelligence + Automatic Fan Logic view-models.
   BROWSER-LOCAL ONLY: computed from the simulated history with the same
   documented rules the backend modules implement, so the UI states can be
   inspected without hardware. Every value is labelled simulated by the
   pages (SIM badges); nothing here ever calls an API, writes storage or
   touches hardware. Missing/insufficient windows render UNAVAILABLE —
   they are never zero-filled. */

const DEMO_STALE_S = 30;

function classifyTraffic(avg) {
  if (avg === null || avg === undefined) return 'UNAVAILABLE';
  if (avg <= 2) return 'QUIET';
  if (avg <= 5) return 'MODERATE';
  return 'BUSY';
}

function demoOccupancyVM(s, history, nowS, smartPending) {
  const vm = {
    simulated: true,
    available: !smartPending && history.length > 0,
    current: null, dataStatus: 'NO_DATA', lastUpdated: null,
    avg5m: null, avg15m: null, avg1h: null,
    min1h: null, max1h: null,
    entries15m: null, exits15m: null, net15m: null,
    entries5m: null, exits5m: null,
    trafficStatus: 'UNAVAILABLE',
    trend: { direction: 'UNAVAILABLE', slopePerMinute: null, reliable: false },
    forecast: { value: null, method: 'UNAVAILABLE', reliable: false,
                generatedAt: null },
    peak: { active: false, startedAt: null, maxOccupancy: null },
    note: 'DEMO MODE: simulated occupancy analytics computed in the browser',
  };
  if (!vm.available) return vm;
  const age = nowS - s.receivedAt;
  vm.current = s.customers;
  vm.dataStatus = age > DEMO_STALE_S ? 'STALE' : 'RECENT';
  vm.lastUpdated = s.receivedAt;

  const within = (wS) => history.filter((h) => (nowS - (h.receivedAt || h.ts)) <= wS);
  const occs = (wS) => within(wS)
    .map((h) => h.customers).filter((c) => c !== null && c !== undefined);
  const mean = (arr) => (arr.length
    ? arr.reduce((a, b) => a + b, 0) / arr.length : null);

  const o5 = occs(300); const o15 = occs(900); const o1h = occs(3600);
  vm.avg5m = o5.length >= 3 ? mean(o5) : null;
  vm.avg15m = o15.length >= 5 ? mean(o15) : null;
  vm.avg1h = o1h.length >= 10 ? mean(o1h) : null;
  vm.min1h = o1h.length >= 10 ? Math.min(...o1h) : null;
  vm.max1h = o1h.length >= 10 ? Math.max(...o1h) : null;
  vm.trafficStatus = classifyTraffic(vm.avg5m);

  /* counter deltas from the simulated cumulative counters (valid deltas
     only; a reset clears the window exactly like the backend) */
  const deltas = (wS) => {
    const rows = within(wS);
    let e = 0; let x = 0; let ok = rows.length > 0;
    let prevIn = null; let prevOut = null;
    for (const r of rows) {
      if (r.peopleInTotal === null || r.peopleOutTotal === null ||
          r.peopleInTotal === undefined || r.peopleOutTotal === undefined) { ok = false; break; }
      if (prevIn !== null && (r.peopleInTotal < prevIn || r.peopleOutTotal < prevOut)) { ok = false; break; }
      if (prevIn !== null) { e += r.peopleInTotal - prevIn; x += r.peopleOutTotal - prevOut; }
      prevIn = r.peopleInTotal; prevOut = r.peopleOutTotal;
    }
    return ok ? { e, x } : null;
  };
  const d5 = deltas(300); const d15 = deltas(900);
  vm.entries5m = d5 ? d5.e : null;
  vm.exits5m = d5 ? d5.x : null;
  vm.entries15m = d15 ? d15.e : null;
  vm.exits15m = d15 ? d15.x : null;
  vm.net15m = (d15 && o15.length >= 5) ? d15.e - d15.x : null;

  /* trend: linear slope over the 5-minute window (persons/minute) */
  const pts = within(300)
    .map((h) => ({ t: h.receivedAt || h.ts, c: h.customers }))
    .filter((p) => p.c !== null && p.c !== undefined);
  if (pts.length >= 3 && (pts[pts.length - 1].t - pts[0].t) >= 120000 / 1000) {
    const t0 = pts[0].t;
    const n = pts.length;
    const mx = pts.reduce((a, p) => a + (p.t - t0) / 60, 0) / n;
    const my = pts.reduce((a, p) => a + p.c, 0) / n;
    const denom = pts.reduce((a, p) => a + ((p.t - t0) / 60 - mx) ** 2, 0);
    const slope = denom > 0
      ? pts.reduce((a, p) => a + (((p.t - t0) / 60 - mx) * (p.c - my)), 0) / denom
      : 0;
    vm.trend = {
      direction: slope >= 0.10 ? 'INCREASING' : slope <= -0.10 ? 'DECREASING' : 'STABLE',
      slopePerMinute: Math.round(slope * 1000) / 1000,
      reliable: true,
    };
  }

  /* forecast: counter-based when deltas exist, trend-based fallback */
  if (vm.current !== null && age <= DEMO_STALE_S) {
    if (d5) {
      vm.forecast = {
        value: Math.max(0, vm.current + d5.e - d5.x),
        method: 'COUNTER_BASED', reliable: true, generatedAt: nowS,
      };
    } else if (vm.trend.reliable) {
      vm.forecast = {
        value: Math.max(0, Math.round(vm.current + vm.trend.slopePerMinute * 5)),
        method: 'TREND_BASED', reliable: true, generatedAt: nowS,
      };
    }
  }

  /* active peak: same hysteresis rule applied to the simulated series */
  let high = 0; let low = 0; let qualStart = null; let maxOcc = null;
  for (const p of pts) {
    if (p.c >= 6) { high += 1; if (high === 1) qualStart = p.t; low = 0; }
    else if (p.c <= 4) { low += 1; high = 0; }
    else { high = 0; low = 0; qualStart = null; }
    if (high >= 3) maxOcc = maxOcc === null ? p.c : Math.max(maxOcc, p.c);
  }
  if (high >= 3) {
    vm.peak = { active: true, startedAt: qualStart, maxOccupancy: maxOcc };
  }
  return vm;
}

function demoFanLogicVM(s, smartPending) {
  const vm = {
    simulated: true,
    available: !smartPending,
    decisionStatus: smartPending ? 'UNAVAILABLE' : 'VALID',
    unavailableReason: smartPending ? 'pending integration (simulated)' : null,
    temperature: smartPending ? null : round1(s.temperatureC),
    temperatureValid: !smartPending,
    temperatureAgeSeconds: smartPending ? null : 0,
    occupancy: smartPending ? null : s.customers,
    occupancyValidity: smartPending ? null : 'reported',
    occupancySource: smartPending ? null : 'reported',
    matchedRule: null, recommendedLevel: null, recommendedPwm: null,
    reason: null, generatedAt: null,
    executionMode: smartPending ? null : 'RECOMMENDATION_ONLY',
    dataSource: 'SIMULATION',
    hysteresisEnabled: false, configVersion: null,
    note: 'DEMO MODE: simulated rule evaluation in the browser — no backend, no hardware',
  };
  if (smartPending) return vm;
  const rec = demoFanRecommendation(s.temperatureC, s.customers);
  vm.matchedRule = rec.rule;
  vm.recommendedLevel = rec.level;
  vm.recommendedPwm = rec.pwm;
  vm.reason = rec.reason;
  vm.generatedAt = s.receivedAt;
  vm.configVersion = 'baseline (simulated mirror of fan_logic.py)';
  return vm;
}

/* -------------------- OrMax shadow DEMO mirror (additive) -----------------
   Browser-local SIMULATION ONLY: mirrors the shape of the backend OrMax
   shadow card with an honest, clearly-labelled deterministic evaluation of
   the SAME published rule the trained model reproduces on its grid. It is
   never written anywhere and never sent to any command endpoint. The real
   probabilities/model version live only in the backend REAL path. */
function demoOrmaxVM(s, smartPending) {
  const rec = smartPending ? null : demoFanRecommendation(s.temperatureC, s.customers);
  const word = { 0: 'OFF', 1: 'MEDIUM', 2: 'HIGH' };
  const level = rec ? rec.level : null;
  const probs = level === 0 ? { OFF: 0.9, MEDIUM: 0.1, HIGH: 0.0 }
    : level === 1 ? { OFF: 0.1, MEDIUM: 0.8, HIGH: 0.1 }
    : { OFF: 0.0, MEDIUM: 0.1, HIGH: 0.9 };
  return {
    simulated: true,
    available: !smartPending,
    predictionStatus: smartPending ? 'UNAVAILABLE' : 'VALID',
    unavailableReason: smartPending ? 'pending integration (simulated)' : null,
    ormaxLevel: level, ormaxPwm: rec ? rec.pwm : null,
    ormaxWord: level === null ? null : word[level],
    baselineLevel: level, baselineRule: rec ? rec.rule : null,
    probabilities: probs,
    agreement: 'AGREE (simulated grid point)',
    explanation: 'DEMO MODE: simulated OrMax mirror — the real probabilities and model version come only from the backend shadow engine.',
    outOfRangeFlags: [],
    modelVersion: 'SIMULATED',
    recommendationAuthority: 'baseline',
    executionMode: 'SHADOW_INFERENCE',
    decisionAgeSeconds: 0, fresh: true,
    mode: { requested: 'shadow', effective: 'shadow', granted: false,
            reason: 'shadow is the default mode (simulated mirror)' },
    disclaimer: 'Simulated shadow inference — NOT a command, NOT authoritative.',
  };
}

/* --------------- Module 3 hardware-aware power DEMO mirror --------------- */
function demoPowerVM(s, id, smartPending) {
  const hwById = {
    1: { fan_type: 'small', i_max_a: 0.15, mq135: true, known: true,
         fan_label: 'Small fan',
         rating_provenance: 'hardware_rating_approximate_not_measured' },
    2: { fan_type: 'large', i_max_a: 0.23, mq135: false, known: true,
         fan_label: 'Large fan',
         rating_provenance: 'hardware_rating_approximate_not_measured' },
    3: { fan_type: 'small', i_max_a: 0.15, mq135: false, known: true,
         fan_label: 'Small fan',
         rating_provenance: 'hardware_rating_approximate_not_measured' },
  };
  return {
    simulated: true,
    available: !smartPending,
    hardware: hwById[id] || null,
    measurementScope: { value: 'total_shop',
                        provenance: 'unverified_config_default' },
    calibration: [],            // never fabricated in the browser
    expectedCurrent: null,
    measuredCurrentA: smartPending ? null : round2(s.currentA),
    verdict: smartPending ? 'NO_DATA' : 'OK',
    verdictReasons: [], activeAnomalies: [],
    instantaneousW: smartPending ? null : round2(5.0 * s.currentA),
    powerProvenance: 'calculated_measured_current_assumed_5v_bus (simulated)',
    measuredWh: null,           // integration belongs to the backend engine
    measuredKwh: null, avgPowerW: null, energyGapsSkipped: null,
    imaxA: hwById[id] ? hwById[id].i_max_a : null,
    events: [],
  };
}
