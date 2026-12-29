/* api.js — REAL mode adapter (Phase 2 final integration, 2026-10-22).
   Reads the project's own Flask APIs and maps them onto the shared view-model
   contract (see core.js). NEVER fabricates values: missing data stays null
   and is rendered as an honest empty state.

   Phase 2 changes (all additive; Phase 1 endpoints keep their contracts):
   - history windows use the bounded /api/data/<id>/history endpoint
     (server-side since/until/limit/offset) instead of fetching the whole
     readings table and truncating client-side;
   - the Smart Logic RECOMMENDATION is surfaced from the latest persisted
     decision record (desired_action / feasible_command / mode), distinct
     from requested (command lifecycle) and confirmed (node evidence) levels;
   - alerts, decisions, processing-failed listing and the retry action are
     exposed for their pages (server-side filtering + pagination). */

import { SHOP_IDS, SHOP_NAMES } from './core.js';

const HISTORY_LIMIT = 120;   // bounded window for the live cards/mini-charts

async function getJSON(url) {
  const res = await fetch(url, { headers: { Accept: 'application/json' } });
  if (!res.ok) {
    const err = new Error(`GET ${url} -> ${res.status}`);
    err.status = res.status;
    throw err;
  }
  return res.json();
}

async function postJSON(url, body) {
  const res = await fetch(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
    body: JSON.stringify(body || {}),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    const err = new Error(data.error || `POST ${url} -> ${res.status}`);
    err.status = res.status;
    err.payload = data;
    throw err;
  }
  return data;
}

/* ------------------------------ field mapping ----------------------------- */
function measurement(raw) {
  // {v, valid}: valid=false only when the value is non-numeric or the
  // engine-reported health marks the sensor invalid (mapped by caller).
  if (raw === null || raw === undefined || typeof raw !== 'number' || Number.isNaN(raw)) {
    return { v: null, valid: false };
  }
  return { v: raw, valid: true };
}

function mq135VM(row) {
  if (row.shop_id !== 1) return { state: 'NOT_INSTALLED' };
  if (row.mq135_raw_adc === null || row.mq135_raw_adc === undefined) return { state: 'NO_DATA' };
  return { state: 'OK', v: row.mq135_raw_adc };
}

function readingVM(row) {
  if (!row) return null;
  return {
    ts: row.timestamp,
    receivedAt: row.received_at,
    sequenceNumber: row.sequence_number,
    temperatureC: measurement(row.temperature_c),
    humidityPct: measurement(row.humidity_pct),
    currentA: measurement(row.current_a),
    powerW: measurement(row.power_w),
    mq135: mq135VM(row),
    customers: row.customers,
    peopleInTotal: row.people_in_total ?? null,   // null = absent (never 0)
    peopleOutTotal: row.people_out_total ?? null,
    fanLevel: row.fan_level ?? null,              // node-reported applied level
  };
}

/* ------------------ Smart Logic recommendation mapping -------------------
   The decision record (USL P11) is authoritative. Key fields:
     desired_action    {fan_level, led}                     — what the engine wants
     feasible_command  {action, reason, block_reason, ...}  — gates outcome
     mode              'recommendation_only' | 'auto_command'
     supervisor_state  NORMAL / ALARM_LATCH / ...
   action values: none | hold | BLOCKED | BLOCKED_S1..S5 | ISSUED |
                  RECOMMENDATION | RECOMMENDATION_ACTIVE
   The recommendation stays visible in shadow mode — it is NOT the same field
   as the commanded level (core.js contract keeps them separate). */
function recommendationVM(latestDecision) {
  if (!latestDecision || !latestDecision.decision) {
    return { recommendedLevel: null, recommendedReason: null, mode: null };
  }
  const d = latestDecision.decision;
  if (d.rejected) {
    return {
      recommendedLevel: null,
      recommendedReason: 'decision rejected by engine (invalid/stale measurements) — no fan level is invented',
      mode: d.mode ?? null,
    };
  }
  const level = (d.desired_action && typeof d.desired_action.fan_level === 'number')
    ? d.desired_action.fan_level
    : null;
  const fc = d.feasible_command || {};
  let reason = null;
  if (typeof fc.action === 'string' && fc.action.startsWith('BLOCKED')) {
    reason = `recommendation blocked (${fc.action})${fc.block_reason ? `: ${fc.block_reason}` : ''}`;
  } else if (fc.reason) {
    reason = `${fc.action || 'recommendation'}: ${fc.reason}`;
  } else if (typeof fc.action === 'string') {
    reason = fc.action;
  }
  return { recommendedLevel: level, recommendedReason: reason, mode: d.mode ?? null };
}

/* -------------------- intelligence (additive) endpoints -------------------
   Occupancy Intelligence (Module A) and Automatic Fan Logic (Module B) are
   independent backend modules; their payloads are mapped additively onto the
   snapshot (occupancy/fanLogic per shop + *Overview roots). A failure in one
   never blocks the other or any pre-existing section. */

/* ------------------------------- endpoints -------------------------------- */
export const realApi = {
  async health() {
    try { await getJSON('/api/health'); return true; } catch (_) { return false; }
  },

  async acknowledgeAlert(alertId, shopId, operator = 'operator') {
    return postJSON(`/api/alerts/${alertId}/acknowledge`, { shop_id: shopId, operator });
  },
  async resolveAlert(alertId, shopId, note = '') {
    return postJSON(`/api/alerts/${alertId}/resolve`, { shop_id: shopId, note });
  },
  async sendFanCommand(shopId, fanLevel) {
    return postJSON('/api/control/commands', {
      shop_id: shopId, command_type: 'SET_FAN_LEVEL', fan_level: fanLevel,
    });
  },
  async retryProcessing(limit = 50) {
    return postJSON('/api/processing/retry', { limit });
  },

  /* Bounded history window from the Phase 2 endpoint (server-side paging).
     Returns { readings: [raw rows ascending], total, limit, offset }. */
  async historyWindow(shopId, { since = null, until = null, limit = 300, offset = 0, order = 'asc' } = {}) {
    const p = new URLSearchParams();
    if (since !== null && since !== undefined) p.set('since', String(since));
    if (until !== null && until !== undefined) p.set('until', String(until));
    p.set('limit', String(limit));
    p.set('offset', String(offset));
    p.set('order', order);
    const body = await getJSON(`/api/data/${shopId}/history?${p.toString()}`);
    return {
      readings: (body.readings || []).map(readingVM),
      total: body.total ?? (body.readings || []).length,
      limit: body.limit ?? limit,
      offset: body.offset ?? offset,
      order: body.order ?? order,
    };
  },

  /* Server-side alert query (filters + pagination). */
  async listAlerts({ shopId = 0, severity = 'all', status = 'all',
                     since = null, until = null, limit = 25, offset = 0 } = {}) {
    const p = new URLSearchParams();
    if (shopId) p.set('shop_id', String(shopId));
    if (severity !== 'all') p.set('severity', severity);
    if (status !== 'all') p.set('status', status);
    if (since !== null) p.set('since', String(since));
    if (until !== null) p.set('until', String(until));
    p.set('limit', String(limit));
    p.set('offset', String(offset));
    const body = await getJSON(`/api/alerts?${p.toString()}`);
    return {
      alerts: (body.alerts || []).map((al) => ({
        id: al.id, shopId: al.shop_id, nodeId: al.node_id ?? null,
        ruleId: al.rule_id, severity: al.severity, message: al.message,
        conditionKey: al.condition_key, status: al.status,
        firstSeenTs: al.first_seen_ts, lastSeenTs: al.last_seen_ts,
        occurrences: al.occurrences ?? 1, maxSeverity: al.max_severity ?? al.severity,
        acknowledgedAt: al.acknowledged_at ?? null, acknowledgedBy: al.acknowledged_by ?? null,
        resolvedAt: al.resolved_at ?? null, resolvedBy: al.resolved_by ?? null,
        resolvedReason: al.resolved_reason ?? null,
        decisionId: al.decision_id ?? null,
        evidence: al.evidence && typeof al.evidence === 'object' ? al.evidence : {},
        simulated: false,
      })),
      total: body.total ?? (body.alerts || []).length,
      limit: body.limit ?? limit, offset: body.offset ?? offset,
    };
  },

  /* Persisted decision history (paginated, newest first). */
  async listDecisions({ shopId = 0, since = null, until = null, limit = 20, offset = 0 } = {}) {
    const p = new URLSearchParams();
    if (shopId) p.set('shop_id', String(shopId));
    if (since !== null) p.set('since', String(since));
    if (until !== null) p.set('until', String(until));
    p.set('limit', String(limit));
    p.set('offset', String(offset));
    return getJSON(`/api/decisions?${p.toString()}`);
  },

  async processingFailed(limit = 50) {
    return getJSON(`/api/processing/failed?limit=${limit}`);
  },

  /* Full polling cycle → view-model snapshot. Individual failures degrade
     gracefully: a failed section is reported (never replaced with fake data). */
  async snapshot() {
    const snapshot = {
      generatedAt: Math.floor(Date.now() / 1000),
      source: 'REAL',
      apiHealthy: false,
      shops: {},
      alerts: [],
      commands: [],
      processing: null,
      errors: [],
    };

    /* health + freshness summary (both cheap) */
    try {
      snapshot.apiHealthy = await this.health();
    } catch (_) { snapshot.apiHealthy = false; }

    let summary = null;
    if (snapshot.apiHealthy) {
      try { summary = await getJSON('/api/dashboard/summary'); } catch (e) {
        snapshot.errors.push(`summary: ${e.message}`);
      }
    }
    const summaryByShop = {};
    if (summary && Array.isArray(summary.shops)) {
      for (const s of summary.shops) summaryByShop[s.shop_id] = s;
    }

    /* per-shop sections (independent failures tolerated) */
    const perShop = await Promise.all(SHOP_IDS.map(async (sid) => {
      const out = {
        shopId: sid, name: SHOP_NAMES[sid],
        dataState: 'NO_DATA', readingAgeSeconds: null,
        nodeOnline: null, lastNodeStatus: null,
        lastSeenAgeSeconds: null, nodeStatusSource: null,
        reading: null, history: [],
        fan: emptyFan(), smartLogic: emptySmartLogic(),
        occupancy: emptyOccupancy(), fanLogic: emptyFanLogic(),
        ormax: emptyOrmax(), power: emptyPower(),
      };
      const s = summaryByShop[sid];
      if (s) {
        out.dataState = s.data_state || 'NO_DATA';
        out.readingAgeSeconds = s.reading_age_seconds;
        if (s.last_node_status_report) out.lastNodeStatus = s.last_node_status_report;
        // Prefer the backend's 60-second packet-freshness decision
        // (node_online / last_seen_age_seconds / node_status_source). Fall
        // back to the transition report only for older backend versions.
        if (typeof s.node_online === 'boolean') {
          out.nodeOnline = s.node_online;
        } else if (s.last_node_status_report) {
          out.nodeOnline = s.last_node_status_report.status === 'ONLINE';
        }
        out.lastSeenAgeSeconds = s.last_seen_age_seconds ?? s.reading_age_seconds;
        out.nodeStatusSource = s.node_status_source || null;
      }
      if (!snapshot.apiHealthy) return out;

      /* latest reading */
      try {
        const latest = await getJSON(`/api/data/${sid}/latest`);
        out.reading = readingVM(latest);
      } catch (e) {
        if (e.status !== 404) snapshot.errors.push(`shop ${sid} latest: ${e.message}`);
      }

      /* bounded history (ascending; server-side window, no full-table fetch) */
      try {
        const win = await this.historyWindow(sid, { limit: HISTORY_LIMIT, order: 'desc' });
        out.history = win.readings.reverse();   // ascending for charts
      } catch (e) {
        snapshot.errors.push(`shop ${sid} history: ${e.message}`);
      }

      /* control state (requested/confirmed fan levels) */
      try { out.fan = Object.assign(out.fan, await getJSON(`/api/control/state/${sid}`)); } catch (e) {
        snapshot.errors.push(`shop ${sid} control state: ${e.message}`);
      }

      /* smart logic engine state */
      try {
        const st = await getJSON(`/api/smart-logic/state/${sid}`);
        out.smartLogic = {
          available: true, integrationPending: false,
          supervisorState: st.supervisor_state ?? null,
          health: st.health ?? null,
          commandedFan: st.commanded_fan ?? null,
          ewmaT: st.ewma_t ?? null, ewmaZ: st.ewma_z ?? null,
          eUsedWh: st.e_used_wh ?? null,
          latestDecision: null,
        };
      } catch (e) {
        snapshot.errors.push(`shop ${sid} smart-logic state: ${e.message}`);
      }

      /* latest persisted decision → engine recommendation (shadow-mode
         visible; kept for the Smart Logic pipeline view — the AUTHORITATIVE
         Automatic Fan Logic recommendation comes from /api/fan-logic below) */
      try {
        const dec = await getJSON(`/api/decisions?shop_id=${sid}&limit=1`);
        const latest = (dec.decisions && dec.decisions[0]) || null;
        out.smartLogic.latestDecision = latest;
        Object.assign(out.fan, recommendationVM(latest));
      } catch (e) {
        snapshot.errors.push(`shop ${sid} decisions: ${e.message}`);
      }

      /* ---- Occupancy Intelligence (Module A) + Automatic Fan Logic (Module B)
         Independent sections: a failure in either degrades only its own card. */
      try {
        out.occupancy = await occupancyShopVM(sid);
      } catch (e) {
        snapshot.errors.push(`shop ${sid} occupancy analytics: ${e.message}`);
      }
      try {
        out.fanLogic = await fanLogicShopVM(sid);
      } catch (e) {
        snapshot.errors.push(`shop ${sid} fan logic: ${e.message}`);
      }

      /* ---- OrMax Shadow Engine + Module 3 Power & Energy (additive):
         a failure degrades only its own card, never the existing ones. ---- */
      try {
        out.ormax = await ormaxShopVM(sid);
      } catch (e) {
        snapshot.errors.push(`shop ${sid} ormax: ${e.message}`);
      }
      try {
        out.power = await powerShopVM(sid);
      } catch (e) {
        snapshot.errors.push(`shop ${sid} power: ${e.message}`);
      }
      return out;
    }));
    for (const s of perShop) snapshot.shops[s.shopId] = s;

    if (!snapshot.apiHealthy) return snapshot;

    /* alerts (first page — the Alerts Center queries the server itself) */
    try {
      const a = await this.listAlerts({ limit: 100, offset: 0 });
      snapshot.alerts = a.alerts;
    } catch (e) { snapshot.errors.push(`alerts: ${e.message}`); }

    /* command list (newest first from backend) */
    try {
      const c = await getJSON('/api/control/commands');
      snapshot.commands = c.commands || [];
    } catch (e) { snapshot.errors.push(`commands: ${e.message}`); }

    /* processing ledger diagnostics */
    try { snapshot.processing = await getJSON('/api/processing/status'); } catch (e) {
      snapshot.errors.push(`processing: ${e.message}`);
    }

    /* Occupancy Intelligence three-shop overview (Module A, additive API). */
    try {
      snapshot.occupancyOverview = await occupancyOverviewVM();
    } catch (e) {
      snapshot.errors.push(`occupancy overview: ${e.message}`);
    }

    /* Automatic Fan Logic three-shop overview (Module B, additive API). */
    try {
      snapshot.fanLogicOverview = await fanLogicOverviewVM();
    } catch (e) {
      snapshot.errors.push(`fan logic overview: ${e.message}`);
    }

    /* OrMax promotion status (gate + validation; additive API). */
    try {
      snapshot.ormaxStatus = await this.ormaxStatus();
    } catch (e) {
      snapshot.errors.push(`ormax status: ${e.message}`);
    }

    /* Module 3 power overview (hardware mapping + provenance legend). */
    try {
      snapshot.powerOverview = await this.powerOverview();
    } catch (e) {
      snapshot.errors.push(`power overview: ${e.message}`);
    }

    return snapshot;
  },

  /* -------------------- Occupancy Intelligence endpoints ------------------- */
  async occupancyOverview() {
    return getJSON('/api/occupancy-analytics/overview');
  },
  async occupancyShop(shopId) {
    return getJSON(`/api/occupancy-analytics/shops/${shopId}`);
  },
  async occupancyHistory(shopId, { since = null, until = null, limit = 360 } = {}) {
    const p = new URLSearchParams();
    if (since !== null && since !== undefined) p.set('since', String(since));
    if (until !== null && until !== undefined) p.set('until', String(until));
    p.set('limit', String(limit));
    return getJSON(`/api/occupancy-analytics/shops/${shopId}/history?${p.toString()}`);
  },
  async occupancyPeaks({ shopId = 0, status = 'all', since = null, until = null,
                        limit = 25, offset = 0 } = {}) {
    const p = new URLSearchParams();
    if (shopId) p.set('shop_id', String(shopId));
    if (status !== 'all') p.set('status', status);
    if (since !== null) p.set('since', String(since));
    if (until !== null) p.set('until', String(until));
    p.set('limit', String(limit));
    p.set('offset', String(offset));
    return getJSON(`/api/occupancy-analytics/peaks?${p.toString()}`);
  },
  async occupancyHourly({ shopId = 0, since = null, until = null, limit = 72 } = {}) {
    const p = new URLSearchParams();
    if (shopId) p.set('shop_id', String(shopId));
    if (since !== null) p.set('since', String(since));
    if (until !== null) p.set('until', String(until));
    p.set('limit', String(limit));
    return getJSON(`/api/occupancy-analytics/hourly?${p.toString()}`);
  },
  async occupancyProfile(shopId) {
    return getJSON(`/api/occupancy-analytics/shops/${shopId}/profile`);
  },

  /* ----------------------- Fan Logic endpoints (shadow) -------------------- */
  async fanLogicOverview() {
    return getJSON('/api/fan-logic/overview');
  },
  async fanLogicShop(shopId) {
    return getJSON(`/api/fan-logic/shops/${shopId}`);
  },
  async fanLogicHistory(shopId, { limit = 12, offset = 0 } = {}) {
    const p = new URLSearchParams();
    p.set('limit', String(limit));
    p.set('offset', String(offset));
    return getJSON(`/api/fan-logic/shops/${shopId}/history?${p.toString()}`);
  },

  /* ------------------- OrMax Shadow Engine endpoints -----------------------
     Additive (2026-12-04). OrMax rows are INFERENCE records: never commands,
     never the authoritative recommendation while in shadow mode. */
  async ormaxShop(shopId) {
    return getJSON(`/api/ormax/shops/${shopId}`);
  },
  async ormaxOverview() {
    return getJSON('/api/ormax/overview');
  },
  async ormaxStatus() {
    return getJSON('/api/ormax/status');
  },
  async ormaxHistory(shopId, { limit = 8, offset = 0 } = {}) {
    const p = new URLSearchParams();
    p.set('limit', String(limit));
    p.set('offset', String(offset));
    return getJSON(`/api/ormax/shops/${shopId}/history?${p.toString()}`);
  },

  /* ------------- Module 3: Hardware-Aware Power & Energy endpoints --------
     Additive (2026-12-04). Read-only; provenance-labelled values only. */
  async powerShop(shopId) {
    return getJSON(`/api/power-intelligence/shops/${shopId}`);
  },
  async powerOverview() {
    return getJSON('/api/power-intelligence/overview');
  },
  async powerDaily({ shopId = 0, since = null, until = null, limit = 30 } = {}) {
    const p = new URLSearchParams();
    if (shopId) p.set('shop_id', String(shopId));
    if (since !== null) p.set('since', String(since));
    if (until !== null) p.set('until', String(until));
    p.set('limit', String(limit));
    return getJSON(`/api/power-intelligence/energy/daily?${p.toString()}`);
  },
  async powerEvents({ shopId = 0, status = 'all', limit = 20, offset = 0 } = {}) {
    const p = new URLSearchParams();
    if (shopId) p.set('shop_id', String(shopId));
    if (status !== 'all') p.set('status', status);
    p.set('limit', String(limit));
    p.set('offset', String(offset));
    return getJSON(`/api/power-intelligence/events?${p.toString()}`);
  },
};

/* --------------------- occupancy / fan-logic view models ------------------ */
export function emptyOccupancy() {
  return {
    available: false,
    current: null, dataStatus: 'NO_DATA', lastUpdated: null,
    avg5m: null, avg15m: null, avg1h: null,
    min1h: null, max1h: null,
    entries15m: null, exits15m: null, net15m: null,
    entries5m: null, exits5m: null,
    trafficStatus: 'UNAVAILABLE',
    trend: { direction: 'UNAVAILABLE', slopePerMinute: null, reliable: false },
    forecast: { value: null, method: 'UNAVAILABLE', reliable: false, generatedAt: null },
    peak: { active: false, startedAt: null, maxOccupancy: null },
  };
}
export function emptyFanLogic() {
  return {
    available: false,
    decisionStatus: 'UNAVAILABLE', unavailableReason: 'no decision recorded yet',
    temperature: null, temperatureValid: false, temperatureAgeSeconds: null,
    occupancy: null, occupancyValidity: null, occupancySource: null,
    matchedRule: null, recommendedLevel: null, recommendedPwm: null,
    reason: null, generatedAt: null, executionMode: null, dataSource: null,
    commandId: null, commandStatus: null, config: null,
    hysteresisEnabled: false, configVersion: null,
  };
}

/* ------------------- OrMax shadow view models (additive) ----------------- */
export function emptyOrmax() {
  return {
    available: false,
    predictionStatus: 'UNAVAILABLE', unavailableReason: null,
    ormaxLevel: null, ormaxPwm: null, ormaxWord: null,
    baselineLevel: null, baselineRule: null,
    probabilities: { OFF: null, MEDIUM: null, HIGH: null },
    agreement: null, explanation: null,
    outOfRangeFlags: [], modelVersion: null,
    recommendationAuthority: 'baseline', executionMode: 'SHADOW_INFERENCE',
    decisionAgeSeconds: null, fresh: false, mode: null, disclaimer: null,
  };
}

async function ormaxShopVM(sid) {
  const body = await realApi.ormaxShop(sid);
  const d = body.latest_decision || null;
  const vm = emptyOrmax();
  vm.mode = body.mode || null;
  vm.disclaimer = body.disclaimer || null;
  vm.decisionAgeSeconds = body.decision_age_seconds ?? null;
  vm.fresh = !!body.fresh;
  if (!d) return vm;
  vm.available = true;
  vm.predictionStatus = d.prediction_status || 'UNAVAILABLE';
  vm.unavailableReason = d.unavailable_reason ?? null;
  vm.ormaxLevel = d.ormax_fan_level ?? null;
  vm.ormaxPwm = d.ormax_pwm ?? null;
  vm.ormaxWord = d.ormax_word ?? null;
  vm.baselineLevel = d.baseline_fan_level ?? null;
  vm.baselineRule = d.baseline_rule ?? null;
  vm.probabilities = d.probabilities || vm.probabilities;
  vm.agreement = d.agreement ?? null;
  vm.explanation = d.explanation ?? null;
  vm.outOfRangeFlags = Array.isArray(d.out_of_range_flags)
    ? d.out_of_range_flags : [];
  vm.modelVersion = d.model_version ?? null;
  vm.recommendationAuthority = d.recommendation_authority || 'baseline';
  vm.executionMode = d.execution_mode || 'SHADOW_INFERENCE';
  return vm;
}

/* ---------------- Module 3 hardware-aware power view models -------------- */
export function emptyPower() {
  return {
    available: false,
    hardware: null, measurementScope: null,
    calibration: [], expectedCurrent: null,
    measuredCurrentA: null,
    verdict: 'NO_DATA', verdictReasons: [], activeAnomalies: [],
    instantaneousW: null, powerProvenance: null,
    measuredWh: null, measuredKwh: null, avgPowerW: null,
    energyGapsSkipped: null, imaxA: null,
    events: [],
  };
}

async function powerShopVM(sid) {
  const body = await realApi.powerShop(sid);
  const vm = emptyPower();
  vm.available = true;
  vm.hardware = body.hardware || null;
  vm.measurementScope = body.measurement_scope || null;
  vm.calibration = (body.calibration || []).map((c) => ({
    level: c.level, medianA: c.median_a, madA: c.mad_a,
    n: c.n_samples, status: c.status, scope: c.scope,
  }));
  const today = body.energy_today || {};
  vm.measuredWh = typeof today.wh_total === 'number' ? today.wh_total : null;
  vm.measuredKwh = vm.measuredWh === null ? null : vm.measuredWh / 1000.0;
  vm.latest = body.latest_measurement || null;
  vm.events = (body.electrical_events || []).slice(0, 5);
  return vm;
}

/* Map the Module A per-shop API payload onto the shared view-model shape. */
async function occupancyShopVM(sid) {
  const body = await getJSON(`/api/occupancy-analytics/shops/${sid}`);
  const m = body.metrics || {};
  const vm = emptyOccupancy();
  vm.available = body.data_status !== 'NO_DATA';
  vm.current = m.current_occupancy ?? null;
  vm.dataStatus = body.data_status || 'NO_DATA';
  vm.lastUpdated = m.last_updated_ts ?? null;
  vm.avg5m = m.occupancy_avg_5m ?? null;
  vm.avg15m = m.occupancy_avg_15m ?? null;
  vm.avg1h = m.occupancy_avg_1h ?? null;
  vm.min5m = m.occupancy_min_5m ?? null;
  vm.max5m = m.occupancy_max_5m ?? null;
  vm.min15m = m.occupancy_min_15m ?? null;
  vm.max15m = m.occupancy_max_15m ?? null;
  vm.min1h = m.occupancy_min_1h ?? null;
  vm.max1h = m.occupancy_max_1h ?? null;
  vm.entries15m = m.entries_15m ?? null;
  vm.exits15m = m.exits_15m ?? null;
  vm.net15m = m.net_visitors_15m ?? null;
  vm.entries5m = m.entries_5m ?? null;
  vm.exits5m = m.exits_5m ?? null;
  vm.trafficStatus = m.traffic_status || 'UNAVAILABLE';
  if (m.trend) {
    vm.trend = {
      direction: m.trend.direction || 'UNAVAILABLE',
      slopePerMinute: m.trend.slope_per_minute ?? null,
      reliable: !!m.trend.reliable,
    };
  }
  if (m.forecast) {
    vm.forecast = {
      value: m.forecast.predicted_occupancy_5m ?? null,
      method: m.forecast.method || 'UNAVAILABLE',
      reliable: !!m.forecast.reliable,
      generatedAt: m.forecast.generated_at ?? null,
    };
  }
  if (m.active_peak) {
    vm.peak = {
      active: true,
      startedAt: m.active_peak.started_at ?? null,
      maxOccupancy: m.active_peak.max_occupancy ?? null,
    };
  }
  return vm;
}

/* Map the Module B per-shop API payload onto the shared view-model shape. */
async function fanLogicShopVM(sid) {
  const body = await getJSON(`/api/fan-logic/shops/${sid}`);
  const d = body.latest_decision || null;
  const vm = emptyFanLogic();
  vm.config = body.config || null;
  vm.executionMode = (body.config && body.config.execution_mode) || null;
  if (!d) return vm;
  vm.available = true;
  vm.decisionStatus = d.decision_status || 'UNAVAILABLE';
  vm.unavailableReason = d.unavailable_reason ?? null;
  vm.temperature = d.temperature_c ?? null;
  vm.temperatureValid = d.temperature_validity === 'valid';
  vm.temperatureAgeSeconds = d.temperature_age_seconds ?? null;
  vm.occupancy = d.occupancy ?? null;
  vm.occupancyValidity = d.occupancy_validity ?? null;
  vm.occupancySource = d.occupancy_source ?? null;
  vm.matchedRule = d.matched_rule ?? null;
  vm.recommendedLevel = (d.recommended_fan_level === 0 || d.recommended_fan_level)
    ? d.recommended_fan_level : null;
  vm.recommendedPwm = d.recommended_pwm ?? null;
  vm.reason = d.reason ?? null;
  vm.generatedAt = d.created_at ?? d.generated_at ?? null;
  vm.executionMode = (body.config && body.config.execution_mode)
    || d.execution_mode || null;
  vm.dataSource = d.data_source || null;
  vm.commandId = d.command_id ?? null;
  vm.commandStatus = d.command_status ?? null;
  vm.config = body.config || null;
  vm.hysteresisEnabled = !!d.hysteresis_enabled;
  vm.configVersion = d.config_version ?? null;
  return vm;
}

async function occupancyOverviewVM() {
  const body = await realApi.occupancyOverview();
  const shops = {};
  for (const s of body.shops || []) shops[s.shop_id] = s;
  return { generatedAt: body.generated_at ?? null, shops };
}

async function fanLogicOverviewVM() {
  const body = await realApi.fanLogicOverview();
  const shops = {};
  for (const s of body.shops || []) shops[s.shop_id] = s;
  return { generatedAt: body.generated_at ?? null, shops };
}

export function emptyFan() {
  return {
    recommendedLevel: null, recommendedReason: null, mode: null,
    requestedLevel: null, requestedAt: null, requestedCommandId: null,
    confirmedLevel: null, confirmedAt: null,
    commands: [], integrationPending: false, simulatedLifecycle: false,
    last_confirmed_fan_level: null, last_confirmed_at: null,
    last_requested_fan_level: null, last_requested_at: null, last_command_id: null,
  };
}
export function emptySmartLogic() {
  return {
    available: false, integrationPending: false,
    supervisorState: null, health: null, commandedFan: null,
    ewmaT: null, ewmaZ: null, eUsedWh: null, latestDecision: null,
  };
}
