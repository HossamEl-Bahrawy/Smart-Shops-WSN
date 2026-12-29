/* app.js — application bootstrap: hash router, REAL/DEMO mode manager,
   polling loop, topbar/sidebar wiring and the simulation control panel.
   Part of the Phase 1 dashboard upgrade (2026-10-22).

   Routing: #/overview · #/shop/:id · #/analytics · #/alerts · #/devices ·
            #/health   (deep-linkable; unknown hashes fall back to overview)

   Mode rules:
   - REAL mode polls the project's own Flask APIs every 5 s and NEVER falls
     back to fake data: failed sections render honest error/empty states.
   - DEMO MODE is browser-local simulation (simulation.js). It is always
     announced by the persistent banner and the top-bar chip. */

import {
  state, setMode, setScenario, on, emit,
  toast, escapeHtml, fmtInt,
  POLL_REAL_MS, POLL_REAL_SSE_MS,
} from './core.js';
import { realApi } from './api.js';
import { simulation } from './simulation.js';
import { liveFeed } from './events.js';
import { createOverviewPage } from './pages/overview.js';
import { createBranchPage } from './pages/branch.js';
import { createAnalyticsPage } from './pages/analytics.js';
import { createAlertsPage } from './pages/alerts.js';
import { createDevicesPage } from './pages/devices.js';
import { createHealthPage } from './pages/health.js';

const PAGE_META = {
  overview: { title: 'Global Overview', crumb: 'MONITORING' },
  shop: { title: 'Branch Details', crumb: 'MONITORING / BRANCH' },
  analytics: { title: 'Analytics & Energy', crumb: 'MONITORING / ANALYTICS' },
  alerts: { title: 'Alerts Center', crumb: 'MONITORING / ALERTS' },
  devices: { title: 'Devices & Fan Control', crumb: 'CONTROL' },
  health: { title: 'System & Network Health', crumb: 'DIAGNOSTICS' },
};

let page = null;            // active page instance
let currentRouteKey = null;
let realTimer = null;
let latestSnapshot = null;

const $ = (id) => document.getElementById(id);

/* ------------------------------- routing ---------------------------------- */
function parseHash() {
  const raw = (location.hash || '#/overview').replace(/^#\/?/, '');
  const [pathPart, queryPart] = raw.split('?');
  const segs = pathPart.split('/').filter(Boolean);
  const params = new URLSearchParams(queryPart || '');
  if (segs[0] === 'shop' && ['1', '2', '3'].includes(segs[1])) {
    return { name: 'shop', shopId: Number(segs[1]), params };
  }
  const known = ['overview', 'analytics', 'alerts', 'devices', 'health'];
  if (known.includes(segs[0])) {
    const route = { name: segs[0], shopId: Number(params.get('shop')) || 1, params };
    return route;
  }
  return { name: 'overview', shopId: 1, params };
}

function routeKey(route) {
  return `${route.name}:${route.name === 'shop' ? route.shopId : (['analytics', 'devices'].includes(route.name) ? route.shopId : '')}`;
}

function navigate(hash) {
  if (location.hash === hash) { handleRoute(); } else { location.hash = hash; }
}

function handleRoute() {
  const route = parseHash();
  state.route = route;
  const meta = PAGE_META[route.name];
  $('crumbTitle').textContent = meta.title;
  $('crumbEyebrow').textContent = meta.crumb;

  /* nav highlight */
  document.querySelectorAll('.nav-link').forEach((a) => {
    const active = a.dataset.route === route.name
      || (route.name === 'shop' && a.dataset.route === 'shop');
    a.classList.toggle('active', active);
  });

  /* rebuild page only when the page identity changes (keeps charts alive) */
  const key = routeKey(route);
  if (page && key === currentRouteKey) {
    page.update && page.update(latestSnapshot);
    return;
  }
  if (page && page.destroy) page.destroy();
  const root = $('pageContent');
  currentRouteKey = key;
  latestSnapshot = latestSnapshot || emptySnapshot();

  switch (route.name) {
    case 'shop': page = createBranchPage(route.shopId); break;
    case 'analytics': page = createAnalyticsPage(route.shopId); break;
    case 'alerts': page = createAlertsPage(); break;
    case 'devices': page = createDevicesPage(route.shopId); break;
    case 'health': page = createHealthPage(); break;
    default: page = createOverviewPage(); break;
  }
  page.render(root, latestSnapshot, { navigate, refresh: () => pollNow(true) });
  closeSidebar();
  root.focus({ preventScroll: false });
}

function emptySnapshot() {
  return {
    generatedAt: Math.floor(Date.now() / 1000), source: state.mode,
    apiHealthy: null,
    shops: {
      1: blankShop(1), 2: blankShop(2), 3: blankShop(3),
    },
    alerts: [], commands: [], processing: null, errors: [],
  };
}
function blankShop(id) {
  return {
    shopId: id, name: `Shop ${id}`, dataState: 'NO_DATA', readingAgeSeconds: null,
    nodeOnline: null, lastNodeStatus: null, reading: null, history: [],
    fan: { recommendedLevel: null, recommendedReason: null, requestedLevel: null, requestedAt: null, requestedCommandId: null, confirmedLevel: null, confirmedAt: null, commands: [], integrationPending: false, simulatedLifecycle: false },
    smartLogic: { available: false, integrationPending: false, supervisorState: null, health: null, commandedFan: null, ewmaT: null, ewmaZ: null, eUsedWh: null, latestDecision: null },
  };
}

/* ------------------------------ data sources ------------------------------
   Polling is the correctness fallback; SSE (events.js) makes updates timely.
   While the push channel is LIVE the safety poll slows to 15 s; when the
   channel degrades the poll returns to 5 s. Polling never stops entirely in
   REAL mode — a missed event self-heals within one poll interval. */
async function pollNow() {
  if (state.mode !== 'REAL') return;
  try {
    const snap = await realApi.snapshot();
    latestSnapshot = snap;
    state.apiHealthy = snap.apiHealthy;
    updateServiceChip();
    if (page && page.update) page.update(snap);
    hideGlobalError();
  } catch (err) {
    showGlobalError(`Live data refresh failed: ${err.message}. Values are NOT replaced with fake data — the affected cards show their last honest state.`);
    state.apiHealthy = false;
    updateServiceChip();
  }
}

function currentPollMs() {
  return liveFeed.status === 'LIVE' ? POLL_REAL_SSE_MS : POLL_REAL_MS;
}

function startRealPolling() {
  stopRealPolling();
  pollNow();
  realTimer = setInterval(pollNow, currentPollMs());
}
function stopRealPolling() {
  if (realTimer) { clearInterval(realTimer); realTimer = null; }
}
function restartPollTimer() {
  if (state.mode === 'REAL') startRealPolling();
}

/* ------------------------------ mode manager ------------------------------ */
function applyMode(mode, { announce = true } = {}) {
  const previous = state.mode;
  state.mode = mode;

  const chip = $('modeChip');
  const chipText = $('modeChipText');
  if (mode === 'DEMO') {
    chip.classList.remove('demo-off'); chip.classList.add('demo-on');
    chipText.textContent = 'DEMO MODE';
    chip.setAttribute('aria-pressed', 'true');
    $('demoBanner').hidden = false;
    $('sourceState').textContent = 'Simulation';
    $('sourceDetail').textContent = 'browser-local · no hardware';
    setSourceDot('warn', true);
  } else {
    chip.classList.remove('demo-on'); chip.classList.add('demo-off');
    chipText.textContent = 'REAL DATA';
    chip.setAttribute('aria-pressed', 'false');
    $('demoBanner').hidden = true;
    $('sourceState').textContent = 'Flask backend';
    $('sourceDetail').textContent = 'SQLite telemetry · live API';
    setSourceDot(state.apiHealthy === false ? 'bad' : state.apiHealthy ? 'good' : 'neutral', false);
  }

  if (mode === 'DEMO') {
    stopRealPolling();
    liveFeed.stop();                 // DEMO never opens a push channel
    state.feed = 'DEMO';
    simulation.setScenario(state.demoScenario || 'normal');
    simulation.start();
  } else {
    simulation.pause();
    simulation.runState = 'STOPPED';
    startRealPolling();
    liveFeed.start();                // SSE with polling fallback (REAL only)
    state.feed = liveFeed.status;
  }

  updateServiceChip();
  updateSimPanel();
  if (announce && previous !== mode) {
    toast(mode === 'DEMO'
      ? 'DEMO MODE enabled — all readings are simulated in the browser.'
      : 'REAL mode enabled — dashboard reads the project APIs.', mode === 'DEMO' ? 'warn' : 'ok');
  }
  /* re-render current page from the right source */
  currentRouteKey = null;   // force rebuild so chart tags/page bases update
  handleRoute();
}

function updateServiceChip() {
  const dot = $('apiDot');
  const text = $('apiChipText');
  if (state.mode === 'DEMO') {
    dot.className = 'status-dot warn pulse';
    text.textContent = 'Simulation active';
  } else if (state.apiHealthy === null) {
    dot.className = 'status-dot neutral';
    text.textContent = 'Checking API';
  } else if (state.apiHealthy) {
    dot.className = 'status-dot good';
    text.textContent = 'API connected';
  } else {
    dot.className = 'status-dot bad';
    text.textContent = 'API unreachable';
  }
  setSourceDot(state.mode === 'DEMO' ? 'warn' : (state.apiHealthy === false ? 'bad' : state.apiHealthy ? 'good' : 'neutral'), state.mode === 'DEMO');
}
function setSourceDot(kind, pulse) {
  const d = $('sourceDot');
  d.className = `status-dot ${kind} ${pulse ? 'pulse' : ''}`;
}

function showGlobalError(message) {
  const box = $('globalError');
  box.textContent = message;
  box.hidden = false;
}
function hideGlobalError() { $('globalError').hidden = true; }

/* ----------------------------- simulation panel --------------------------- */
function updateSimPanel() {
  const badge = $('simStateBadge');
  badge.textContent = state.simState;
  badge.className = `sim-state-badge ${state.simState === 'RUNNING' ? 'running' : state.simState === 'PAUSED' ? 'paused' : ''}`;
  $('simStart').disabled = state.simState === 'RUNNING';
  $('simPause').disabled = state.simState !== 'RUNNING';
  $('simResume').disabled = state.simState !== 'PAUSED';
  $('simTickCount').textContent = fmtInt(state.simTickCount);
  $('simReadingCount').textContent = fmtInt(state.simReadingCount);
  $('scenarioSelect').value = state.demoScenario || 'normal';
}

function openDemoPanel() {
  $('demoPanel').hidden = false;
  $('demoPanelScrim').hidden = false;
  updateSimPanel();
}
function closeDemoPanel() {
  $('demoPanel').hidden = true;
  $('demoPanelScrim').hidden = true;
}

/* --------------------------------- sidebar -------------------------------- */
function openSidebar() {
  $('sidebar').classList.add('open');
  $('sidebarScrim').hidden = false;
  $('menuToggle').setAttribute('aria-expanded', 'true');
}
function closeSidebar() {
  $('sidebar').classList.remove('open');
  $('sidebarScrim').hidden = true;
  $('menuToggle').setAttribute('aria-expanded', 'false');
}

/* --------------------------------- clock ---------------------------------- */
setInterval(() => {
  const t = $('clock');
  if (t) t.textContent = new Date().toLocaleTimeString('en-GB');
}, 1000);

/* --------------------------------- alerts badge ---------------------------- */
function updateAlertBadge(snap) {
  if (!snap) return;
  const n = (snap.alerts || []).filter((a) => a.status === 'active').length;
  const b = $('navAlertBadge');
  b.hidden = n === 0;
  b.textContent = String(n);
}

/* --------------------------------- boot ----------------------------------- */
function boot() {
  /* restore mode preference (default REAL: never silently simulate) */
  let saved = 'REAL';
  try { saved = localStorage.getItem('smartshops.mode') || 'REAL'; } catch (_) { /* noop */ }
  state.mode = saved === 'DEMO' ? 'REAL' : 'REAL';   // first paint always REAL-honest

  window.addEventListener('hashchange', handleRoute);
  handleRoute();

  /* mode chip toggles REAL <-> DEMO */
  $('modeChip').addEventListener('click', () => {
    applyMode(state.mode === 'DEMO' ? 'REAL' : 'DEMO');
  });
  $('demoExit').addEventListener('click', () => applyMode('REAL'));

  /* simulation panel controls */
  $('menuToggle').addEventListener('click', openSidebar);
  $('sidebarScrim').addEventListener('click', closeSidebar);

  /* simulation controls — every control is functional (master task §9.4) */
  $('simStart').addEventListener('click', () => {
    if (state.mode !== 'DEMO') applyMode('DEMO');
    else { simulation.start(); updateSimPanel(); }
    toast('Simulation started — readings update every 2.5 s.', 'warn');
  });
  $('simPause').addEventListener('click', () => { simulation.pause(); updateSimPanel(); toast('Simulation paused — charts and cards hold their last values.', 'warn'); });
  $('simResume').addEventListener('click', () => { simulation.resume(); updateSimPanel(); toast('Simulation resumed.', 'warn'); });
  $('simReset').addEventListener('click', () => {
    simulation.reset();
    updateSimPanel();
    toast('Simulation reset: values re-seeded, history/alerts/counters cleared, scenario back to Normal.', 'warn');
  });
  $('scenarioSelect').addEventListener('change', (e) => {
    setScenario(e.target.value);
    simulation.setScenario(e.target.value);
    updateSimPanel();
    toast(`Scenario applied: ${e.target.selectedOptions[0].textContent}`, 'warn');
  });

  /* demo panel open/close — chip long-press alternative: dedicated control */
  $('demoPanelClose').addEventListener('click', closeDemoPanel);
  $('demoPanelScrim').addEventListener('click', closeDemoPanel);
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') closeDemoPanel();
  });

  on('sim:state', () => updateSimPanel());
  on('feed:changed', (status) => {
    state.feed = state.mode === 'DEMO' ? 'DEMO' : status;
    restartPollTimer();          // adapt cadence: fast fallback / slow safety
    if (page && page.updateFeedState) page.updateFeedState();
  });
  on('snapshot', (snap) => {
    latestSnapshot = snap;
    if (state.mode === 'DEMO' && page && page.update) page.update(snap);
    updateAlertBadge(snap);
  });
  on('mode:changed', () => updateSimPanel());

  /* live feed wiring: events trigger a debounced snapshot refresh */
  liveFeed.onRefresh = () => { if (state.mode === 'REAL') pollNow(); };
  liveFeed.onPollModeChanged = () => restartPollTimer();

  /* give the top bar a visible entry point to the simulation panel */
  $('sourcePill').style.cursor = 'pointer';
  $('sourcePill').title = 'Open simulation controls (DEMO MODE)';
  $('sourcePill').addEventListener('click', () => {
    if (state.mode !== 'DEMO') { applyMode('DEMO'); }
    openDemoPanel();
  });

  applyMode('REAL', { announce: false });
  updateSimPanel();
}

document.addEventListener('DOMContentLoaded', () => {
  try {
    boot();
  } catch (e) {
    // Surface boot failures visibly (never silently half-boot the app).
    console.error('[app] boot failed:', e);
    // eslint-disable-next-line no-undef
    window.__bootError = String(e && e.stack || e);
    const box = document.getElementById('globalError');
    if (box) { box.textContent = `Dashboard failed to start: ${e.message}`; box.hidden = false; }
  }
});
