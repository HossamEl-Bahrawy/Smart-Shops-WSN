/* pages/analytics.js — Page 3: Analytics & Energy (Industrial Graphite redesign).
   REAL mode: server-side bounded history windows (since/until/limit/offset
   on received_at) with date-range presets + custom range, per-metric charts,
   shop comparison, window statistics, and a paginated recent-readings table.

   Redesign-specific behavior:
   - occupancy renders as a STEP line (discrete people count, never smoothed);
   - the shop comparison is TIME-BUCKETED: each series is aggregated into a
     shared grid of buckets (mean of valid samples; occupancy = last valid
     value), so shops with different timestamps align on one honest axis —
     the bucketing is stated on the chart card;
   - window statistics (avg/min/max/valid count) render in a compact stat
     strip computed ONLY from valid samples;
   - charts render gaps for invalid/missing measurements (spanGaps: false).
   DEMO mode: same two live charts driven by the simulation provider.
   Energy accounting stays engine-owned: no client-side kWh estimate. */

import {
  escapeHtml, fmtVal, fmtClock, fmtDateTime, fmtAge, state, FAN_WORDS,
} from '../core.js';
import {
  el, pageHead, sectionTitle, card, badge, simBadge, shopChip, metricCard, setMetric,
  chartCard, setChartTag, dataTable, shopTabs, emptyState, pager,
} from '../components.js';
import {
  createLineChart, updateLineChart, destroyChart, createHourlyMixedChart,
  TEMP_COLOR, HUMIDITY_COLOR, CURRENT_COLOR, POWER_COLOR, MQ_COLOR, OCCUPANCY_COLOR,
  SHOP_COLORS,
} from '../charts.js';
import { realApi } from '../api.js';

let rootEl = null;
let shopId = 1;
let ctxRef = null;
let els = {};
let mainChart = null;
let compareChart = null;
let latestSnap = null;        // cached from update() for the energy card

/* ---- Hardware-Aware Power & Energy (Module 3) section state ---- */
let powerEls = {};            // per-shop card slots + daily table slot
let powerLastRefresh = 0;     // light throttle for update()-driven refresh

/* ---- Occupancy Intelligence (Module A) section state ---- */
let occEls = {};
let occChart = null;          // 60-minute occupancy time series
let hourlyChart = null;       // hourly avg occupancy vs entries (mixed)
let occShopFilter = 0;        // 0 = all shops
let peakFilters = { shopId: 0, status: 'all', date: '' };


/* window state (REAL mode) */
let range = { preset: '6h', since: null, until: null };   // since/until = unix s
let metric = 'temperature';
let windowRows = [];          // ascending ReadingVM rows for the window
let windowTotal = 0;
let tableOffset = 0;
const TABLE_PAGE = 12;
const WINDOW_LIMIT = 600;     // bounded server window for charts

const PRESETS = [
  { id: '1h', label: '1h', s: 3600 },
  { id: '6h', label: '6h', s: 6 * 3600 },
  { id: '24h', label: '24h', s: 86400 },
  { id: '7d', label: '7d', s: 7 * 86400 },
  { id: 'custom', label: 'Custom' },
];

const METRICS = {
  temperature: { label: 'Temperature (°C)', unit: '°C', color: TEMP_COLOR,
    pick: (r) => r.temperatureC, digits: 2 },
  humidity: { label: 'Humidity (% RH)', unit: '% RH', color: HUMIDITY_COLOR,
    pick: (r) => r.humidityPct, digits: 2 },
  current: { label: 'Current (A)', unit: 'A', color: CURRENT_COLOR,
    pick: (r) => r.currentA, digits: 2 },
  power: { label: 'Power (W)', unit: 'W', color: POWER_COLOR,
    pick: (r) => r.powerW, digits: 2 },
  customers: { label: 'Occupancy (people)', unit: 'people', color: OCCUPANCY_COLOR, stepped: true,
    pick: (r) => (r.customers === null || r.customers === undefined ? { v: null, valid: false } : { v: r.customers, valid: true }), digits: 0 },
  mq135: { label: 'MQ-135 raw ADC', unit: 'ADC', color: MQ_COLOR,
    pick: (r) => (r.mq135 && r.mq135.state === 'OK' ? { v: r.mq135.v, valid: true } : { v: null, valid: false }), digits: 0, shop1Only: true },
};

export function createAnalyticsPage(initialShop) {
  shopId = initialShop || 1;
  return {
    render(root, snap, ctx) {
      rootEl = root; ctxRef = ctx;
      root.innerHTML = '';

      root.appendChild(pageHead(
        'Analytics & Energy',
        'Historical windows from the backend (bounded, server-filtered on reception time). Date-range selection, shop comparison and paginated readings — real stored data only.',
      ));

      /* controls: shop tabs + range + metric */
      const controls = el('<div class="section" data-testid="analytics-controls"></div>');
      const row1 = el('<div class="row" style="flex-wrap:wrap;gap:12px"></div>');
      const tabsSlot = el('<div></div>');
      row1.appendChild(tabsSlot);
      this.renderTabs(tabsSlot);
      row1.appendChild(el('<span class="spacer"></span>'));

      const rangeWrap = el('<div class="range-controls" data-testid="range-controls"></div>');
      const seg = el('<div class="seg-control" role="group" aria-label="Date range"></div>');
      for (const p of PRESETS) {
        const b = el(`<button class="seg-button" type="button" data-preset="${p.id}" aria-pressed="${range.preset === p.id}">${p.label}</button>`);
        b.addEventListener('click', () => selectPreset(p.id));
        seg.appendChild(b);
      }
      rangeWrap.appendChild(seg);
      const custom = el(`
        <div class="range-inputs" data-role="customRange" ${range.preset === 'custom' ? '' : 'hidden'}>
          <label class="field-label" for="sinceInput" style="margin:0">From</label>
          <input type="datetime-local" id="sinceInput">
          <label class="field-label" for="untilInput" style="margin:0">To</label>
          <input type="datetime-local" id="untilInput">
          <button class="secondary-button" type="button" data-role="applyRange">Apply</button>
        </div>`);
      rangeWrap.appendChild(custom);
      row1.appendChild(rangeWrap);
      controls.appendChild(row1);

      const row2 = el('<div class="row" style="flex-wrap:wrap;gap:12px;margin-top:12px"></div>');
      row2.appendChild(el('<span class="field-label" style="margin:0">Metric</span>'));
      const metricSeg = el('<div class="seg-control" role="group" aria-label="Metric"></div>');
      for (const [id, m] of Object.entries(METRICS)) {
        if (m.shop1Only && shopId !== 1) continue;
        const b = el(`<button class="seg-button" type="button" data-metric="${id}" aria-pressed="${metric === id}">${escapeHtml(m.label)}</button>`);
        b.addEventListener('click', () => selectMetric(id));
        metricSeg.appendChild(b);
      }
      row2.appendChild(metricSeg);
      row2.appendChild(el('<span class="spacer"></span>'));
      row2.appendChild(el(`<span class="badge neutral" data-role="windowinfo" data-testid="window-info">window: —</span>`));
      controls.appendChild(row2);
      root.appendChild(controls);

      /* window statistics strip (valid samples only) */
      const statsCard = el(`
        <article class="card section" data-testid="analytics-summary">
          <div class="card-head"><div class="card-head-text">
            <h3 class="card-title">Window statistics — <span data-role="statLabel"></span></h3>
            <p class="card-sub">Computed from valid samples only; invalid readings never enter the statistics.</p>
          </div></div>
          <div class="window-stats">
            <div class="window-stat"><span>Average</span><b data-role="avg">—</b></div>
            <div class="window-stat"><span>Minimum</span><b data-role="min">—</b></div>
            <div class="window-stat"><span>Maximum</span><b data-role="max">—</b></div>
            <div class="window-stat"><span>Valid observations</span><b data-role="count">—</b></div>
          </div>
        </article>`);
      root.appendChild(statsCard);
      els.statsCard = statsCard;

      /* main metric chart */
      els.mainCard = chartCard({
        title: METRICS[metric].label,
        sub: '',
        tagKind: state.mode === 'DEMO' ? '' : 'real',
        tagText: state.mode === 'DEMO' ? 'SIMULATED DATA' : 'REAL BACKEND DATA',
        frameId: 'mainChart', emptyId: 'mainChartEmpty',
      });
      root.appendChild(els.mainCard);

      /* ================== Occupancy Intelligence (Module A) ============== */
      root.appendChild(sectionTitle('Occupancy Intelligence'));
      root.appendChild(buildOccupancySection());

      /* ===== Hardware-Aware Power & Energy Intelligence (Module 3) ======= */
      root.appendChild(sectionTitle('Hardware-Aware Power & Energy'));
      root.appendChild(buildPowerSection());

      /* shop comparison + energy */
      root.appendChild(sectionTitle('Comparison & energy'));
      const grid2 = el('<div class="grid grid-2 section" style="margin-bottom:16px"></div>');
      els.compareCard = chartCard({
        title: 'Shop comparison — all shops',
        sub: 'Shared time-bucket grid: mean of valid samples per bucket (occupancy: last valid value).',
        tagKind: state.mode === 'DEMO' ? '' : 'real',
        tagText: state.mode === 'DEMO' ? 'SIMULATED DATA' : 'REAL BACKEND DATA',
        frameId: 'compareChart', emptyId: 'compareChartEmpty',
      });
      grid2.appendChild(els.compareCard);

      grid2.appendChild(card({
        eyebrow: 'ENERGY', title: 'Energy accounting', testid: 'energy-card',
        body: `<div class="kv-list" data-role="energy"></div>`,
        foot: 'No client-side kWh estimate is computed: energy integration belongs to the Smart Logic engine, which owns trustworthy timestamps and validity gates.',
      }));
      root.appendChild(grid2);

      /* Smart Logic events in window */
      root.appendChild(card({
        eyebrow: 'SMART LOGIC EVENTS', title: 'Decisions in the selected window', testid: 'decisions-window-card',
        body: `<div data-role="decisions"></div>`,
        sub: 'From the persisted decision records (recommendations, issued commands, blocks). Rendered as a list — no fabricated chart overlay.',
      }));

      /* recent readings table */
      root.appendChild(card({
        eyebrow: 'RECENT READINGS', title: 'Readings in window (newest first)',
        sub: 'Same bounded window as the charts; received_at is backend reception time, timestamp is the device clock.',
        body: `<div data-role="readings-table" data-testid="recent-readings"></div><div data-role="tablepager"></div>`,
      }));

      /* build charts */
      mainChart = createLineChart(els.mainCard.querySelector('#mainChart'), [], [],
        { yTitle: METRICS[metric].label });
      compareChart = createLineChart(els.compareCard.querySelector('#compareChart'), [], [],
        { yTitle: METRICS[metric].label });
      occChart = createLineChart(occEls.occChart, [], [],
        { yTitle: 'Occupancy (people)' });
      hourlyChart = createHourlyMixedChart(occEls.hourlyChart, [], {});

      this.update(snap);
      /* async loads for the intelligence sections (independent of the
         snapshot cycle; each fetch degrades to its own honest state) */
      if (state.mode === 'REAL') {
        refreshOccupancySection();
        refreshPowerSection();
      }
    },

    renderTabs(tabsSlot) {
      tabsSlot.innerHTML = '';
      tabsSlot.appendChild(shopTabs(shopId, (sid) => {
        shopId = sid;
        if (ctxRef) ctxRef.navigate(`#/analytics?shop=${sid}`);
        /* MQ-135 is Shop-1-only: fall back to temperature when leaving shop 1 */
        if (!visibleMetrics().includes(metric)) selectMetric('temperature');
        renderMetricSeg();
      }));
    },

    async update(snap) {
      if (!rootEl || !snap) return;
      latestSnap = snap;
      setChartTag(els.mainCard, state.mode);
      setChartTag(els.compareCard, state.mode);

      /* Occupancy Intelligence section follows the active data source */
      if (occEls.shopCards) {
        if (state.mode === 'DEMO') renderOccupancySectionDemo();
        else renderOccupancyCardsReal();
      }

      /* Module 3 power cards refresh on the throttled poll cycle (REAL) */
      if (powerEls.shopCards && state.mode === 'REAL'
          && Date.now() - powerLastRefresh > 15000) {
        powerLastRefresh = Date.now();
        refreshPowerSection();
      }

      if (state.mode === 'DEMO') {
        renderDemo(snap);
        return;
      }

      /* REAL: resolve window bounds, fetch bounded server window */
      const { since, until } = resolveBounds();
      try {
        const win = await realApi.historyWindow(shopId, {
          since, until, limit: WINDOW_LIMIT, order: 'asc',
        });
        windowRows = win.readings;
        windowTotal = win.total;
      } catch (err) {
        windowRows = []; windowTotal = 0;
        const info = rootEl.querySelector('[data-role="windowinfo"]');
        if (info) info.textContent = `window failed: ${err.message}`;
      }
      tableOffset = 0;
      renderReal();
    },

    destroy() {
      destroyChart(mainChart); destroyChart(compareChart);
      destroyChart(occChart); destroyChart(hourlyChart);
      mainChart = compareChart = occChart = hourlyChart = null;
      rootEl = null; els = {}; occEls = {}; ctxRef = null;
      windowRows = []; windowTotal = 0; latestSnap = null;
    },
  };
}

/* ------------------------------- builders --------------------------------- */
function visibleMetrics() {
  return Object.entries(METRICS).filter(([id, m]) => !(m.shop1Only && shopId !== 1)).map(([id]) => id);
}

function renderMetricSeg() {
  const seg = rootEl.querySelector('[data-metric]') && rootEl.querySelectorAll('[data-metric]');
  if (!seg) return;
  seg.forEach((b) => {
    const available = !METRICS[b.dataset.metric].shop1Only || shopId === 1;
    b.hidden = !available;
    b.setAttribute('aria-pressed', String(metric === b.dataset.metric));
  });
}

function resolveBounds() {
  if (range.preset === 'custom' && range.since && range.until) {
    return { since: range.since, until: range.until };
  }
  const p = PRESETS.find((x) => x.id === range.preset);
  const now = Math.floor(Date.now() / 1000);
  return { since: p && p.s ? now - p.s : null, until: null };
}

function selectPreset(id) {
  range.preset = id;
  if (id !== 'custom') { range.since = null; range.until = null; }
  const seg = rootEl.querySelectorAll('[data-preset]');
  seg.forEach((b) => b.setAttribute('aria-pressed', String(b.dataset.preset === id)));
  const customBox = rootEl.querySelector('[data-role="customRange"]');
  if (customBox) customBox.hidden = id !== 'custom';
  refreshWindow();
}

function selectMetric(id) {
  metric = id;
  const seg = rootEl.querySelectorAll('[data-metric]');
  seg.forEach((b) => b.setAttribute('aria-pressed', String(b.dataset.metric === id)));
  const titleEl = els.mainCard.querySelector('.card-title');
  if (titleEl) titleEl.textContent = METRICS[metric].label;
  const statLabel = els.statsCard.querySelector('[data-role="statLabel"]');
  if (statLabel) statLabel.textContent = METRICS[metric].label;
  if (mainChart) mainChart.options.scales.y.title.text = METRICS[metric].label;
  refreshWindow();
}

async function refreshWindow() {
  if (state.mode !== 'REAL' || !rootEl) return;
  const { since, until } = resolveBounds();
  try {
    const win = await realApi.historyWindow(shopId, {
      since, until, limit: WINDOW_LIMIT, order: 'asc',
    });
    windowRows = win.readings;
    windowTotal = win.total;
  } catch (err) {
    windowRows = []; windowTotal = 0;
  }
  tableOffset = 0;
  renderReal();
}

/* Time-bucket aggregation on a shared grid — honest alignment for shops with
   different reading timestamps. agg 'avg' = mean of valid samples per bucket
   (continuous metrics); 'last' = last valid sample (discrete occupancy). */
function bucketGrid(t0, t1, n = 40) {
  const span = Math.max(1, t1 - t0);
  const step = span / n;
  const edges = Array.from({ length: n + 1 }, (_, i) => t0 + i * step);
  return { edges, step };
}

function bucketData(rows, edges, pick, agg = 'avg') {
  const out = new Array(edges.length - 1).fill(null);
  for (let b = 0; b < edges.length - 1; b++) {
    const lo = edges[b], hi = edges[b + 1];
    const vals = [];
    let last = null;
    for (const r of rows) {
      const t = r.receivedAt || r.ts;
      if (t === null || t === undefined || t < lo || t >= hi) continue;
      const m = pick(r);
      if (m && m.valid && m.v !== null && m.v !== undefined) {
        vals.push(m.v);
        last = m.v;
      }
    }
    if (vals.length) out[b] = agg === 'last' ? last : vals.reduce((a, c) => a + c, 0) / vals.length;
  }
  return out;
}

/* ------------------------------ REAL render ------------------------------- */
function renderReal() {
  const m = METRICS[metric];
  const rows = windowRows;
  const labels = rows.map((r) => fmtClock(r.receivedAt || r.ts));
  const series = [{
    label: m.label,
    data: rows.map((r) => (m.pick(r).valid ? m.pick(r).v : null)),
    color: m.color, unit: m.unit, stepped: !!m.stepped,
  }];

  updateLineChart(mainChart, labels, series);
  if (mainChart) mainChart.options.scales.y.title.text = m.label;

  const sub = els.mainCard.querySelector('[data-role="chartsub"]');
  if (sub) {
    sub.textContent = m.stepped
      ? `${m.unit} · step line — occupancy is a discrete count, never smoothed · gaps = missing samples`
      : `${m.unit} · window filtered on received_at · gaps in invalid data are NOT connected`;
  }

  /* comparison chart — shared bucket grid across all three shops */
  const { since, until } = resolveBounds();
  const tasks = [1, 2, 3].map(async (sid) => {
    try {
      const win = await realApi.historyWindow(sid, { since, until, limit: WINDOW_LIMIT, order: 'asc' });
      return { sid, rows: win.readings };
    } catch (_) { return { sid, rows: [] }; }
  });
  Promise.all(tasks).then((all) => {
    if (!rootEl) return;
    const known = all.filter((a) => a.rows.length);
    const t0 = since ?? Math.min(...known.map((a) => a.rows[0].receivedAt || a.rows[0].ts));
    const t1 = until ?? Math.max(...known.map((a) => a.rows[a.rows.length - 1].receivedAt || a.rows[a.rows.length - 1].ts), Math.floor(Date.now() / 1000));
    const { edges } = bucketGrid(t0, t1, 40);
    const cmpLabels = edges.slice(0, -1).map((t) => fmtClock(Math.round(t)));
    const cmpSeries = all.map(({ sid, rows: r }) => ({
      label: `Shop ${sid}`,
      data: bucketData(r, edges, METRICS[metric].pick, METRICS[metric].stepped ? 'last' : 'avg'),
      color: SHOP_COLORS[sid],
      unit: METRICS[metric].unit,
    }));
    updateLineChart(compareChart, cmpLabels, cmpSeries);
    toggleEmpty(els.compareCard, 'compareChartEmpty', known.length > 0,
      'No comparable history', 'Readings appear as the backend stores them.');
  });

  /* window statistics from valid samples only */
  const vals = rows.map((r) => m.pick(r)).filter((x) => x.valid && x.v !== null).map((x) => x.v);
  const statEls = {
    avg: els.statsCard.querySelector('[data-role="avg"]'),
    min: els.statsCard.querySelector('[data-role="min"]'),
    max: els.statsCard.querySelector('[data-role="max"]'),
    count: els.statsCard.querySelector('[data-role="count"]'),
  };
  if (vals.length) {
    const avg = vals.reduce((a, b) => a + b, 0) / vals.length;
    statEls.avg.textContent = `${fmtVal(avg, m.digits)}${m.unit && m.unit !== 'people' && m.unit !== 'ADC' ? ` ${m.unit}` : ''}`;
    statEls.min.textContent = `${fmtVal(Math.min(...vals), m.digits)}${m.unit && m.unit !== 'people' && m.unit !== 'ADC' ? ` ${m.unit}` : ''}`;
    statEls.max.textContent = `${fmtVal(Math.max(...vals), m.digits)}${m.unit && m.unit !== 'people' && m.unit !== 'ADC' ? ` ${m.unit}` : ''}`;
    statEls.count.textContent = `${vals.length} / ${rows.length}`;
  } else {
    for (const elx of Object.values(statEls)) elx.textContent = '—';
  }
  const statLabel = els.statsCard.querySelector('[data-role="statLabel"]');
  if (statLabel) statLabel.textContent = m.label;

  const info = rootEl.querySelector('[data-role="windowinfo"]');
  const trunc = windowTotal > rows.length
    ? ` · showing first ${rows.length} of ${windowTotal} (raise limit by narrowing the range)` : '';
  if (info) {
    info.textContent = `window: ${since ? fmtDateTime(since) : 'beginning'} → ${until ? fmtDateTime(until) : 'now'} · ${rows.length} rows${trunc}`;
  }

  toggleEmpty(els.mainCard, 'mainChartEmpty', vals.length >= 2,
    `No valid ${m.label} data in the window`,
    'Readings appear as the backend stores them; invalid samples stay gaps.');

  renderEnergyReal();
  renderDecisionsWindow(since, until);
  renderReadingsTable();
}

async function renderDecisionsWindow(since, until) {
  const slot = rootEl.querySelector('[data-role="decisions"]');
  if (!slot) return;
  try {
    const res = await realApi.listDecisions({
      shopId, since, until, limit: 12, offset: 0,
    });
    const ds = res.decisions || [];
    if (!ds.length) {
      slot.innerHTML = '';
      slot.appendChild(emptyState('No decisions stored in this window',
        'The engine persists decisions when telemetry is processed.', 'layers'));
      return;
    }
    const rows = ds.map((d) => {
      const dec = d.decision || {};
      const fc = dec.feasible_command || {};
      const action = fc.action || '—';
      const level = dec.desired_action && dec.desired_action.fan_level !== undefined
        ? `${dec.desired_action.fan_level} ${FAN_WORDS[dec.desired_action.fan_level] || ''}` : '—';
      const reason = fc.block_reason || fc.reason || '';
      return `
        <tr data-testid="decision-window-row">
          <td class="num">${escapeHtml(fmtDateTime(Math.round(d.tick_ts)))}</td>
          <td class="num">${escapeHtml(String(dec.supervisor_state || '—'))}</td>
          <td class="num">${escapeHtml(level)}</td>
          <td>${escapeHtml(action)}${reason ? ` <span class="mini" style="color:var(--text-faint)">${escapeHtml(reason)}</span>` : ''}</td>
        </tr>`;
    }).join('');
    slot.innerHTML = '';
    slot.appendChild(dataTable(
      [{ label: 'Decision time (tick)' }, { label: 'Supervisor' }, { label: 'Recommended' }, { label: 'Gate outcome / reason' }],
      rows,
    ));
  } catch (err) {
    slot.innerHTML = '';
    slot.appendChild(emptyState('Could not load decisions', err.message, 'alert'));
  }
}

function renderEnergyReal() {
  const energyEl = rootEl.querySelector('[data-role="energy"]');
  const s = latestSnap ? latestSnap.shops[shopId] : null;
  const eUsed = s && s.smartLogic ? s.smartLogic.eUsedWh : null;
  const hasValidCurrent = windowRows.some((r) => r.currentA && r.currentA.valid);
  energyEl.innerHTML = `
    <div class="kv-row"><span class="k">Engine-integrated energy (e_used_wh)</span><span class="v">${eUsed === null || eUsed === undefined ? '— (engine has not integrated energy)' : `${fmtVal(eUsed, 3)} Wh`}</span></div>
    <div class="kv-row"><span class="k">Provenance</span><span class="v mono">theoretical_estimated_unverified</span></div>
    <div class="kv-row"><span class="k">Measured power in window</span><span class="v plain">${hasValidCurrent ? 'present — P = 5.0 V × I, ACS712-20A (0.100 V/A)' : 'no valid current in window — power withheld, never estimated'}</span></div>
    <div class="kv-row"><span class="k">Client-side kWh estimate</span><span class="v plain" style="color:var(--text-faint)">deliberately not computed</span></div>`;
  if (!eUsed) {
    energyEl.appendChild(el('<div style="padding-top:6px"></div>'))
      .appendChild(badge('energy unavailable — not fabricated', 'dim'));
  }
}

function renderReadingsTable() {
  const tableSlot = rootEl.querySelector('[data-role="readings-table"]');
  const pagerSlot = rootEl.querySelector('[data-role="tablepager"]');
  if (!tableSlot) return;
  const desc = [...windowRows].reverse();
  const pageRows = desc.slice(tableOffset, tableOffset + TABLE_PAGE);
  if (desc.length === 0) {
    tableSlot.innerHTML = '';
    tableSlot.appendChild(emptyState('No readings in the window',
      'The backend has not stored readings for this shop in the selected range.', 'chart'));
    if (pagerSlot) pagerSlot.innerHTML = '';
    return;
  }
  const rows = pageRows.map((h) => `
    <tr>
      <td class="num">${escapeHtml(fmtDateTime(h.receivedAt || h.ts))}</td>
      <td class="num">${h.temperatureC && h.temperatureC.valid ? fmtVal(h.temperatureC.v, 2) : '—'}</td>
      <td class="num">${h.humidityPct && h.humidityPct.valid ? fmtVal(h.humidityPct.v, 2) : '—'}</td>
      <td class="num">${h.currentA && h.currentA.valid ? fmtVal(h.currentA.v, 2) : (h.currentA ? 'INVALID' : '—')}</td>
      <td class="num">${h.powerW && h.powerW.valid ? fmtVal(h.powerW.v, 2) : '—'}</td>
      <td class="num">${h.customers ?? '—'}</td>
      <td class="num">${h.fanLevel !== null && h.fanLevel !== undefined ? `${h.fanLevel} ${FAN_WORDS[h.fanLevel] || ''}` : '—'}</td>
      ${shopId === 1 ? `<td class="num">${h.mq135 && h.mq135.state === 'OK' ? h.mq135.v : '—'}</td>` : ''}
    </tr>`).join('');
  const cols = [
    { label: 'Received' }, { label: 'Temp (°C)' }, { label: 'Humidity (%)' },
    { label: 'Current (A)', num: true }, { label: 'Power (W)', num: true },
    { label: 'Customers', num: true }, { label: 'Node fan level', num: true },
    ...(shopId === 1 ? [{ label: 'MQ-135 ADC', num: true }] : []),
  ];
  tableSlot.innerHTML = '';
  tableSlot.appendChild(dataTable(cols, rows));
  if (pagerSlot) {
    pagerSlot.innerHTML = '';
    pagerSlot.appendChild(pager({
      offset: tableOffset, limit: TABLE_PAGE, total: windowRows.length,
      onPage: (next) => { tableOffset = next; renderReadingsTable(); },
    }));
  }
}

/* ------------------------------ DEMO render ------------------------------- */
function renderDemo(snap) {
  const s = snap.shops[shopId];
  if (!s) return;
  const hist = s.history || [];
  const m = METRICS[metric] || METRICS.temperature;
  const labels = hist.map((h) => fmtClock(h.receivedAt || h.ts));
  const series = [{ label: m.label, data: hist.map((h) => (m.pick(h).valid ? m.pick(h).v : null)), color: m.color, unit: m.unit, stepped: !!m.stepped }];
  updateLineChart(mainChart, labels, series);
  if (mainChart) mainChart.options.scales.y.title.text = m.label;
  const cmpSeries = [1, 2, 3].map((sid) => {
    const sh = snap.shops[sid];
    const h = sh ? (sh.history || []) : [];
    return {
      label: `Shop ${sid}`,
      data: h.map((x) => (m.pick(x).valid ? m.pick(x).v : null)),
      color: SHOP_COLORS[sid], unit: m.unit,
    };
  });
  updateLineChart(compareChart, labels, cmpSeries);
  toggleEmpty(els.mainCard, 'mainChartEmpty', hist.length >= 2,
    'No history yet', 'Start or resume the simulation to populate charts.');
  toggleEmpty(els.compareCard, 'compareChartEmpty', hist.length >= 2,
    'No comparison data', 'Simulation history feeds all three shops.');
  const info = rootEl.querySelector('[data-role="windowinfo"]');
  if (info) info.textContent = `window: last ${hist.length} simulated readings · bounded`;

  const statEls = {
    avg: els.statsCard.querySelector('[data-role="avg"]'),
    min: els.statsCard.querySelector('[data-role="min"]'),
    max: els.statsCard.querySelector('[data-role="max"]'),
    count: els.statsCard.querySelector('[data-role="count"]'),
  };
  const lastReading = s.reading;
  statEls.avg.textContent = lastReading && m.pick(lastReading).valid ? fmtVal(m.pick(lastReading).v, m.digits) : '—';
  statEls.min.textContent = '—';
  statEls.max.textContent = '—';
  statEls.count.textContent = String(hist.length);
  const statLabel = els.statsCard.querySelector('[data-role="statLabel"]');
  if (statLabel) statLabel.textContent = m.label;
  /* honest DEMO note under the stats */
  let demoNote = els.statsCard.querySelector('[data-role="demoNote"]');
  if (!demoNote) {
    demoNote = el('<p class="card-sub" data-role="demoNote" style="margin-top:10px"></p>');
    els.statsCard.querySelector('.window-stats').after(demoNote);
  }
  demoNote.textContent = 'DEMO MODE: min/max are REAL-mode window statistics; the value shown is the latest simulated reading.';

  const energyEl = rootEl.querySelector('[data-role="energy"]');
  const eUsed = s.smartLogic && s.smartLogic.eUsedWh;
  energyEl.innerHTML = `
    <div class="kv-row"><span class="k">Engine-integrated energy (simulated)</span><span class="v">${eUsed === null || eUsed === undefined ? '—' : `${fmtVal(eUsed, 3)} Wh`}</span></div>
    <div class="kv-row"><span class="k">Client-side kWh estimate</span><span class="v plain" style="color:var(--text-faint)">deliberately not computed</span></div>`;
  energyEl.appendChild(el('<div style="padding-top:8px"></div>')).appendChild(simBadge('DEMO energy values are simulated'));

  const decSlot = rootEl.querySelector('[data-role="decisions"]');
  decSlot.innerHTML = '';
  decSlot.appendChild(emptyState('Decision history is a REAL-mode view',
    'DEMO MODE never fabricates engine decisions — the simulated recommendation lives on the Branch and Devices pages, clearly labelled.', 'layers'));

  const tableSlot = rootEl.querySelector('[data-role="readings-table"]');
  const pagerSlot = rootEl.querySelector('[data-role="tablepager"]');
  if (hist.length === 0) {
    tableSlot.innerHTML = '';
    tableSlot.appendChild(emptyState('No readings in the window', 'Switch the scenario back to Normal to repopulate.', 'chart'));
    if (pagerSlot) pagerSlot.innerHTML = '';
    return;
  }
  const rows = [...hist].reverse().slice(0, 12).map((h) => `
    <tr>
      <td class="num">${escapeHtml(fmtDateTime(h.receivedAt || h.ts))}</td>
      <td class="num">${h.temperatureC && h.temperatureC.valid ? fmtVal(h.temperatureC.v, 2) : '—'}</td>
      <td class="num">${h.humidityPct && h.humidityPct.valid ? fmtVal(h.humidityPct.v, 2) : '—'}</td>
      <td class="num">${h.currentA && h.currentA.valid ? fmtVal(h.currentA.v, 2) : (h.currentA ? 'INVALID' : '—')}</td>
      <td class="num">${h.powerW && h.powerW.valid ? fmtVal(h.powerW.v, 2) : '—'}</td>
      <td class="num">${h.customers ?? '—'}</td>
      <td class="num">${h.fanLevel !== null && h.fanLevel !== undefined ? h.fanLevel : '—'}</td>
      ${shopId === 1 ? `<td class="num">${h.mq135 && h.mq135.state === 'OK' ? h.mq135.v : '—'}</td>` : ''}
    </tr>`).join('');
  const cols = [
    { label: 'Received' }, { label: 'Temp (°C)' }, { label: 'Humidity (%)' },
    { label: 'Current (A)', num: true }, { label: 'Power (W)', num: true },
    { label: 'Customers', num: true }, { label: 'Fan level', num: true },
    ...(shopId === 1 ? [{ label: 'MQ-135 ADC', num: true }] : []),
  ];
  tableSlot.innerHTML = '';
  tableSlot.appendChild(dataTable(cols, rows));
  if (pagerSlot) pagerSlot.innerHTML = '';
}

/* -------------------------------- helpers --------------------------------- */
function toggleEmpty(cardEl, emptyId, hasData, title, sub) {
  const empty = cardEl && cardEl.querySelector(`#${emptyId}`);
  if (!empty) return;
  empty.hidden = hasData;
  if (!hasData) {
    empty.innerHTML = `<b>${escapeHtml(title)}</b><span>${escapeHtml(sub)}</span>`;
  }
}


/* =========================================================================
   OCCUPANCY INTELLIGENCE (Module A) — REAL data from the additive
   /api/occupancy-analytics endpoints; DEMO MODE renders the browser-local
   simulated analytics (clearly labelled). Occupancy averages and visitor
   counts stay distinct everywhere; missing data is UNAVAILABLE, never zero.
   ========================================================================= */
function buildOccupancySection() {
  const wrap = el('<div class="section" data-testid="occupancy-intelligence"></div>');

  /* A. three-shop overview cards */
  const overviewGrid = el('<div class="grid grid-3 section" style="margin-bottom:16px" data-testid="occ-overview"></div>');
  occEls.shopCards = {};
  for (const sid of [1, 2, 3]) {
    const c = card({
      eyebrow: `SHOP ${sid}`, title: 'Live occupancy', testid: `occ-card-${sid}`,
      body: `<div class="occ-shop-card" data-role="body">
               <div class="occ-current"><span class="occ-current-value" data-role="current">—</span>
               <span class="occ-current-unit">people now</span></div>
               <div class="row" style="gap:8px;margin-top:6px" data-role="badges"></div>
               <div class="kv-list" style="margin-top:10px" data-role="rows"></div>
             </div>`,
      foot: 'Occupancy averages and visitor counts are distinct metrics.',
    });
    occEls.shopCards[sid] = c;
    overviewGrid.appendChild(c);
  }
  wrap.appendChild(overviewGrid);

  /* B. live occupancy trend (60 min) + traffic intelligence */
  const gridB = el('<div class="grid grid-3-2 section" style="margin-bottom:16px"></div>');
  const chartCardEl = el(`
    <article class="card" data-testid="occ-trend-card">
      <div class="card-head"><div class="card-head-text">
        <h3 class="card-title">Occupancy — last 60 minutes</h3>
        <p class="card-sub">Validated current occupancy per shop · step line (discrete people) · gaps are missing samples</p>
      </div>
      <div class="card-head-actions"><span class="chart-tag real" data-role="occTag">REAL BACKEND DATA</span></div></div>
      <div class="row" style="flex-wrap:wrap;gap:10px;margin-bottom:8px">
        <div class="seg-control" role="group" aria-label="Occupancy chart shops" data-role="occShops"></div>
      </div>
      <div class="chart-frame"><canvas data-role="occChart" role="img" aria-label="Occupancy time series"></canvas>
        <div class="chart-empty" data-role="occEmpty" hidden><b>No occupancy data yet</b><span>Charts fill automatically once validated readings arrive.</span></div>
      </div>
    </article>`);
  gridB.appendChild(chartCardEl);
  occEls.occChart = chartCardEl.querySelector('[data-role="occChart"]');
  occEls.occEmpty = chartCardEl.querySelector('[data-role="occEmpty"]');
  occEls.occTag = chartCardEl.querySelector('[data-role="occTag"]');
  const seg = chartCardEl.querySelector('[data-role="occShops"]');
  for (const opt of [{ id: 0, label: 'All shops' }, { id: 1, label: 'Shop 1' },
                     { id: 2, label: 'Shop 2' }, { id: 3, label: 'Shop 3' }]) {
    const b = el(`<button class="seg-button" type="button" aria-pressed="${occShopFilter === opt.id}">${opt.label}</button>`);
    b.addEventListener('click', () => {
      occShopFilter = opt.id;
      seg.querySelectorAll('button').forEach((x) => x.setAttribute('aria-pressed', 'false'));
      b.setAttribute('aria-pressed', 'true');
      if (state.mode === 'REAL') refreshOccupancySection();
    });
    seg.appendChild(b);
  }

  const trafficCard = card({
    eyebrow: 'TRAFFIC INTELLIGENCE', title: 'Selected shop status', testid: 'occ-traffic-card',
    body: `<div class="kv-list" data-role="traffic"></div>`,
    foot: 'Traffic classification uses the 5-minute average (QUIET 0-2 · MODERATE 3-5 · BUSY >= 6). Raw occupancy is reported separately.',
  });
  occEls.trafficCard = trafficCard.querySelector('[data-role="traffic"]');
  gridB.appendChild(trafficCard);
  wrap.appendChild(gridB);

  /* C. hourly occupancy vs entry volume */
  const hourlyCardEl = el(`
    <article class="card section" style="margin-bottom:16px" data-testid="occ-hourly-card">
      <div class="card-head"><div class="card-head-text">
        <h3 class="card-title">Hourly occupancy vs entry volume</h3>
        <p class="card-sub">Average occupancy (line, people) against total entries (bars) per hour — two different metrics: the busiest OCCUPANCY hour and the highest TRAFFIC hour never merge.</p>
      </div>
      <div class="card-head-actions"><span class="chart-tag real" data-role="hourlyTag">REAL BACKEND DATA</span></div></div>
      <div class="chart-frame md"><canvas data-role="hourlyChart" role="img" aria-label="Hourly occupancy and entries"></canvas>
        <div class="chart-empty" data-role="hourlyEmpty" hidden><b>No hourly aggregates yet</b><span>Hours appear as validated occupancy is processed.</span></div>
      </div>
      <div class="kv-list" style="margin-top:10px" data-role="hourlySummary"></div>
    </article>`);
  occEls.hourlyChart = hourlyCardEl.querySelector('[data-role="hourlyChart"]');
  occEls.hourlyEmpty = hourlyCardEl.querySelector('[data-role="hourlyEmpty"]');
  occEls.hourlyTag = hourlyCardEl.querySelector('[data-role="hourlyTag"]');
  occEls.hourlySummary = hourlyCardEl.querySelector('[data-role="hourlySummary"]');
  wrap.appendChild(hourlyCardEl);

  /* D. peak event history with filters */
  const peaksCard = card({
    eyebrow: 'PEAK EVENTS', title: 'Peak history', testid: 'occ-peaks-card',
    sub: 'Hysteresis detection: starts when the 5-minute average holds >= 6 people for 3 consecutive valid readings, ends when it holds <= 4 for 3 consecutive valid readings. Active events have no end time.',
    body: `
      <div class="row" style="flex-wrap:wrap;gap:10px;margin-bottom:10px" data-role="peakFilters">
        <select class="demo-panel-label" data-role="peakShop" aria-label="Filter by shop" style="min-width:110px">
          <option value="0">All shops</option><option value="1">Shop 1</option>
          <option value="2">Shop 2</option><option value="3">Shop 3</option>
        </select>
        <select class="demo-panel-label" data-role="peakStatus" aria-label="Filter by status" style="min-width:130px">
          <option value="all">All statuses</option>
          <option value="ACTIVE">ACTIVE</option>
          <option value="COMPLETED">COMPLETED</option>
        </select>
        <input type="date" data-role="peakDate" aria-label="Filter by start date">
        <button class="secondary-button" type="button" data-role="peakApply">Apply filters</button>
      </div>
      <div data-role="peaksTable"></div><div data-role="peaksPager"></div>`,
  });
  const applyBtn = peaksCard.querySelector('[data-role="peakApply"]');
  applyBtn.addEventListener('click', () => {
    peakFilters = {
      shopId: Number(peaksCard.querySelector('[data-role="peakShop"]').value) || 0,
      status: peaksCard.querySelector('[data-role="peakStatus"]').value,
      date: peaksCard.querySelector('[data-role="peakDate"]').value || '',
    };
    if (state.mode === 'REAL') refreshPeaks(0);
  });
  occEls.peaksTable = peaksCard.querySelector('[data-role="peaksTable"]');
  occEls.peaksPager = peaksCard.querySelector('[data-role="peaksPager"]');
  wrap.appendChild(peaksCard);

  /* E. shop behaviour profile */
  const profileCard = card({
    eyebrow: 'SHOP BEHAVIOUR PROFILE', title: 'Selected shop profile', testid: 'occ-profile-card',
    body: `<div class="row" style="flex-wrap:wrap;gap:10px;margin-bottom:10px" data-role="profilePick"></div>
           <div class="kv-list" data-role="profileBody"></div>`,
    foot: 'A recurring daily pattern is only claimed after at least three complete observed days — until then the profile is labelled insufficient history.',
  });
  const pick = profileCard.querySelector('[data-role="profilePick"]');
  for (const sid of [1, 2, 3]) {
    const b = el(`<button class="seg-button" type="button" aria-pressed="${sid === 1}">Shop ${sid}</button>`);
    b.addEventListener('click', () => {
      pick.querySelectorAll('button').forEach((x) => x.setAttribute('aria-pressed', 'false'));
      b.setAttribute('aria-pressed', 'true');
      occProfileShop = sid;
      if (state.mode === 'REAL') refreshProfile();
      else renderProfileDemo();
    });
    pick.appendChild(b);
  }
  occEls.profileBody = profileCard.querySelector('[data-role="profileBody"]');
  wrap.appendChild(profileCard);

  return wrap;
}

let occProfileShop = 1;

/* ------------------------------ REAL renderers ---------------------------- */
async function refreshOccupancySection() {
  if (state.mode !== 'REAL' || !rootEl) return;
  renderOccupancyCardsReal();
  await Promise.all([
    refreshOccChart(),
    refreshHourly(),
    refreshPeaks(0),
    refreshProfile(),
  ]);
}

function occVMFor(sid) {
  return (latestSnap && latestSnap.shops[sid] && latestSnap.shops[sid].occupancy)
    || null;
}

function renderOccupancyCardsReal() {
  for (const sid of [1, 2, 3]) {
    const cardEl = occEls.shopCards[sid];
    if (!cardEl) continue;
    const vm = occVMFor(sid);
    const currentEl = cardEl.querySelector('[data-role="current"]');
    const badges = cardEl.querySelector('[data-role="badges"]');
    const rows = cardEl.querySelector('[data-role="rows"]');
    if (!vm || !vm.available) {
      currentEl.textContent = '—';
      currentEl.classList.add('dim');
      badges.innerHTML = '<span class="badge dim">NO DATA</span>';
      rows.innerHTML = kvRows([
        ['Occupancy', 'no validated occupancy processed yet'],
        ['Note', 'values appear as the backend accepts readings'],
      ]);
      continue;
    }
    currentEl.textContent = vm.current === null ? '—' : String(vm.current);
    currentEl.classList.toggle('dim', vm.current === null);
    badges.innerHTML = '';
    badges.appendChild(badge(vm.trafficStatus,
      vm.trafficStatus === 'BUSY' ? 'crit' : vm.trafficStatus === 'MODERATE' ? 'warn'
        : vm.trafficStatus === 'QUIET' ? 'ok' : 'dim'));
    if (vm.dataStatus === 'STALE') badges.appendChild(badge('STALE', 'warn'));
    if (vm.peak && vm.peak.active) badges.appendChild(badge('PEAK ACTIVE', 'crit'));
    const trendTxt = vm.trend && vm.trend.reliable
      ? `${vm.trend.direction} (${fmtVal(vm.trend.slopePerMinute, 2)}/min)`
      : 'UNAVAILABLE';
    const fcTxt = vm.forecast && vm.forecast.method !== 'UNAVAILABLE'
      ? `${vm.forecast.value === null ? '—' : vm.forecast.value} · ${vm.forecast.method}${vm.forecast.reliable ? '' : ' (low reliability)'}`
      : 'UNAVAILABLE';
    rows.innerHTML = kvRows([
      ['5-min average', vm.avg5m === null ? '— (insufficient coverage)' : fmtVal(vm.avg5m, 2)],
      ['15-min average', vm.avg15m === null ? '— (insufficient coverage)' : fmtVal(vm.avg15m, 2)],
      ['Net visitors (15m)', vm.net15m === null ? 'UNAVAILABLE (counters)' : signed(vm.net15m)],
      ['Traffic trend', trendTxt],
      ['Forecast (5m)', fcTxt],
      ['Last update', vm.lastUpdated ? `${fmtClock(vm.lastUpdated)} (${fmtAge(latestSnap.generatedAt - vm.lastUpdated)} ago)` : '—'],
    ]);
  }
}

async function refreshOccChart() {
  if (!occChart) return;
  const sids = occShopFilter === 0 ? [1, 2, 3] : [occShopFilter];
  const now = Math.floor(Date.now() / 1000);
  const since = now - 3600;
  const results = await Promise.all(sids.map(async (sid) => {
    try {
      const body = await realApi.occupancyHistory(sid, { since, limit: 400 });
      return { sid, rows: body.history || [] };
    } catch (_) { return { sid, rows: [] }; }
  }));
  const known = results.filter((r) => r.rows.length);
  const labels = [];
  const seen = new Set();
  for (const r of known) {
    for (const row of r.rows) {
      if (!seen.has(row.received_at)) { seen.add(row.received_at); labels.push(row.received_at); }
    }
  }
  labels.sort((a, b) => a - b);
  const labelStrings = labels.map((t) => fmtClock(t));
  const series = results.map(({ sid, rows }) => {
    const byTs = new Map(rows.map((r) => [r.received_at, r.occupancy]));
    return {
      label: `Shop ${sid}`,
      data: labels.map((t) => (byTs.has(t) ? byTs.get(t) : null)),
      color: SHOP_COLORS[sid], unit: 'people', stepped: true,
    };
  });
  updateLineChart(occChart, labelStrings, series);
  const hasData = known.some((r) => r.rows.length >= 2);
  occEls.occEmpty.hidden = hasData;
}

async function refreshHourly() {
  if (!hourlyChart) return;
  let rows = [];
  try {
    const body = await realApi.occupancyHourly(
      occShopFilter === 0 ? {} : { shopId: occShopFilter, limit: 24 });
    rows = body.hourly || [];
  } catch (_) { rows = []; }
  occEls.hourlyTag.textContent = 'REAL BACKEND DATA';
  const ascending = [...rows].reverse();
  const labels = ascending.map((r) => `${String(new Date(r.hour_bucket * 1000).getHours()).padStart(2, '0')}:00${occShopFilter === 0 && rows.some((x) => x.shop_id !== ascending[0].shop_id) ? ` s${r.shop_id}` : ''}`);
  const occData = ascending.map((r) => r.avg_occupancy);
  const entriesData = ascending.map((r) => r.entries);
  hourlyChart.data.labels = labels;
  hourlyChart.data.datasets[0].data = entriesData;
  hourlyChart.data.datasets[1].data = occData;
  hourlyChart.update('none');
  occEls.hourlyEmpty.hidden = rows.length > 0;

  /* busiest occupancy hour vs highest traffic hour (kept separate) */
  const withAvg = rows.filter((r) => r.avg_occupancy !== null && r.avg_occupancy !== undefined);
  const busiest = withAvg.length
    ? withAvg.reduce((a, b) => (b.avg_occupancy > a.avg_occupancy ? b : a)) : null;
  const highest = rows.length
    ? rows.reduce((a, b) => ((b.entries || 0) > (a.entries || 0) ? b : a)) : null;
  const fmtHour = (r) => r ? `${String(new Date(r.hour_bucket * 1000).getHours()).padStart(2, '0')}:00 (${r.shop_id ? `Shop ${r.shop_id}` : 'all shops'})` : null;
  occEls.hourlySummary.innerHTML = kvRows([
    ['Busiest occupancy hour', busiest ? `${fmtHour(busiest)} — avg ${fmtVal(busiest.avg_occupancy, 2)} people` : 'UNAVAILABLE (insufficient hourly history)'],
    ['Highest traffic hour', highest && (highest.entries || 0) > 0 ? `${fmtHour(highest)} — ${highest.entries} entries` : 'UNAVAILABLE (no entry data)'],
  ]);
}

let peaksOffset = 0;
const PEAKS_PAGE = 10;
async function refreshPeaks(offset) {
  if (!occEls.peaksTable) return;
  peaksOffset = offset;
  const params = { limit: PEAKS_PAGE, offset };
  if (peakFilters.shopId) params.shopId = peakFilters.shopId;
  if (peakFilters.status !== 'all') params.status = peakFilters.status;
  if (peakFilters.date) {
    const [y, m, d] = peakFilters.date.split('-').map(Number);
    const startLocal = new Date(y, m - 1, d);
    params.since = Math.floor(startLocal.getTime() / 1000);
    params.until = params.since + 86400;
  }
  let body = null;
  try {
    body = await realApi.occupancyPeaks(params);
  } catch (err) {
    occEls.peaksTable.innerHTML = '';
    occEls.peaksTable.appendChild(emptyState('Could not load peak events', err.message, 'alert'));
    occEls.peaksPager.innerHTML = '';
    return;
  }
  const peaks = body.peaks || [];
  if (!peaks.length) {
    occEls.peaksTable.innerHTML = '';
    occEls.peaksTable.appendChild(emptyState('No peak events recorded',
      'Peaks appear when the 5-minute average sustains >= 6 people for 3 consecutive valid readings.', 'chart'));
    occEls.peaksPager.innerHTML = '';
    return;
  }
  const rowsHtml = peaks.map((pk) => `
    <tr data-testid="peak-row">
      <td class="num">Shop ${pk.shop_id}</td>
      <td class="num">${escapeHtml(fmtDateTime(pk.started_at))}</td>
      <td class="num">${pk.ended_at ? escapeHtml(fmtDateTime(pk.ended_at)) : '<span class="badge crit">ACTIVE</span>'}</td>
      <td class="num">${pk.duration_s === null ? '— (ongoing)' : fmtVal(pk.duration_s, 1)}</td>
      <td class="num">${pk.max_occupancy ?? '—'}</td>
      <td class="num">${pk.avg_occupancy === null ? '—' : fmtVal(pk.avg_occupancy, 2)}</td>
      <td class="num">${escapeHtml(pk.status)}${pk.status === 'ACTIVE' ? '' : ` · ${pk.samples ?? '—'} samples`}</td>
    </tr>`).join('');
  occEls.peaksTable.innerHTML = '';
  occEls.peaksTable.appendChild(dataTable(
    [{ label: 'Shop' }, { label: 'Start' }, { label: 'End' },
     { label: 'Duration (s)', num: true }, { label: 'Max occupancy', num: true },
     { label: 'Avg occupancy', num: true }, { label: 'Status' }],
    rowsHtml));
  occEls.peaksPager.innerHTML = '';
  occEls.peaksPager.appendChild(pager({
    offset, limit: PEAKS_PAGE, total: body.total ?? peaks.length,
    onPage: (next) => refreshPeaks(next),
  }));
}

async function refreshProfile() {
  if (!occEls.profileBody) return;
  let p = null;
  try {
    p = await realApi.occupancyProfile(occProfileShop);
  } catch (err) {
    occEls.profileBody.innerHTML = kvRows([['Profile', `unavailable — ${err.message}`]]);
    return;
  }
  if (!p || !p.available) {
    occEls.profileBody.innerHTML = kvRows([
      ['Profile', 'UNAVAILABLE — no validated occupancy processed yet'],
    ]);
    return;
  }
  const hp = (p.hourly_occupancy_profile || [])
    .map((h) => `${String(h.hour).padStart(2, '0')}:00 → ${h.avg_occupancy === null ? '—' : fmtVal(h.avg_occupancy, 2)}`)
    .join(' · ');
  occEls.profileBody.innerHTML = kvRows([
    ['Average occupancy', p.average_occupancy === null ? '—' : fmtVal(p.average_occupancy, 2)],
    ['Min / Max occupancy', `${p.min_occupancy ?? '—'} / ${p.max_occupancy ?? '—'}`],
    ['Total entries / exits', p.total_entries === null ? 'UNAVAILABLE (counters never seen)' : `${p.total_entries} / ${p.total_exits}`],
    ['Detected peaks', String(p.peak_count)],
    ['Total busy duration', fmtVal(p.busy_seconds, 1)],
    ['Average peak duration', p.average_peak_duration_s === null ? '—' : `${fmtVal(p.average_peak_duration_s, 1)} s`],
    ['Busiest occupancy hour', p.busiest_occupancy_hour ? `${String(p.busiest_occupancy_hour.hour).padStart(2, '0')}:00 — avg ${fmtVal(p.busiest_occupancy_hour.avg_occupancy, 2)}` : '—'],
    ['Highest traffic hour', p.highest_traffic_hour ? `${String(p.highest_traffic_hour.hour).padStart(2, '0')}:00 — ${p.highest_traffic_hour.total_entries} entries` : '—'],
    ['Observed days', `${p.observed_days} (${p.complete_observed_days} complete)`],
    ['Profile label', p.profile_label],
    ['Hourly occupancy profile', hp || 'no hourly data yet'],
  ]);
}

/* ------------------------------ DEMO renderers ---------------------------- */
function renderOccupancySectionDemo() {
  if (!occEls.occTag) return;
  occEls.occTag.className = 'chart-tag';
  occEls.occTag.textContent = 'SIMULATED DATA';
  occEls.hourlyTag.className = 'chart-tag';
  occEls.hourlyTag.textContent = 'SIMULATED DATA';

  for (const sid of [1, 2, 3]) {
    const cardEl = occEls.shopCards[sid];
    if (!cardEl) continue;
    const vm = occVMFor(sid);
    const currentEl = cardEl.querySelector('[data-role="current"]');
    const badges = cardEl.querySelector('[data-role="badges"]');
    const rows = cardEl.querySelector('[data-role="rows"]');
    if (!vm || !vm.available) {
      currentEl.textContent = '—';
      badges.innerHTML = '<span class="badge dim">NO DATA</span><span class="badge sim">SIMULATED</span>';
      rows.innerHTML = kvRows([['Occupancy', 'start the simulation to generate occupancy']]);
      continue;
    }
    currentEl.textContent = vm.current === null ? '—' : String(vm.current);
    badges.innerHTML = '';
    badges.appendChild(badge(vm.trafficStatus,
      vm.trafficStatus === 'BUSY' ? 'crit' : vm.trafficStatus === 'MODERATE' ? 'warn'
        : vm.trafficStatus === 'QUIET' ? 'ok' : 'dim'));
    badges.appendChild(simBadge('SIMULATED'));
    if (vm.peak && vm.peak.active) badges.appendChild(badge('PEAK ACTIVE', 'crit'));
    rows.innerHTML = kvRows([
      ['5-min average', vm.avg5m === null ? '— (insufficient window)' : fmtVal(vm.avg5m, 2)],
      ['Net visitors (15m)', vm.net15m === null ? 'UNAVAILABLE' : signed(vm.net15m)],
      ['Traffic trend', vm.trend && vm.trend.reliable ? `${vm.trend.direction} (${fmtVal(vm.trend.slopePerMinute, 2)}/min)` : 'UNAVAILABLE'],
      ['Forecast (5m)', vm.forecast && vm.forecast.method !== 'UNAVAILABLE' ? `${vm.forecast.value} · ${vm.forecast.method}` : 'UNAVAILABLE'],
      ['Note', 'simulated analytics — computed in the browser'],
    ]);
  }

  /* occupancy chart from the simulated history */
  const sids = occShopFilter === 0 ? [1, 2, 3] : [occShopFilter];
  const perShop = sids.map((sid) => {
    const sh = latestSnap && latestSnap.shops[sid];
    const hist = (sh && sh.history) || [];
    return { sid, rows: hist.slice(-180) };
  });
  const labels = [];
  const seen = new Set();
  for (const r of perShop) {
    for (const row of r.rows) {
      const t = row.receivedAt || row.ts;
      if (!seen.has(t)) { seen.add(t); labels.push(t); }
    }
  }
  labels.sort((a, b) => a - b);
  const series = perShop.map(({ sid, rows }) => {
    const byTs = new Map(rows.map((r) => [r.receivedAt || r.ts, r.customers]));
    return { label: `Shop ${sid} (sim)`, data: labels.map((t) => (byTs.has(t) ? byTs.get(t) : null)),
             color: SHOP_COLORS[sid], unit: 'people', stepped: true };
  });
  updateLineChart(occChart, labels.map((t) => fmtClock(t)), series);
  occEls.occEmpty.hidden = labels.length >= 2;

  /* traffic intelligence card (selected shop 1) */
  const vm1 = occVMFor(1);
  occEls.trafficCard.innerHTML = vm1 && vm1.available ? kvRows([
    ['Traffic status', `${vm1.trafficStatus} (5-min average ${vm1.avg5m === null ? '—' : fmtVal(vm1.avg5m, 2)})`],
    ['Raw current occupancy', `${vm1.current === null ? '—' : vm1.current} people (reported separately)`],
    ['Trend', vm1.trend && vm1.trend.reliable ? `${vm1.trend.direction} · ${fmtVal(vm1.trend.slopePerMinute, 2)} persons/min` : 'UNAVAILABLE (insufficient window)'],
    ['Forecast (5m)', vm1.forecast && vm1.forecast.method !== 'UNAVAILABLE' ? `${vm1.forecast.value} people · ${vm1.forecast.method}` : 'UNAVAILABLE'],
    ['Active peak', vm1.peak && vm1.peak.active ? `ACTIVE since ${fmtClock(vm1.peak.startedAt)} · max ${vm1.peak.maxOccupancy}` : 'none'],
    ['Source', 'SIMULATED — browser-local computation'],
  ]) : kvRows([['Traffic status', 'UNAVAILABLE — start the simulation']]);

  /* hourly + peaks + profile honest demo notes */
  occEls.hourlyEmpty.hidden = false;
  occEls.hourlyEmpty.innerHTML = '<b>Hourly aggregates are a REAL-mode view</b><span>DEMO MODE never fabricates stored aggregates; inspect them with live data.</span>';
  if (hourlyChart) { hourlyChart.data.labels = []; hourlyChart.data.datasets[0].data = []; hourlyChart.data.datasets[1].data = []; hourlyChart.update('none'); }
  occEls.hourlySummary.innerHTML = kvRows([['Note', 'DEMO MODE: no hourly aggregates are stored or simulated']]);
  occEls.peaksTable.innerHTML = '';
  occEls.peaksTable.appendChild(emptyState('Peak history is a REAL-mode view',
    'DEMO MODE computes active-peak status locally (see shop cards) but never fabricates stored event history.', 'layers'));
  occEls.peaksPager.innerHTML = '';
  renderProfileDemo();
}

function renderProfileDemo() {
  if (!occEls.profileBody) return;
  const vm = occVMFor(occProfileShop);
  occEls.profileBody.innerHTML = kvRows([
    ['Profile', 'DEMO MODE — no stored profile'],
    ['Live occupancy', vm && vm.available ? `${vm.current === null ? '—' : vm.current} people · ${vm.trafficStatus}` : '—'],
    ['Active peak', vm && vm.peak && vm.peak.active ? 'ACTIVE (simulated)' : 'none'],
    ['Note', 'Persistent behaviour profiles require REAL telemetry — nothing is fabricated in DEMO MODE'],
  ]);
}

/* -------------------------------- helpers --------------------------------- */
function kvRows(pairs) {
  return pairs.map(([k, v]) =>
    `<div class="kv-row"><span class="k">${escapeHtml(String(k))}</span><span class="v ${typeof v === 'number' ? '' : 'plain'}">${typeof v === 'number' ? escapeHtml(String(v)) : v}</span></div>`).join('');
}
function signed(n) { return n > 0 ? `+${n}` : String(n); }

/* =========================================================================
   HARDWARE-AWARE POWER & ENERGY INTELLIGENCE (Module 3, no AI) — additive
   2026-12-04. Three provenance-labelled shop cards + a daily energy table.
   Everything shown comes from /api/power-intelligence/* (measured current,
   calibrated expectations, rating bounds); nothing is invented client-side.
   ========================================================================= */
function buildPowerSection() {
  const wrap = el('<div class="section" data-testid="power-intelligence"></div>');

  /* A. three-shop hardware cards */
  const grid = el('<div class="grid grid-3 section" style="margin-bottom:16px"></div>');
  powerEls.shopCards = {};
  for (const sid of [1, 2, 3]) {
    const c = card({
      eyebrow: `SHOP ${sid} — HARDWARE`, title: 'Electrical profile', testid: `power-card-${sid}`,
      body: `<div class="kv-list" data-role="hw"></div>
             <div class="kv-list" style="margin-top:10px" data-role="rows"></div>`,
      foot: 'Ratings are approximate hardware limits (never measured operating currents). Calibration uses Median/MAD statistics only — no AI, no PWM-derived currents.',
    });
    powerEls.shopCards[sid] = c;
    grid.appendChild(c);
  }
  wrap.appendChild(grid);

  /* B. daily measured energy (all shops) */
  const daily = card({
    eyebrow: 'MEASURED ENERGY', title: 'Daily consumption per shop',
    testid: 'power-daily-card',
    sub: 'MEASURED current integrated over ACTUAL timestamps (P = V_BUS × I with the documented 5 V node-bus assumption). Telemetry gaps are excluded, never extrapolated; duplicate timestamps are never double counted. Day boundaries are UTC.',
    body: `<div data-role="daily"></div>`,
    foot: 'Gateway consumption stays a state-model estimate in the existing Smart Logic budget — shown separately there, never merged with these measured values.',
  });
  powerEls.daily = daily.querySelector('[data-role="daily"]');
  wrap.appendChild(daily);
  return wrap;
}

const HW_VERDICT_LABELS = {
  OK: 'OK', HIGH_CURRENT_ANOMALY: 'HIGH CURRENT ANOMALY',
  LOW_CURRENT_ANOMALY: 'LOW CURRENT ANOMALY',
  UNEXPECTED_CURRENT_WHILE_OFF: 'UNEXPECTED CURRENT (fan OFF)',
  POSSIBLE_FAN_EXECUTION_MISMATCH: 'POSSIBLE FAN EXECUTION MISMATCH',
  INSUFFICIENT_CALIBRATION: 'INSUFFICIENT CALIBRATION',
  INVALID_CURRENT_READING: 'INVALID CURRENT READING',
  NO_DATA: 'NO DATA', STALE_ELECTRICAL_VIEW: 'STALE VIEW',
};

function renderPowerShopCard(sid, body) {
  const c = powerEls.shopCards && powerEls.shopCards[sid];
  if (!c) return;
  const hwEl = c.querySelector('[data-role="hw"]');
  const rowsEl = c.querySelector('[data-role="rows"]');
  if (!body) {
    hwEl.innerHTML = `<div class="kv-row"><span class="k">Status</span><span class="v">unavailable</span></div>`;
    rowsEl.innerHTML = '';
    return;
  }
  const hw = body.hardware || {};
  const scope = body.measurement_scope || {};
  hwEl.innerHTML = `
    <div class="kv-row"><span class="k">Fan</span><span class="v">${escapeHtml(String(hw.fan_label || hw.fan_type || '—'))}</span></div>
    <div class="kv-row"><span class="k">Rating max current</span><span class="v">${hw.i_max_a ?? '—'} A <span class="badge dim">SPEC BOUND</span></span></div>
    <div class="kv-row"><span class="k">MQ-135 installed</span><span class="v">${hw.mq135 ? 'yes (extra baseline load)' : 'no'}</span></div>
    <div class="kv-row"><span class="k">ACS712 scope</span><span class="v">${escapeHtml(String(scope.value || '—'))} <span class="badge dim">${escapeHtml(String(scope.provenance || ''))}</span></span></div>`;

  const calib = (body.calibration || []);
  const calRows = calib.map((row) => {
    const word = { 0: 'OFF', 1: 'MEDIUM', 2: 'HIGH' }[row.level] ?? row.level;
    return `<div class="kv-row"><span class="k">Level ${word}</span><span class="v">${row.status === 'CALIBRATED'
      ? `${fmtVal(row.median_a, 3)} A · MAD ${fmtVal(row.mad_a, 3)} · n=${row.n}`
      : `NOT CALIBRATED (n=${row.n})`}</span></div>`;
  }).join('');
  const latest = body.latest_measurement;
  const today = body.energy_today || {};
  const events = (body.electrical_events || []).filter((e) => e.status === 'ACTIVE');
  rowsEl.innerHTML = `
    ${calRows || '<div class="kv-row"><span class="k">Calibration</span><span class="v">no samples yet</span></div>'}
    <div class="kv-row"><span class="k">Latest measured power</span><span class="v">${latest && latest.power_w !== null && latest.power_w !== undefined ? `${fmtVal(latest.power_w, 3)} W <span class="badge dim">CALCULATED (V×I)</span>` : '—'}</span></div>
    <div class="kv-row"><span class="k">Energy today (UTC)</span><span class="v">${typeof today.wh_total === 'number' ? `${fmtVal(today.wh_total, 4)} Wh · ${fmtVal(today.wh_total / 1000.0, 6)} kWh` : 'no integrated samples yet'}</span></div>
    <div class="kv-row"><span class="k">Active electrical anomaly</span><span class="v">${events.length
      ? events.map((e) => `<span class="badge warn">${escapeHtml(String(HW_VERDICT_LABELS[e.kind] || e.kind))}</span>`).join(' ')
      : '<span class="badge dim">none</span>'}</span></div>`;
}

async function refreshPowerSection() {
  if (!powerEls.shopCards) return;
  for (const sid of [1, 2, 3]) {
    try {
      const body = await realApi.powerShop(sid);
      renderPowerShopCard(sid, body);
    } catch (err) {
      renderPowerShopCard(sid, null);
    }
  }
  try {
    const body = await realApi.powerDaily({ limit: 14 });
    const rows = (body.daily || []);
    if (!rows.length) {
      powerEls.daily.innerHTML = '';
      powerEls.daily.appendChild(emptyState('No measured energy rows yet',
        'Energy accumulates from validated current readings with actual timestamps.', 'energy'));
      return;
    }
    const trs = rows.map((r) => `
      <tr data-testid="power-daily-row">
        <td class="num">Shop ${r.shop_id}</td>
        <td class="num">${escapeHtml(fmtDateTime(r.day_bucket))}</td>
        <td class="num">${fmtVal(r.wh_total, 4)}</td>
        <td class="num">${fmtVal(r.wh_total / 1000.0, 6)}</td>
        <td class="num">${r.engine_state_reset ? '<span class="badge warn">RESET FLAGGED</span>' : '<span class="badge dim">ok</span>'}</td>
      </tr>`).join('');
    powerEls.daily.innerHTML = `
      <div class="table-wrap"><table class="data"><thead><tr>
        <th>Shop</th><th>Day (UTC)</th><th>Wh</th><th>kWh</th><th>Engine state</th>
      </tr></thead><tbody>${trs}</tbody></table></div>`;
  } catch (err) {
    powerEls.daily.innerHTML = '';
    powerEls.daily.appendChild(emptyState('Could not load daily energy', err.message, 'alert'));
  }
}
