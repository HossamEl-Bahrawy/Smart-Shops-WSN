/* core.js — shared constants, event bus, formatting helpers.
   Part of the Phase 1 dashboard upgrade (2026-10-22). Vanilla ES module. */

export const SHOP_IDS = [1, 2, 3];
export const SHOP_NAMES = { 1: 'Shop 1', 2: 'Shop 2', 3: 'Shop 3' };
/* Fan level contract (authoritative firmware/backend scale): 0 = OFF,
   1 = MEDIUM (~66% PWM), 2 = HIGH (100% PWM). There is NO level 3 and no
   LOW level in this system (ControlContract.h / FanController.h 0..2). */
export const FAN_WORDS = ['OFF', 'MEDIUM', 'HIGH'];
export const SEVERITIES = ['INFO', 'WARN', 'CRITICAL', 'DATA_QUALITY'];
export const ALERT_STATUSES = ['active', 'acknowledged', 'resolved'];
export const COMMAND_STATUSES = ['PENDING', 'DISPATCHED', 'ACCEPTED', 'EXECUTED', 'FAILED', 'TIMEOUT'];

/* Phase 2 live-update configuration (MASTER §13). Polling remains the
   correctness fallback; SSE only makes updates timely. Intervals are
   deliberately conservative for an IoT telemetry cadence. */
export const POLL_REAL_MS = 5000;          // fallback + safety-net poll
export const POLL_REAL_SSE_MS = 15000;     // slower safety poll while SSE is up
export const SSE_DEBOUNCE_MS = 400;        // coalesce bursts of events
export const SSE_RECONNECT_MAX_MS = 30000; // EventSource retry cap hint

/* SSE connection states surfaced in the UI (never claimed as hardware proof). */
export const FEED_STATES = {
  LIVE: 'LIVE (push)',
  POLLING: 'POLLING (fallback)',
  OFF: 'OFF',
  DEMO: 'DEMO (local simulation)',
};

/* Status → badge kind (text label is always rendered next to the color). */
export const SEV_BADGE = { INFO: 'info', WARN: 'warn', CRITICAL: 'crit', DATA_QUALITY: 'dq' };
export const STATUS_BADGE = {
  active: 'crit', acknowledged: 'warn', resolved: 'ok',
  PENDING: 'warn', DISPATCHED: 'warn', ACCEPTED: 'info',
  EXECUTED: 'ok', FAILED: 'crit', TIMEOUT: 'crit',
  ONLINE: 'ok', OFFLINE: 'bad', RECENT: 'ok', STALE: 'warn', NO_DATA: 'neutral',
};

/* ------------------------------ tiny pub/sub ------------------------------ */
const listeners = new Map();
export function on(event, fn) {
  if (!listeners.has(event)) listeners.set(event, new Set());
  listeners.get(event).add(fn);
  return () => listeners.get(event).delete(fn);
}
export function emit(event, payload) {
  const set = listeners.get(event);
  if (set) for (const fn of Array.from(set)) {
    try { fn(payload); } catch (err) { console.error(`[core] listener for ${event} failed`, err); }
  }
}

/* ------------------------------ app state bus ----------------------------- */
export const state = {
  mode: 'REAL',            // 'REAL' | 'DEMO'
  apiHealthy: null,        // null = unknown, true/false
  route: { name: 'overview', shopId: 1 },
  demoScenario: 'normal',
  simState: 'STOPPED',     // STOPPED | RUNNING | PAUSED
  simTickCount: 0,
  simReadingCount: 0,
  lastError: null,
  feed: 'OFF',             // REAL: 'LIVE' | 'POLLING' | 'OFF' — SSE channel state
};

export function setMode(mode) {
  state.mode = mode;
  try { localStorage.setItem('smartshops.mode', mode); } catch (_) { /* private mode */ }
  emit('mode:changed', mode);
}
export function setScenario(scenario) {
  state.demoScenario = scenario;
  emit('scenario:changed', scenario);
}

/* ------------------------------- formatting ------------------------------- */
/* Two-decimal default: the WSN dashboard convention for measurements
   (temperature, humidity, current, power). Callers may narrow for
   discrete counts (occupancy, ADC) but the default precision is 2. */
export function fmtVal(v, digits = 2) {
  if (v === null || v === undefined) return '—';
  if (typeof v !== 'number' || Number.isNaN(v)) return '—';
  return v.toFixed(digits);
}
export function fmtInt(v) {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return '—';
  return String(v);
}
export function fmtAge(seconds) {
  if (seconds === null || seconds === undefined) return '—';
  if (seconds < 1) return 'now';
  if (seconds < 60) return `${Math.round(seconds)}s ago`;
  const m = Math.floor(seconds / 60);
  if (m < 60) return `${m}m ${Math.round(seconds % 60)}s ago`;
  const h = Math.floor(m / 60);
  if (h < 24) return `${h}h ${m % 60}m ago`;
  return `${Math.floor(h / 24)}d ${h % 24}h ago`;
}
export function fmtClock(unixSeconds) {
  if (unixSeconds === null || unixSeconds === undefined) return '—';
  const d = new Date(unixSeconds * 1000);
  const pad = (n) => String(n).padStart(2, '0');
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}
export function fmtDateTime(unixSeconds) {
  if (unixSeconds === null || unixSeconds === undefined) return '—';
  const d = new Date(unixSeconds * 1000);
  const pad = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}
export function escapeHtml(value) {
  return String(value ?? '').replace(/[&<>"']/g, (ch) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[ch]));
}

/* ---------------------------- toast notifications ------------------------- */
export function toast(message, kind = '', ms = 4200) {
  const stack = document.getElementById('toastStack');
  if (!stack) return;
  const el = document.createElement('div');
  el.className = `toast ${kind}`;
  el.setAttribute('role', 'status');
  el.textContent = message;
  stack.appendChild(el);
  setTimeout(() => {
    el.style.opacity = '0';
    el.style.transition = 'opacity 0.3s';
    setTimeout(() => el.remove(), 320);
  }, ms);
}

/* --------------------------- view-model contract --------------------------
   Both data sources (REAL adapter and DEMO simulator) produce this shape so
   every page/component renders identically from either source:

   snapshot = {
     generatedAt: unixSeconds,
     source: 'REAL' | 'DEMO',
     apiHealthy: bool|null,
     shops: {
       1: ShopSnapshot, 2: ShopSnapshot, 3: ShopSnapshot
     },
     alerts: [AlertRecord],       // latest first, already shop-labelled
     commands: [CommandRecord],   // newest first
     processing: { ledger: {...}, alerts: {active: n} } | null,
   }

   ShopSnapshot = {
     shopId, name,
     dataState: 'RECENT'|'STALE'|'NO_DATA',
     readingAgeSeconds: number|null,
     nodeOnline: true|false|null,
     lastNodeStatus: { status, event_at, stored_at } | null,
     reading: ReadingVM | null,       // latest reading view model
     history: [ReadingVM],            // ascending by received time, bounded
     fan: FanVM,
     smartLogic: SmartLogicVM,
   }

   ReadingVM = {
     ts, receivedAt, sequenceNumber,
     temperatureC: {v: number|null, valid: bool},
     humidityPct:  {v, valid},
     currentA:     {v, valid},
     powerW:       {v, valid},
     mq135:        {state: 'OK', v: int} | {state: 'NOT_INSTALLED'} | {state: 'NO_DATA'},
     customers: int|null,
     peopleInTotal: int|null,        // null = not provided by this source
     peopleOutTotal: int|null,
     fanLevel: 0..2|null,
   }

   FanVM = {
     recommendedLevel: 0..2|null, recommendedReason: string|null,
     requestedLevel: 0..2|null, requestedAt: unix|null, requestedCommandId: string|null,
     confirmedLevel: 0..2|null, confirmedAt: unix|null,
     commands: [ {command_id, shop_id, fan_level, status, applied_fan_level, issued_at, completed_at, error} ],
     integrationPending: bool,
     simulatedLifecycle: bool,       // true only in DEMO MODE
   }

   SmartLogicVM = {
     available: bool, integrationPending: bool,
     supervisorState: string|null,
     health: { dht11, acs712, mq135, ir_pair } | null,   // 'ok'|'warmup'|'invalid'|...
     commandedFan: 0..2|null,
     ewmaT: number|null, ewmaZ: number|null, eUsedWh: number|null,
     latestDecision: object|null,
   }

   AlertRecord = { id, shopId, ruleId, severity, message, status,
                   firstSeenTs, lastSeenTs, occurrences, acknowledgedAt,
                   resolvedAt, simulated: bool }
--------------------------------------------------------------------------- */
