/* pages/alerts.js — Page 4: Alerts Center (Industrial Graphite redesign).
   REAL mode queries the backend directly (/api/alerts with server-side
   shop/severity/status/time filters + limit/offset pagination + total count)
   and acknowledges/resolves through the real endpoints. DEMO mode renders
   simulated records (rule ids prefixed "SIM-") browser-locally.

   Redesign additions:
   - severity roll-up strip (counts by severity and lifecycle status of the
     current result set — computed, never invented);
   - display ordering Critical → Warn → Data quality → Info, newest first
     within a severity (pure display order; the server result is untouched);
   - expandable detail with an alert LIFECYCLE TIMELINE (first seen →
     acknowledged → resolved) and a direct link to the affected shop. */

import {
  escapeHtml, fmtDateTime, fmtInt, state, toast, SEVERITIES, ALERT_STATUSES,
} from '../core.js';
import {
  el, pageHead, sectionTitle, card, badge, sevBadge, statusBadge, shopChip,
  simBadge, sevIcon, emptyState, dataTable, pager, timeline,
} from '../components.js';
import { realApi } from '../api.js';

let rootEl = null;
let ctxRef = null;
let filters = { shop: 0, severity: 'all', status: 'all', window: 'all' };
let offset = 0;
const LIMIT = 25;
let rowsCache = [];
let totalCache = 0;
let loading = false;

/* Time-window presets (filter on last_seen_ts, matching the API semantics). */
const WINDOWS = [
  { id: 'all', label: 'All time', s: null },
  { id: '24h', label: 'Last 24 h', s: 86400 },
  { id: '7d', label: 'Last 7 days', s: 7 * 86400 },
  { id: '30d', label: 'Last 30 days', s: 30 * 86400 },
];

const SEV_ORDER = { CRITICAL: 0, WARN: 1, DATA_QUALITY: 2, INFO: 3 };

export function createAlertsPage() {
  filters = { shop: 0, severity: 'all', status: 'all', window: 'all' };
  offset = 0;
  return {
    render(root, snap, ctx) {
      rootEl = root; ctxRef = ctx;
      root.innerHTML = '';

      root.appendChild(pageHead(
        'Alerts Center',
        'Smart Logic alert lifecycle (active → acknowledged → resolved) with dedup by shop and condition. In REAL mode this page queries the persistent backend alert store.',
      ));

      /* severity roll-up (rendered from the live result set on every update) */
      const rollup = el(`
        <div class="kpi-grid section" data-testid="alert-rollup" style="margin-bottom:16px">
          <div class="kpi-card tone-crit"><div class="kpi-label">Critical · active</div><div class="kpi-value" data-role="critCount">—</div><div class="kpi-foot">highest priority</div></div>
          <div class="kpi-card tone-warn"><div class="kpi-label">Warning / info · active</div><div class="kpi-value" data-role="warnCount">—</div><div class="kpi-foot">needs review</div></div>
          <div class="kpi-card"><div class="kpi-label">Acknowledged</div><div class="kpi-value" data-role="ackCount">—</div><div class="kpi-foot">seen · not yet resolved</div></div>
          <div class="kpi-card tone-ok"><div class="kpi-label">Resolved</div><div class="kpi-value" data-role="resCount">—</div><div class="kpi-foot">closed in this result set</div></div>
        </div>`);
      root.appendChild(rollup);

      /* filters */
      const filterCard = card({
        eyebrow: 'FILTERS', title: 'Filter alert list (server-side in REAL mode)', testid: 'alert-filters',
        body: `
          <div class="row">
            <div style="min-width:150px">
              <label class="field-label" for="alertShopFilter">Shop</label>
              <select id="alertShopFilter">
                <option value="0">All shops</option>
                <option value="1">Shop 1</option>
                <option value="2">Shop 2</option>
                <option value="3">Shop 3</option>
              </select>
            </div>
            <div style="min-width:170px">
              <label class="field-label" for="alertSevFilter">Severity</label>
              <select id="alertSevFilter">
                <option value="all">All severities</option>
                ${SEVERITIES.map((s) => `<option value="${s}">${s === 'DATA_QUALITY' ? 'DATA_QUALITY' : s}</option>`).join('')}
              </select>
            </div>
            <div style="min-width:170px">
              <label class="field-label" for="alertStatusFilter">Lifecycle status</label>
              <select id="alertStatusFilter">
                <option value="all">All statuses</option>
                ${ALERT_STATUSES.map((s) => `<option value="${s}">${s}</option>`).join('')}
              </select>
            </div>
            <div style="min-width:160px">
              <label class="field-label" for="alertWindowFilter">Time window</label>
              <select id="alertWindowFilter">
                ${WINDOWS.map((w) => `<option value="${w.id}">${w.label}</option>`).join('')}
              </select>
            </div>
            <span class="spacer"></span>
            <span class="badge neutral" data-role="count" data-testid="alert-count">0 alerts</span>
          </div>`,
        foot: 'Filters and pagination run in the backend in REAL mode — large alert histories never load entirely into the browser.',
      });
      root.appendChild(filterCard);

      filterCard.querySelector('#alertShopFilter').addEventListener('change', (e) => {
        filters.shop = Number(e.target.value); offset = 0; fetchAndRender();
      });
      filterCard.querySelector('#alertSevFilter').addEventListener('change', (e) => {
        filters.severity = e.target.value; offset = 0; fetchAndRender();
      });
      filterCard.querySelector('#alertStatusFilter').addEventListener('change', (e) => {
        filters.status = e.target.value; offset = 0; fetchAndRender();
      });
      filterCard.querySelector('#alertWindowFilter').addEventListener('change', (e) => {
        filters.window = e.target.value; offset = 0; fetchAndRender();
      });

      /* list */
      const listCard = card({
        eyebrow: 'ALERT LIST', title: 'Alerts', testid: 'alert-list',
        sub: 'Ordered critical → warning → data quality → info, newest first within each severity.',
        body: `<div data-role="alertlist"></div><div data-role="alertpager"></div>`,
      });
      root.appendChild(listCard);

      root.appendChild(el(`
        <p class="page-footnote">
          Data-quality observations (stale readings, sensor warm-up) are surfaced on
          <a href="#/health">System &amp; Network Health</a>, not silently converted into alerts here.
        </p>`));

      this.update(snap);
    },

    update(snap) {
      if (!rootEl || !snap) return;
      if (state.mode === 'REAL') {
        fetchAndRender();          // server is the source of truth
      } else {
        rowsCache = snap.alerts || [];
        totalCache = rowsCache.length;
        renderList();
      }
    },

    destroy() { rootEl = null; ctxRef = null; rowsCache = []; totalCache = 0; },
  };
}

function windowSince() {
  const w = WINDOWS.find((x) => x.id === filters.window);
  if (!w || w.s === null) return null;
  return Math.floor(Date.now() / 1000) - w.s;
}

async function fetchAndRender() {
  if (!rootEl || state.mode !== 'REAL') return;
  const listEl = rootEl.querySelector('[data-role="alertlist"]');
  if (loading) return;
  loading = true;
  if (listEl) listEl.innerHTML = `<div class="pending-box">Loading alerts from the backend…</div>`;
  try {
    const res = await realApi.listAlerts({
      shopId: filters.shop, severity: filters.severity, status: filters.status,
      since: windowSince(), limit: LIMIT, offset,
    });
    rowsCache = res.alerts;
    totalCache = res.total;
    renderList();
  } catch (err) {
    rowsCache = []; totalCache = 0;
    if (listEl) {
      listEl.innerHTML = '';
      listEl.appendChild(emptyState('Could not load alerts',
        `The backend returned an error: ${escapeHtml(err.message)}. Values are NOT replaced with simulated data.`, 'alert'));
    }
  } finally {
    loading = false;
  }
}

function renderRollup(shown) {
  const crit = shown.filter((a) => a.status === 'active' && a.severity === 'CRITICAL').length;
  const warn = shown.filter((a) => a.status === 'active' && ['WARN', 'INFO', 'DATA_QUALITY'].includes(a.severity)).length;
  const ack = shown.filter((a) => a.status === 'acknowledged').length;
  const res = shown.filter((a) => a.status === 'resolved').length;
  const set = (role, v) => {
    const n = rootEl.querySelector(`[data-role="${role}"]`);
    if (n) n.textContent = String(v);
  };
  set('critCount', crit); set('warnCount', warn); set('ackCount', ack); set('resCount', res);
}

function renderList() {
  if (!rootEl) return;
  const listEl = rootEl.querySelector('[data-role="alertlist"]');
  const countEl = rootEl.querySelector('[data-role="count"]');
  const pagerEl = rootEl.querySelector('[data-role="alertpager"]');
  if (!listEl) return;

  const shown = state.mode === 'REAL'
    ? rowsCache
    : rowsCache.filter((a) =>
      (filters.shop === 0 || a.shopId === filters.shop)
      && (filters.severity === 'all' || a.severity === filters.severity)
      && (filters.status === 'all' || a.status === filters.status));

  renderRollup(shown);
  countEl.textContent = `${state.mode === 'REAL' ? totalCache : shown.length} alert${(state.mode === 'REAL' ? totalCache : shown.length) === 1 ? '' : 's'}`;

  listEl.innerHTML = '';
  if (state.mode === 'DEMO' && shown.length === 0) {
    listEl.appendChild(emptyState('No simulated alerts match the filters',
      'Try the "Simulated alert records" scenario in the simulation controls.', 'bell'));
    return;
  }
  if (shown.length === 0) {
    listEl.appendChild(emptyState('No alerts recorded for this filter',
      'The Smart Logic engine has not produced matching alerts, or no telemetry has been processed yet.', 'check'));
    return;
  }

  /* display ordering only — the underlying server result is never mutated */
  const ordered = [...shown].sort((a, b) => {
    const s = (SEV_ORDER[a.severity] ?? 9) - (SEV_ORDER[b.severity] ?? 9);
    if (s !== 0) return s;
    return (b.lastSeenTs || 0) - (a.lastSeenTs || 0);
  });

  for (const a of ordered) {
    listEl.appendChild(alertRow(a));
  }

  if (state.mode === 'REAL' && pagerEl) {
    pagerEl.innerHTML = '';
    pagerEl.appendChild(pager({
      offset, limit: LIMIT, total: totalCache,
      onPage: (next) => { offset = next; fetchAndRender(); },
    }));
  } else if (pagerEl) {
    pagerEl.innerHTML = '';
  }
}

function alertRow(a) {
  const row = el(`
    <div class="alert-row sev-${escapeHtml(a.severity)}" data-testid="alert-row" data-alert-id="${a.id}">
      <div class="alert-main">
        <div class="alert-title">
          <span data-slot="sevicon"></span>
          <span data-slot="sev"></span>
          <span class="mono" style="font-size:11.5px;color:var(--text-mid)">${escapeHtml(a.ruleId)}</span>
          <span data-slot="status"></span>
          <span data-slot="shop"></span>
          <span data-slot="sim"></span>
        </div>
        <p class="alert-msg">${escapeHtml(a.message)}</p>
        <div class="alert-meta">
          <span>first seen ${escapeHtml(fmtDateTime(a.firstSeenTs))}</span>
          <span>last seen ${escapeHtml(fmtDateTime(a.lastSeenTs))}</span>
          <span>occurrences ${escapeHtml(fmtInt(a.occurrences))}</span>
          ${a.acknowledgedAt ? `<span>ack ${escapeHtml(fmtDateTime(a.acknowledgedAt))}${a.acknowledgedBy ? ` by ${escapeHtml(a.acknowledgedBy)}` : ''}</span>` : ''}
          ${a.resolvedAt ? `<span>resolved ${escapeHtml(fmtDateTime(a.resolvedAt))}${a.resolvedBy ? ` by ${escapeHtml(a.resolvedBy)}` : ''}</span>` : ''}
        </div>
        <div class="alert-actions-slot" data-role="detailSlot"></div>
      </div>
      <div class="alert-actions">
        <a class="secondary-button" style="display:inline-flex;align-items:center" href="#/shop/${a.shopId}">Shop ${a.shopId} →</a>
      </div>
    </div>`);
  row.querySelector('[data-slot="sevicon"]').replaceWith(sevIcon(a.severity));
  row.querySelector('[data-slot="sev"]').replaceWith(sevBadge(a.severity));
  row.querySelector('[data-slot="status"]').replaceWith(statusBadge(a.status));
  row.querySelector('[data-slot="shop"]').replaceWith(shopChip(a.shopId));
  if (a.simulated) row.querySelector('[data-slot="sim"]').replaceWith(simBadge('Simulated alert — not from the real engine'));
  else row.querySelector('[data-slot="sim"]').remove();

  /* action buttons live in the actions column */
  const actions = row.querySelector('.alert-actions');
  if (a.status === 'active') {
    const ackBtn = el('<button class="secondary-button" type="button">Acknowledge</button>');
    ackBtn.addEventListener('click', () => doAcknowledge(a));
    actions.appendChild(ackBtn);
    const resBtn = el('<button class="secondary-button" type="button">Resolve</button>');
    resBtn.addEventListener('click', () => doResolve(a));
    actions.appendChild(resBtn);
  } else if (a.status === 'acknowledged') {
    const resBtn = el('<button class="secondary-button" type="button">Resolve</button>');
    resBtn.addEventListener('click', () => doResolve(a));
    actions.appendChild(resBtn);
  } else {
    actions.appendChild(badge('resolved', 'ok'));
  }

  /* detail toggle: evidence + lifecycle + related decision */
  const detailSlot = row.querySelector('[data-role="detailSlot"]');
  const toggle = el('<button class="detail-toggle" type="button">Show details ▾</button>');
  let open = false;
  toggle.addEventListener('click', () => {
    open = !open;
    toggle.textContent = open ? 'Hide details ▴' : 'Show details ▾';
    renderDetail(detailSlot, a, open);
  });
  detailSlot.appendChild(toggle);
  return row;
}

function renderDetail(slot, a, open) {
  slot.querySelectorAll('.evidence-panel').forEach((n) => n.remove());
  if (!open) return;
  const evEntries = Object.entries(a.evidence || {});
  const lifecycle = [
    { label: 'Active — first occurrence', timeUnix: a.firstSeenTs, state: 'done', detail: `dedup key ${a.conditionKey || '—'}` },
    a.acknowledgedAt
      ? { label: `Acknowledged${a.acknowledgedBy ? ` by ${a.acknowledgedBy}` : ''}`, timeUnix: a.acknowledgedAt, state: 'done', detail: null }
      : { label: 'Acknowledgement pending', timeUnix: null, state: a.status === 'active' ? 'current' : '', detail: null },
    a.resolvedAt
      ? { label: `Resolved${a.resolvedBy ? ` by ${a.resolvedBy}` : ''}${a.resolvedReason ? ` — ${a.resolvedReason}` : ''}`, timeUnix: a.resolvedAt, state: 'done', detail: null }
      : { label: 'Resolution pending', timeUnix: null, state: a.status === 'acknowledged' ? 'current' : '', detail: null },
  ];
  const html = `
    <div class="evidence-panel" data-testid="alert-evidence">
      <div class="kv-row"><span class="k">Condition key (dedup identity)</span><span class="v mono">${escapeHtml(a.conditionKey || '—')}</span></div>
      <div class="kv-row"><span class="k">Max severity (high-water mark)</span><span class="v">${escapeHtml(a.maxSeverity || a.severity)}</span></div>
      <div class="kv-row"><span class="k">Related decision</span><span class="v">${a.decisionId ? `decision #${escapeHtml(String(a.decisionId))} (see Branch Details → decision history)` : 'none recorded'}</span></div>
      <div class="kv-row" style="align-items:flex-start"><span class="k">Lifecycle</span><span class="v" data-role="lifecycle" style="font-family:inherit"></span></div>
      ${evEntries.length ? `
        <div class="kv-row"><span class="k">Evidence</span><span class="v"></span></div>
        <pre class="evidence-json">${escapeHtml(JSON.stringify(a.evidence, null, 2))}</pre>` : ''}
      ${a.simulated ? '<div class="kv-row"><span class="k">Origin</span><span class="v plain">SIMULATED — browser-local demo record, never persisted</span></div>' : ''}
    </div>`;
  const panel = el(html);
  const lcSlot = panel.querySelector('[data-role="lifecycle"]');
  if (lcSlot) {
    lcSlot.style.display = 'block';
    lcSlot.style.width = '100%';
    lcSlot.appendChild(timeline(lifecycle));
  }
  slot.appendChild(panel);
}

async function doAcknowledge(a) {
  try {
    if (state.mode === 'DEMO') {
      // simulated acknowledgement — updates local record only
      const { simulation } = await import('../simulation.js');
      simulation.acknowledgeAlert(a.id);
      toast(`Simulated alert ${a.ruleId} acknowledged (browser-local only)`, 'warn');
    } else {
      await realApi.acknowledgeAlert(a.id, a.shopId);
      toast(`Alert ${a.ruleId} acknowledged in the backend`, 'ok');
      await fetchAndRender();
      if (ctxRef) ctxRef.refresh();
      return;
    }
    renderList();
  } catch (err) {
    toast(`Acknowledge failed: ${err.message}`, 'err');
  }
}

async function doResolve(a) {
  try {
    if (state.mode === 'DEMO') {
      const { simulation } = await import('../simulation.js');
      simulation.resolveAlert(a.id);
      toast(`Simulated alert ${a.ruleId} resolved (browser-local only)`, 'warn');
    } else {
      await realApi.resolveAlert(a.id, a.shopId, 'resolved from dashboard (Phase 2)');
      toast(`Alert ${a.ruleId} resolved in the backend`, 'ok');
      await fetchAndRender();
      if (ctxRef) ctxRef.refresh();
      return;
    }
    renderList();
  } catch (err) {
    toast(`Resolve failed: ${err.message}`, 'err');
  }
}
