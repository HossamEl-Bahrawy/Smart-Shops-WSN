/* pages/overview.js — Page 1: Global Overview (Industrial Graphite redesign).
   Command-center entry page, designed to answer "is everything OK?" within
   seconds:
     A. Page header line — system status, mode, last update, manual refresh
     B. Global KPI row — shops live / stale / active alerts / pending commands
     C. Three shop panels — badges, four key readings, temperature sparkline,
        air-quality + fan foot row (only sensors that actually exist)
     D. Attention required — stale data, offline nodes, active alerts, failed
        commands, API unreachable (honest empty state when all is nominal)
     E. System activity — latest readings and recent commands/alerts derived
        strictly from the snapshot view model (no fabricated event log)
   Consumes the shared view model; REAL and DEMO render identically.
   No invented aggregates: every count derives from displayed sources. */

import {
  escapeHtml, fmtVal, fmtInt, fmtAge, fmtClock, fmtDateTime,
  FAN_WORDS, state,
} from '../core.js';
import {
  el, pageHead, sectionTitle, badge, statusBadge, simBadge, sevBadge,
  freshnessBadge, kpiCard, setKpi, attentionItem, activityItem, emptyState,
  statusDot, iconSvg,
} from '../components.js';
import { createSparkline, updateSparkline, destroyChart, SHOP_COLORS } from '../charts.js';

let rootEl = null;
let panels = { 1: null, 2: null, 3: null };
let sparks = { 1: null, 2: null, 3: null };
let kpis = {};
let attentionSlot = null;
let activitySlot = null;
let statusLineEl = null;
let ctxRef = null;

export function createOverviewPage() {
  return {
    render(root, snap, ctx) {
      rootEl = root; ctxRef = ctx;
      root.innerHTML = '';

      root.appendChild(pageHead(
        'Global Overview',
        'Operational posture of the three WSN shops: data freshness, key readings and fan state. Select a shop panel to open its Branch Details page.',
      ));

      /* A. status line */
      statusLineEl = el(`<div class="row" data-testid="ops-summary" style="gap:10px;margin-bottom:16px"></div>`);
      root.appendChild(statusLineEl);

      /* B. global KPI row */
      const kpiGrid = el('<div class="kpi-grid section" data-testid="global-kpis"></div>');
      kpis.live = kpiCard({ label: 'Shops with fresh data', tone: 'ok', testid: 'kpi-live' });
      kpis.stale = kpiCard({ label: 'Stale / no data', testid: 'kpi-stale' });
      kpis.alerts = kpiCard({ label: 'Active alerts', testid: 'kpi-alerts' });
      kpis.commands = kpiCard({ label: 'Commands in flight', testid: 'kpi-commands' });
      kpis.feed = kpiCard({ label: 'Live feed', testid: 'kpi-feed' });
      kpiGrid.append(kpis.live, kpis.stale, kpis.alerts, kpis.commands, kpis.feed);
      root.appendChild(kpiGrid);

      /* C. three shop panels */
      root.appendChild(sectionTitle('Shops'));
      const grid = el('<div class="grid grid-3 section"></div>');
      for (const sid of [1, 2, 3]) {
        const panel = el(`
          <article class="card shop-panel s${sid}" data-shop="${sid}" data-testid="shop-card-${sid}"
                   tabindex="0" role="link" aria-label="Open ${escapeHtml(['', 'Shop 1', 'Shop 2', 'Shop 3'][sid])} details">
            <div class="shop-head">
              <span class="shop-dot" aria-hidden="true"></span>
              <div>
                <div class="shop-name">${escapeHtml(['', 'Shop 1', 'Shop 2', 'Shop 3'][sid])}</div>
                <div class="shop-id">SHOP_ID=${sid} · ESP-NOW node</div>
              </div>
              <span class="go-link">Details →</span>
            </div>
            <div class="row" data-role="statusrow" style="min-height:24px;gap:8px"></div>
            <div class="shop-metrics" data-role="ministats"></div>
            <div class="shop-spark"><div class="chart-frame xs"><canvas data-role="spark" aria-label="Shop ${sid} temperature trend"></canvas></div></div>
            <div class="shop-foot" data-role="foot"></div>
          </article>`);
        panel.addEventListener('click', () => ctx.navigate(`#/shop/${sid}`));
        panel.addEventListener('keydown', (e) => {
          if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); ctx.navigate(`#/shop/${sid}`); }
        });
        panels[sid] = panel;
        grid.appendChild(panel);
      }
      root.appendChild(grid);

      /* D + E. attention & activity */
      const grid2 = el('<div class="grid grid-3-2 section"></div>');
      const attentionCard = el(`
        <article class="card" data-testid="attention-card">
          <div class="card-head"><div class="card-head-text">
            <span class="card-eyebrow">Operational</span>
            <h3 class="card-title">Attention required</h3>
          </div></div>
          <div data-role="attention"></div>
        </article>`);
      const activityCard = el(`
        <article class="card" data-testid="activity-card">
          <div class="card-head"><div class="card-head-text">
            <span class="card-eyebrow">System activity</span>
            <h3 class="card-title">Recent events</h3>
          </div></div>
          <div data-role="activity"></div>
        </article>`);
      attentionSlot = attentionCard.querySelector('[data-role="attention"]');
      activitySlot = activityCard.querySelector('[data-role="activity"]');
      grid2.append(attentionCard, activityCard);
      root.appendChild(grid2);

      root.appendChild(el(`
        <p class="page-footnote">
          Card values come from ${state.mode === 'DEMO' ? 'the in-browser simulation' : 'the project Flask APIs'}.
          Radio-level link metrics (RSSI, packet loss) are not provided by the current API and are therefore not shown.
        </p>`));

      this.update(snap);
    },

    update(snap) {
      if (!rootEl || !snap) return;
      renderStatusLine(snap);
      renderKpis(snap);
      for (const sid of [1, 2, 3]) renderShopPanel(sid, snap.shops[sid]);
      renderAttention(snap);
      renderActivity(snap);
    },

    destroy() {
      for (const sid of [1, 2, 3]) destroyChart(sparks[sid]);
      sparks = { 1: null, 2: null, 3: null };
      rootEl = null; panels = { 1: null, 2: null, 3: null };
      kpis = {}; attentionSlot = null; activitySlot = null; statusLineEl = null; ctxRef = null;
    },
  };
}

/* --------------------------------- A. status line -------------------------- */
function renderStatusLine(snap) {
  const elx = statusLineEl;
  elx.innerHTML = '';
  if (state.mode === 'DEMO') {
    elx.appendChild(badge('DEMO MODE — SIMULATED', 'sim'));
    elx.appendChild(el('<span class="mini" style="color:var(--text-low)">All readings are browser-local simulation</span>'));
  } else {
    const ok = snap.apiHealthy === true;
    elx.appendChild(el(`<span class="badge ${ok ? 'real' : 'crit'}">${ok ? 'REAL BACKEND DATA' : 'API UNREACHABLE'}</span>`));
    elx.appendChild(el(`<span class="mini" style="color:var(--text-low)">${ok
      ? 'Flask API connected · SSE push with polling fallback'
      : 'Waiting for the Flask backend — cards show their last honest state, nothing is fabricated'}</span>`));
  }
  elx.appendChild(el('<span class="spacer"></span>'));
  elx.appendChild(el(`<span class="mini mono" style="color:var(--text-faint)">updated ${escapeHtml(fmtClock(snap.generatedAt))}</span>`));
  const refreshBtn = el('<button class="secondary-button" type="button" style="min-height:32px;padding:4px 12px;font-size:11.5px">Refresh now</button>');
  refreshBtn.addEventListener('click', () => ctxRef && ctxRef.refresh());
  elx.appendChild(refreshBtn);
}

/* --------------------------------- B. KPI row ------------------------------ */
function renderKpis(snap) {
  const shops = [1, 2, 3].map((i) => snap.shops[i]);
  const recent = shops.filter((s) => s.dataState === 'RECENT').length;
  const stale = shops.filter((s) => s.dataState === 'STALE').length;
  const noData = shops.filter((s) => s.dataState === 'NO_DATA').length;
  const activeAlerts = snap.alerts.filter((a) => a.status === 'active');
  const critAlerts = activeAlerts.filter((a) => a.severity === 'CRITICAL').length;
  const pendingCmds = (snap.commands || []).filter((c) => ['PENDING', 'DISPATCHED', 'ACCEPTED'].includes(c.status));

  kpis.live.querySelector('[data-role="foot"]').innerHTML = 'fresh telemetry within 30 s';
  kpis.live.querySelector('[data-role="value"]').innerHTML = `${recent}<span class="kpi-unit">/ 3 shops</span>`;
  kpis.live.querySelector('[data-role="value"]').className = `kpi-value ${recent === 3 ? 'tone-ok' : recent > 0 ? 'tone-warn' : 'tone-crit'}`;

  setKpi(kpis.stale, stale + noData, {
    tone: (stale + noData) > 0 ? 'warn' : 'ok',
    footText: `${stale} stale · ${noData} without data`,
  });

  setKpi(kpis.alerts, activeAlerts.length, {
    tone: critAlerts > 0 ? 'crit' : activeAlerts.length > 0 ? 'warn' : 'ok',
    footText: critAlerts > 0
      ? `<b>${critAlerts}</b> critical · ${activeAlerts.length - critAlerts} warning/info`
      : (activeAlerts.length ? `${activeAlerts.length} non-critical` : 'no active alerts'),
  });

  setKpi(kpis.commands, pendingCmds.length, {
    tone: pendingCmds.length ? 'info' : '',
    footText: pendingCmds.length
      ? 'PENDING · DISPATCHED · ACCEPTED'
      : 'none awaiting node result',
  });

  if (state.mode === 'DEMO') {
    setKpi(kpis.feed, { text: 'DEMO', tone: 'warn' }, { footText: 'simulation · no backend feed' });
  } else {
    const feed = snap.apiHealthy === false ? { text: 'OFFLINE', tone: 'crit' } : { text: state.feed === 'LIVE' ? 'LIVE' : 'POLLING', tone: state.feed === 'LIVE' ? 'ok' : 'info' };
    setKpi(kpis.feed, feed, { footText: snap.apiHealthy === false ? 'Flask API unreachable' : (state.feed === 'LIVE' ? 'SSE push · safety poll 15 s' : 'polling fallback · 5 s cadence') });
  }
}

/* --------------------------------- C. shop panel --------------------------- */
function renderShopPanel(sid, s) {
  const card = panels[sid];
  if (!s || !card) return;
  const statusRow = card.querySelector('[data-role="statusrow"]');
  const stats = card.querySelector('[data-role="ministats"]');
  const foot = card.querySelector('[data-role="foot"]');
  statusRow.innerHTML = '';
  statusRow.appendChild(freshnessBadge(s.dataState));
  statusRow.appendChild(statusBadge(s.nodeOnline === false ? 'OFFLINE' : s.nodeOnline === true ? 'ONLINE' : 'UNKNOWN'));
  if (state.mode === 'DEMO') statusRow.appendChild(simBadge());
  const age = s.readingAgeSeconds;
  statusRow.appendChild(el(`<span class="mini mono" style="color:var(--text-faint)">${age === null ? 'no timestamps' : escapeHtml(fmtAge(age))}</span>`));

  const r = s.reading;
  const cells = [];
  const cell = (label, value, unit = '', dim = false) =>
    `<div class="mini-stat ${dim ? 'dim' : ''}"><b>${value}${unit ? `<span class="ms-unit">${escapeHtml(unit)}</span>` : ''}</b><span>${escapeHtml(label)}</span></div>`;
  cells.push(cell('Temp', r && r.temperatureC.valid ? fmtVal(r.temperatureC.v, 2) : '—', '°C', !(r && r.temperatureC.valid)));
  cells.push(cell('Humidity', r && r.humidityPct.valid ? fmtVal(r.humidityPct.v, 2) : '—', '% RH', !(r && r.humidityPct.valid)));
  cells.push(cell('People', r && r.customers !== null && r.customers !== undefined ? fmtInt(r.customers) : '—', '', !(r && r.customers !== null && r.customers !== undefined)));
  const curValid = r && r.currentA && r.currentA.valid;
  cells.push(cell('Current', curValid ? fmtVal(r.currentA.v, 2) : (r && r.currentA ? 'INVALID' : '—'), 'A', !curValid));
  stats.innerHTML = cells.join('');

  /* sparkline: temperature history (valid samples only) */
  const canvas = card.querySelector('[data-role="spark"]');
  const hist = s.history || [];
  const temps = hist.map((h) => (h.temperatureC && h.temperatureC.valid ? h.temperatureC.v : null));
  const hasTemp = temps.some((t) => t !== null);
  if (!sparks[sid] && window.Chart) sparks[sid] = createSparkline(canvas, SHOP_COLORS[sid]);
  if (sparks[sid]) {
    updateSparkline(sparks[sid], hist.map((h) => ''), temps);
    card.querySelector('.shop-spark').hidden = !hasTemp;
  }

  /* foot row: air quality (inventory-aware) + fan level (strongest evidence) */
  const mq = r && r.mq135 ? r.mq135 : null;
  let mqCell;
  if (sid !== 1) mqCell = '<span class="badge notinstalled">NOT INSTALLED</span>';
  else if (!mq || mq.state !== 'OK') mqCell = '<span class="badge dim">NO DATA</span>';
  else mqCell = `<span class="foot-val">${fmtInt(mq.v)}</span> <span>raw ADC</span>`;

  const nodeReported = r && r.fanLevel !== null && r.fanLevel !== undefined ? r.fanLevel : null;
  const fanLevel = nodeReported ?? s.fan.confirmedLevel ?? s.fan.requestedLevel ?? null;
  const fanSource = nodeReported !== null ? 'node-reported'
    : s.fan.confirmedLevel != null ? 'confirmed'
      : s.fan.requestedLevel != null ? 'requested' : '';
  const fanCell = fanLevel === null || fanLevel === undefined
    ? '<span class="badge dim">UNKNOWN</span>'
    : `<span class="foot-val">${fanLevel} · ${FAN_WORDS[fanLevel] || ''}</span>${fanSource ? `<span> (${fanSource})</span>` : ''}`;

  foot.innerHTML = `
    <span style="display:inline-flex;align-items:center;gap:8px;white-space:nowrap"><span>Air quality (MQ-135):</span> ${mqCell}</span>
    <span class="spacer"></span>
    <span style="display:inline-flex;align-items:center;gap:8px;white-space:nowrap"><span>Fan:</span> ${fanCell}</span>`;
}

/* --------------------------------- D. attention ---------------------------- */
function renderAttention(snap) {
  attentionSlot.innerHTML = '';
  const items = [];

  if (state.mode === 'REAL' && snap.apiHealthy === false) {
    items.push({ severity: 'crit', title: 'Backend API unreachable', meta: 'Cards keep their last honest state — no values are invented while the API is down.', href: '#/health', linkLabel: 'System health' });
  }
  for (const sid of [1, 2, 3]) {
    const s = snap.shops[sid];
    if (s.nodeOnline === false) {
      items.push({ severity: 'crit', title: `Shop ${sid} node reported OFFLINE`, meta: 'Gateway-reported node status — see System & Network Health for the transition record.', href: `#/shop/${sid}`, linkLabel: 'Open shop' });
    }
    if (s.dataState === 'STALE') {
      items.push({ severity: 'warn', title: `Shop ${sid} telemetry is stale`, meta: `Last reading ${s.readingAgeSeconds === null ? 'without timestamp' : escapeHtml(fmtAge(s.readingAgeSeconds))} — freshness threshold is 30 s.`, href: `#/shop/${sid}`, linkLabel: 'Open shop' });
    } else if (s.dataState === 'NO_DATA') {
      items.push({ severity: 'info', title: `Shop ${sid} has no stored readings`, meta: 'Nothing has arrived yet — the shop panel shows honest empty slots.', href: `#/shop/${sid}`, linkLabel: 'Open shop' });
    }
  }
  const failedCmds = (snap.commands || []).filter((c) => ['FAILED', 'TIMEOUT'].includes(c.status)).slice(0, 3);
  for (const c of failedCmds) {
    items.push({ severity: 'crit', title: `Fan command ${escapeHtml(c.command_id)} ${c.status.toLowerCase()} (Shop ${c.shop_id})`, meta: `level ${c.fan_level} · ${c.error ? escapeHtml(String(c.error)) : 'no error detail provided by the API'}`, href: `#/devices?shop=${c.shop_id}`, linkLabel: 'Devices' });
  }
  const active = snap.alerts.filter((a) => a.status === 'active');
  for (const a of active.slice(0, 6)) {
    const sev = a.severity === 'CRITICAL' ? 'crit' : a.severity === 'WARN' ? 'warn' : 'info';
    items.push({ severity: sev, title: `${escapeHtml(a.message)}${a.simulated ? ' <span class="badge sim">SIMULATED</span>' : ''}`, meta: `${a.ruleId} · Shop ${a.shopId} · last seen ${escapeHtml(fmtDateTime(a.lastSeenTs))}${state.mode === 'DEMO' ? ' (simulated)' : ''}`, href: `#/shop/${a.shopId}`, linkLabel: 'Open shop' });
  }

  if (!items.length) {
    attentionSlot.appendChild(emptyState(
      'All shops nominal',
      state.mode === 'DEMO'
        ? 'No attention items in the current simulation state.'
        : 'Fresh telemetry on all shops, no active alerts, no failed commands.',
      'check'));
    return;
  }
  const order = { crit: 0, warn: 1, info: 2 };
  items.sort((x, y) => (order[x.severity] - order[y.severity]));
  for (const it of items.slice(0, 9)) attentionSlot.appendChild(attentionItem(it));
  if (items.length > 9) {
    attentionSlot.appendChild(el(`<div class="mini" style="color:var(--text-faint);padding:4px 2px">+ ${items.length - 9} more — see the Alerts Center and System Health.</div>`));
  }
}

/* --------------------------------- E. activity ----------------------------- */
function renderActivity(snap) {
  activitySlot.innerHTML = '';
  const events = [];

  for (const sid of [1, 2, 3]) {
    const s = snap.shops[sid];
    if (s.reading && s.reading.receivedAt) {
      events.push({
        t: s.reading.receivedAt, kind: 'telemetry', icon: 'radio',
        html: `Shop ${sid} reading received — ${s.reading.temperatureC.valid ? `${fmtVal(s.reading.temperatureC.v, 1)} °C` : 'temperature unavailable'} · seq ${escapeHtml(fmtInt(s.reading.sequenceNumber))}`,
      });
    }
    if (s.lastNodeStatus) {
      events.push({
        t: s.lastNodeStatus.stored_at || s.lastNodeStatus.event_at, kind: 'system', icon: 'node',
        html: `Shop ${sid} node status <b>${escapeHtml(String(s.lastNodeStatus.status))}</b> (reported ${escapeHtml(fmtDateTime(s.lastNodeStatus.event_at))})`,
      });
    }
  }
  for (const c of (snap.commands || []).slice(0, 5)) {
    events.push({
      t: c.issued_at, kind: 'command', icon: 'fan',
      html: `Fan command <b>${escapeHtml(c.command_id)}</b> (Shop ${c.shop_id}) → level ${c.fan_level} ${FAN_WORDS[c.fan_level] || ''} · <b>${escapeHtml(String(c.status))}</b>${c.simulated ? ' <span class="badge sim">SIM</span>' : ''}`,
    });
  }
  for (const a of (snap.alerts || []).slice(0, 5)) {
    events.push({
      t: a.lastSeenTs, kind: 'alert', icon: 'bell',
      html: `Alert <b>${escapeHtml(a.ruleId)}</b> (Shop ${a.shopId}) ${escapeHtml(a.status)} — ${escapeHtml(a.message)}`,
    });
  }

  events.sort((x, y) => (y.t || 0) - (x.t || 0));
  if (!events.length) {
    activitySlot.appendChild(emptyState('No activity yet',
      state.mode === 'DEMO' ? 'Start the simulation to generate readings, commands and alerts.' : 'Events appear as the backend stores readings, commands and alerts.', 'clock'));
    return;
  }
  for (const ev of events.slice(0, 9)) {
    activitySlot.appendChild(activityItem({ kind: ev.kind, icon: ev.icon, html: ev.html, timeUnix: ev.t }));
  }
}
