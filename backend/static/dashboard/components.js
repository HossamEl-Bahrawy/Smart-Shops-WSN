/* components.js — reusable UI builders shared by all six pages.
   Every component consumes the view-model contract from core.js, so REAL
   and DEMO data render identically. Status is never color-only: badges and
   dots always carry text. Part of the Phase 1 dashboard upgrade; extended
   for the Industrial Graphite redesign (KPI cards, status tiles, attention
   list, activity feed, timelines, provenance badges, level selector). */

import {
  escapeHtml, fmtVal, fmtInt, fmtAge, fmtClock, fmtDateTime,
  FAN_WORDS, SEV_BADGE, STATUS_BADGE, SHOP_NAMES,
} from './core.js';

export function el(html) {
  const t = document.createElement('template');
  t.innerHTML = html.trim();
  return t.content.firstElementChild;
}

/* ------------------------------ inline icons ------------------------------
   Single stroke style, 24×24 grid, currentColor — one coherent icon voice
   for empty states, severity markers and activity rows. */
const ICONS = {
  chart: '<path d="M4 20V6M4 20h16M8 15l3.5-5 3 3L19 7"/>',
  alert: '<path d="M12 4 2.5 20h19L12 4Z"/><path d="M12 10v4.5M12 17.4v.2"/>',
  bell: '<path d="M12 4a5 5 0 0 1 5 5c0 3.6.9 5.2 1.8 6.3.4.5 0 1.2-.6 1.2H5.8c-.6 0-1-.7-.6-1.2C6.1 14.2 7 12.6 7 9a5 5 0 0 1 5-5Z"/><path d="M10 19.5a2 2 0 0 0 4 0"/>',
  fan: '<circle cx="12" cy="12" r="2.2"/><path d="M12 9.8c0-3 .6-5.3 2.6-5.3 1.5 0 2.2 1.4 1.4 2.7-.6 1-2.2 1.6-4 2.6Zm0 4.4c0 3-.6 5.3-2.6 5.3-1.5 0-2.2-1.4-1.4-2.7.6-1 2.2-1.6 4-2.6Zm2.2-2.2c3 0 5.3.6 5.3 2.6 0 1.5-1.4 2.2-2.7 1.4-1-.6-1.6-2.2-2.6-4Zm-4.4 0c-3 0-5.3-.6-5.3-2.6 0-1.5 1.4-2.2 2.7-1.4 1 .6 1.6 2.2 2.6 4Z"/>',
  node: '<rect x="5" y="5" width="14" height="14" rx="2.5"/><path d="M9 2.8v2.2M15 2.8v2.2M9 19v2.2M15 19v2.2M2.8 9H5M2.8 15H5M19 9h2.2M19 15h2.2"/><circle cx="12" cy="12" r="2"/>',
  radio: '<circle cx="12" cy="12" r="1.8"/><path d="M8 8a5.5 5.5 0 0 0 0 8M16 8a5.5 5.5 0 0 1 0 8M5.4 5.4a9.2 9.2 0 0 0 0 13.2M18.6 5.4a9.2 9.2 0 0 1 0 13.2"/>',
  check: '<path d="M5 12.5 10 17.5 19 7"/>',
  clock: '<circle cx="12" cy="12" r="8"/><path d="M12 8v4.2l3 2"/>',
  pause: '<circle cx="12" cy="12" r="8.5"/><path d="M10 9v6M14 9v6"/>',
  off: '<circle cx="12" cy="12" r="8.5"/><path d="M6.5 6.5l11 11"/>',
  dot: '<circle cx="12" cy="12" r="4" fill="currentColor" stroke="none"/>',
  wrench: '<path d="M14.5 6.5a4 4 0 0 0-5.6 4.9L4 16.3V20h3.7l4.9-4.9a4 4 0 0 0 4.9-5.6L14.7 12l-2.7-2.7 2.5-2.8Z"/>',
  layers: '<path d="M12 3 3 8l9 5 9-5-9-5Z"/><path d="m3 13 9 5 9-5"/>',
  eye: '<path d="M2.5 12S6 5.5 12 5.5 21.5 12 21.5 12 18 18.5 12 18.5 2.5 12 2.5 12Z"/><circle cx="12" cy="12" r="2.6"/>',
};
function iconSvg(name, cls = '') {
  return `<span class="${cls}" aria-hidden="true"><svg viewBox="0 0 24 24">${ICONS[name] || ICONS.dot}</svg></span>`;
}
export { iconSvg };

/* ------------------------------- badges ---------------------------------- */
export function badge(text, kind = 'neutral', extraClass = '') {
  return el(`<span class="badge ${kind} ${extraClass}">${escapeHtml(text)}</span>`);
}
export function sevBadge(severity) {
  return badge(severity === 'DATA_QUALITY' ? 'DATA QUALITY' : severity, SEV_BADGE[severity] || 'neutral');
}
export function statusBadge(status) {
  const kind = STATUS_BADGE[status] || 'neutral';
  return badge(String(status).replace('_', ' '), kind);
}
export function simBadge(title = 'SIMULATED') {
  return el(`<span class="badge sim" title="${escapeHtml(title)}">${escapeHtml(title)}</span>`);
}
export function shopChip(shopId) {
  return el(`<span class="shop-chip s${shopId}">${escapeHtml(SHOP_NAMES[shopId] || `Shop ${shopId}`)}</span>`);
}
export function statusDot(kind = 'neutral', pulse = false) {
  return el(`<span class="status-dot ${kind} ${pulse ? 'pulse' : ''}" aria-hidden="true"></span>`);
}
/* Provenance chip: MEASURED · DERIVED · REQUESTED · CONFIRMED · SIMULATED · UNAVAILABLE */
export function provBadge(kind, title = '') {
  const k = String(kind || '').toLowerCase();
  return el(`<span class="prov-badge ${k}" ${title ? `title="${escapeHtml(title)}"` : ''}>${escapeHtml(String(kind || '').toUpperCase())}</span>`);
}
export function sevIcon(severity) {
  const map = { CRITICAL: ['alert', 'crit'], WARN: ['alert', 'warn'], INFO: ['eye', 'info'], DATA_QUALITY: ['layers', 'dq'] };
  const [name, cls] = map[severity] || ['dot', 'info'];
  return el(iconSvg(name, `sev-icon ${cls}`));
}

/* ------------------------------ layout bits ------------------------------ */
export function pageHead(title, subtitle, actionsHtml = '') {
  return el(`
    <div class="page-head">
      <div>
        <h2 class="page-title">${escapeHtml(title)}</h2>
        <p class="page-subtitle">${subtitle}</p>
      </div>
      <div class="page-head-actions">${actionsHtml}</div>
    </div>`);
}

export function sectionTitle(text) {
  return el(`<h3 class="section-title">${escapeHtml(text)}</h3>`);
}

export function card({ eyebrow, title, sub = '', actions = '', body = '', foot = '', id = '', testid = '' }) {
  return el(`
    <article class="card" ${id ? `id="${id}"` : ''} ${testid ? `data-testid="${testid}"` : ''}>
      <div class="card-head">
        <div class="card-head-text">
          ${eyebrow ? `<span class="card-eyebrow">${escapeHtml(eyebrow)}</span>` : ''}
          <h3 class="card-title">${title}</h3>
          ${sub ? `<p class="card-sub">${sub}</p>` : ''}
        </div>
        ${actions ? `<div class="card-head-actions">${actions}</div>` : ''}
      </div>
      ${body}
      ${foot ? `<div class="card-foot">${foot}</div>` : ''}
    </article>`);
}

/* ------------------------------- KPI cards -------------------------------- */
/* tone: '' | ok | warn | crit | info | accent */
export function kpiCard({ label, foot = '', tone = '', testid = '', id = '' }) {
  return el(`
    <article class="kpi-card ${tone ? `tone-${tone}` : ''}" ${id ? `id="${id}"` : ''} ${testid ? `data-testid="${testid}"` : ''}>
      <div class="kpi-label">${escapeHtml(label)}</div>
      <div class="kpi-value" data-role="value">—</div>
      <div class="kpi-foot" data-role="foot">${foot}</div>
    </article>`);
}

/* value: number|null|{text, tone}; opts: {unit, footText, tone, dim, text} */
export function setKpi(cardEl, value, { unit = '', footText = null, tone = '', dim = false } = {}) {
  const valueEl = cardEl.querySelector('[data-role="value"]');
  const footEl = cardEl.querySelector('[data-role="foot"]');
  const cls = ['kpi-value'];
  if (tone) cls.push(`tone-${tone}`);
  if (dim) cls.push('dim');
  valueEl.className = cls.join(' ');
  if (value === null || value === undefined) {
    valueEl.textContent = '—';
  } else if (typeof value === 'object' && value.text !== undefined) {
    valueEl.textContent = value.text;
    if (value.tone) { valueEl.classList.add(`tone-${value.tone}`); valueEl.classList.remove('dim'); }
  } else {
    valueEl.textContent = fmtInt(value);
  }
  if (unit && value !== null && typeof value !== 'object') {
    valueEl.insertAdjacentHTML('beforeend', `<span class="kpi-unit">${escapeHtml(unit)}</span>`);
  }
  if (footText !== null && footText !== undefined) footEl.innerHTML = footText;
}

/* ----------------------------- status tiles ------------------------------- */
/* status: {tone: 'ok'|'warn'|'crit'|'info'|'', label, value, foot} */
export function statusTile(st) {
  return el(`
    <div class="status-tile ${st.tone ? `tone-${st.tone}` : ''}">
      <span class="tile-dot" aria-hidden="true"></span>
      <div class="tile-body">
        <div class="tile-label">${escapeHtml(st.label)}</div>
        <div class="tile-value">${st.value}</div>
        <div class="tile-foot">${st.foot || ''}</div>
      </div>
    </div>`);
}

/* ------------------------------ metric tiles ------------------------------ */
/* measure = { v, valid } | null ; opts: {unit, digits, label, foot, testid} */
export function metricCard({ label, unit = '', foot = '', testid = '', id = '' }) {
  return el(`
    <article class="card metric-card" ${id ? `id="${id}"` : ''} ${testid ? `data-testid="${testid}"` : ''}>
      <span class="live-tick" aria-hidden="true"></span>
      <div class="metric-label">${escapeHtml(label)}</div>
      <div class="metric-value" data-role="value">—</div>
      <div class="metric-foot" data-role="foot">${foot}</div>
    </article>`);
}

export function setMetric(cardEl, measure, { unit = '', digits = 2, footText = null, invalidText = 'Invalid reading', naText = 'No data' } = {}) {
  const valueEl = cardEl.querySelector('[data-role="value"]');
  const footEl = cardEl.querySelector('[data-role="foot"]');
  cardEl.classList.remove('tick');
  if (!measure || (measure.v === null || measure.v === undefined)) {
    valueEl.textContent = naText;
    valueEl.classList.add('dim');
    valueEl.classList.remove('invalid');
    if (footText !== null) footEl.textContent = footText;
    return;
  }
  if (measure.valid === false) {
    valueEl.textContent = invalidText;
    valueEl.classList.add('invalid');
    valueEl.classList.remove('dim');
    if (footText !== null) footEl.textContent = footText;
    return;
  }
  valueEl.classList.remove('dim', 'invalid');
  valueEl.innerHTML = `${escapeHtml(fmtVal(measure.v, digits))}${unit ? `<span class="metric-unit">${escapeHtml(unit)}</span>` : ''}`;
  if (footText !== null) footEl.textContent = footText;
  /* brief live-tick pulse so fresh values are noticeable without implying hardware */
  void cardEl.offsetWidth;
  cardEl.classList.add('tick');
  setTimeout(() => cardEl.classList.remove('tick'), 900);
}

export function setTrendFoot(cardEl, measure, history, pickFn, unitLabel) {
  const footEl = cardEl.querySelector('[data-role="foot"]');
  if (!footEl) return;
  const parts = [];
  if (footEl.dataset.baseFoot) parts.push(escapeHtml(footEl.dataset.baseFoot));
  const prev = history.length >= 2 ? pickFn(history[history.length - 2]) : null;
  const last = history.length >= 1 ? pickFn(history[history.length - 1]) : null;
  if (prev && last && prev.v !== null && last.v !== null && prev.valid && last.valid) {
    const delta = last.v - prev.v;
    const cls = delta > 0.05 ? 'up' : delta < -0.05 ? 'down' : 'flat';
    const arrow = cls === 'up' ? '▲' : cls === 'down' ? '▼' : '—';
    parts.push(`<span class="metric-trend ${cls}">${arrow} ${Math.abs(delta).toFixed(2)} ${escapeHtml(unitLabel)}</span>`);
  }
  footEl.innerHTML = parts.join(' ') || footEl.innerHTML;
}

/* --------------------------- empty / pending states ----------------------- */
export function emptyState(title, sub, icon = 'chart') {
  return el(`
    <div class="empty-state">
      ${iconSvg(icon, 'empty-icon')}
      <b>${escapeHtml(title)}</b>
      <span>${sub}</span>
    </div>`);
}
export function pendingBox(title, text) {
  return el(`<div class="pending-box"><b>${escapeHtml(title)}</b> — ${escapeHtml(text)}</div>`);
}

/* --------------------------------- tables --------------------------------- */
export function dataTable(columns, rowsHtml) {
  const head = columns.map((c) => `<th${c.num ? ' style="text-align:right"' : ''}>${escapeHtml(c.label)}</th>`).join('');
  return el(`
    <div class="table-wrap">
      <table class="data"><thead><tr>${head}</tr></thead><tbody>${rowsHtml}</tbody></table>
    </div>`);
}
export function emptyRowSpan(colCount, message) {
  return `<tr><td colspan="${colCount}" class="empty-cell">${escapeHtml(message)}</td></tr>`;
}

/* --------------------------------- charts --------------------------------- */
export function chartCard({ title, sub = '', tagKind = 'sim', tagText = '', frameId, emptyId, height = '' }) {
  return el(`
    <article class="card">
      <div class="card-head">
        <div class="card-head-text">
          <h3 class="card-title">${escapeHtml(title)}</h3>
          ${sub ? `<p class="card-sub" data-role="chartsub">${sub}</p>` : ''}
        </div>
        <div class="card-head-actions">
          <span class="chart-tag ${tagKind}" data-role="tag">${escapeHtml(tagText)}</span>
        </div>
      </div>
      <div class="chart-frame ${height}" data-chart-frame>
        <canvas id="${frameId}" role="img" aria-label="${escapeHtml(title)}"></canvas>
        <div class="chart-empty" id="${emptyId}" hidden><b>No data yet</b><span>Chart fills automatically once readings arrive.</span></div>
      </div>
    </article>`);
}

export function setChartTag(cardEl, mode) {
  const tag = cardEl.querySelector('[data-role="tag"]');
  if (!tag) return;
  if (mode === 'DEMO') { tag.className = 'chart-tag'; tag.textContent = 'SIMULATED DATA'; }
  else { tag.className = 'chart-tag real'; tag.textContent = 'REAL BACKEND DATA'; }
}

/* ------------------------------ fan level tiles ---------------------------- */
export function fanStages() {
  return el(`
    <div class="fan-level-row">
      <div class="fan-stage recommended" data-testid="fan-recommended">
        <div class="stage-label">1 · Smart Logic recommended</div>
        <div class="stage-value" data-role="v">—</div>
        <div class="stage-word" data-role="w">not available</div>
        <div class="stage-time" data-role="t"></div>
      </div>
      <div class="fan-stage requested" data-testid="fan-requested">
        <div class="stage-label">2 · Requested (command)</div>
        <div class="stage-value" data-role="v">—</div>
        <div class="stage-word" data-role="w">no command sent</div>
        <div class="stage-time" data-role="t"></div>
      </div>
      <div class="fan-stage confirmed" data-testid="fan-confirmed">
        <div class="stage-label">3 · Confirmed by node</div>
        <div class="stage-value" data-role="v">—</div>
        <div class="stage-word" data-role="w">no confirmation</div>
        <div class="stage-time" data-role="t"></div>
      </div>
    </div>`);
}

export function setFanStage(stageEl, level, word, timeUnix) {
  const v = stageEl.querySelector('[data-role="v"]');
  const w = stageEl.querySelector('[data-role="w"]');
  const t = stageEl.querySelector('[data-role="t"]');
  if (level === null || level === undefined) {
    v.textContent = '—'; w.textContent = word || 'not available';
  } else {
    v.textContent = String(level);
    w.textContent = word || FAN_WORDS[level] || String(level);
  }
  t.textContent = timeUnix ? `at ${fmtClock(timeUnix)}` : '';
}

/* --------------------- fan level selector (Devices page) ------------------- */
/* marks: {current: 0..2|null, requested: 0..2|null} — chips show which level
   is node-reported and which is requested; selection is the DESIRED level.
   The firmware contract is 0..2 (OFF / MEDIUM / HIGH): level 3 does not
   exist and is never offered. */
export function levelSelect({ onPick, marks = { current: null, requested: null } } = {}) {
  const words = ['OFF', 'MEDIUM', 'HIGH'];
  const wrap = el('<div class="level-select" role="group" aria-label="Desired fan level"></div>');
  for (let lv = 0; lv <= 2; lv++) {
    const b = el(`
      <button class="level-opt" type="button" data-level="${lv}" aria-pressed="false">
        <span class="lv-marks"></span>
        <div class="lv-num">${lv}</div>
        <div class="lv-word">${words[lv]}</div>
      </button>`);
    b.addEventListener('click', () => onPick && onPick(lv));
    wrap.appendChild(b);
  }
  paintLevelSelect(wrap, marks);
  return wrap;
}

export function paintLevelSelect(wrap, marks = {}) {
  const { current = null, requested = null, desired = null } = marks;
  wrap.querySelectorAll('.level-opt').forEach((b) => {
    const lv = Number(b.dataset.level);
    const slot = b.querySelector('.lv-marks');
    slot.innerHTML = '';
    if (current === lv) slot.insertAdjacentHTML('beforeend', '<span class="lv-mark now" title="Node-reported level">CONFIRMED</span>');
    if (requested === lv) slot.insertAdjacentHTML('beforeend', '<span class="lv-mark req" title="Requested via command">REQUESTED</span>');
    b.setAttribute('aria-pressed', desired === lv ? 'true' : 'false');
  });
}

/* ------------------------------ lifecycle timeline ------------------------- */
/* rows: [{label, timeUnix|null, state: 'done'|'current'|'failed'|'', detail}] */
export function timeline(rows) {
  const wrap = el('<div class="timeline"></div>');
  for (const r of rows) {
    wrap.appendChild(el(`
      <div class="timeline-row ${r.state || ''}">
        <span class="tl-dot" aria-hidden="true"></span>
        <div class="tl-body">
          <b>${escapeHtml(r.label)}</b>${r.detail ? ` — ${escapeHtml(r.detail)}` : ''}
          ${r.timeUnix ? `<div class="tl-time">${escapeHtml(fmtDateTime(r.timeUnix))}</div>` : ''}
        </div>
      </div>`));
  }
  return wrap;
}

/* ------------------------------ shop tabs ---------------------------------- */
export function shopTabs(activeId, onSelect) {
  const wrap = el(`<div class="shop-tabs" role="group" aria-label="Select shop"></div>`);
  for (const sid of [1, 2, 3]) {
    const b = el(`
      <button class="shop-tab" type="button" data-shop="${sid}" aria-pressed="${sid === activeId}">
        <span class="tab-dot s${sid}" aria-hidden="true"></span>
        <span class="tab-number">0${sid}</span>
        <span>${escapeHtml(SHOP_NAMES[sid])}</span>
      </button>`);
    b.addEventListener('click', () => onSelect(sid));
    wrap.appendChild(b);
  }
  return wrap;
}

/* ------------------------------ pagination ---------------------------------
   Server-side pager (Phase 2). The page owns fetching; this only renders the
   controls and reports the requested offset. */
export function pager({ offset = 0, limit = 25, total = 0, onPage }) {
  const page = Math.floor(offset / Math.max(1, limit)) + 1;
  const pages = Math.max(1, Math.ceil(total / Math.max(1, limit)));
  const from = total === 0 ? 0 : offset + 1;
  const to = Math.min(total, offset + limit);
  const wrap = el(`
    <div class="pager" data-testid="pager">
      <span class="pager-info">showing ${from}–${to} of ${total}</span>
      <div class="pager-buttons">
        <button class="secondary-button" type="button" data-role="prev"
                ${page <= 1 ? 'disabled' : ''}>← Prev</button>
        <span class="pager-info">page ${page} / ${pages}</span>
        <button class="secondary-button" type="button" data-role="next"
                ${page >= pages ? 'disabled' : ''}>Next →</button>
      </div>
    </div>`);
  wrap.querySelector('[data-role="prev"]').addEventListener('click', () => {
    if (page > 1) onPage(Math.max(0, offset - limit));
  });
  wrap.querySelector('[data-role="next"]').addEventListener('click', () => {
    if (page < pages) onPage(offset + limit);
  });
  return wrap;
}

/* Live-feed chip (System & Network Health + diagnostic views). */
export function feedChip(describe) {
  const map = {
    LIVE: ['good', false], POLLING: ['warn', false],
    OFF: ['neutral', false], DEMO: ['warn', true],
  };
  const [kind, pulse] = map[describe.status] || map.OFF;
  return el(`
    <span class="feed-chip" data-testid="feed-chip">
      <span class="status-dot ${kind} ${pulse ? 'pulse' : ''}"></span>
      <b>${escapeHtml(describe.status)}</b>
      <span class="mono">events ${describe.eventCount ?? 0} · last id ${describe.lastEventId ?? 0}</span>
    </span>`);
}

/* ------------------------------ data-quality ------------------------------- */
export function freshnessBadge(dataState) {
  const map = { RECENT: 'ok', STALE: 'warn', NO_DATA: 'neutral' };
  const label = { RECENT: 'Live', STALE: 'Stale data', NO_DATA: 'No data' };
  return badge(label[dataState] || dataState, map[dataState] || 'neutral');
}
export function mqBadge(mq) {
  if (!mq) return badge('NO DATA', 'dim');
  if (mq.state === 'NOT_INSTALLED') return badge('NOT INSTALLED', 'notinstalled');
  if (mq.state === 'OK') return badge('RAW ADC', 'info');
  return badge('NO DATA', 'dim');
}
export function healthChip(name, value) {
  const kind = value === 'ok' ? 'ok' : value === 'warmup' ? 'info' : value === 'not_installed' ? 'notinstalled' : 'crit';
  const label = String(value || 'unknown').replace('_', ' ').toUpperCase();
  return `<span class="badge ${kind}">${escapeHtml(name)}: ${escapeHtml(label)}</span>`;
}
export function fmtTs(unix) { return fmtDateTime(unix); }

/* ------------------------- attention & activity ---------------------------- */
/* attentionItem: severity 'crit'|'warn'|'info'; link: {href, label} */
export function attentionItem({ severity, title, meta, href, linkLabel = 'Open' }) {
  const [iconName, iconCls] = severity === 'crit' ? ['alert', 'crit'] : severity === 'warn' ? ['alert', 'warn'] : ['eye', 'info'];
  return el(`
    <div class="attention-item sev-${severity}" data-sev="${severity}">
      ${iconSvg(iconName, `sev-icon ${iconCls}`)}
      <div class="at-body">
        <div class="at-title">${title}</div>
        <div class="at-meta">${meta}</div>
      </div>
      ${href ? `<a class="at-go" href="${escapeHtml(href)}">${escapeHtml(linkLabel)} →</a>` : ''}
    </div>`);
}

/* activityItem: kind 'telemetry'|'command'|'alert'|'system' */
export function activityItem({ kind, icon = 'dot', html, time, timeUnix = null }) {
  const t = time || (timeUnix ? fmtClock(timeUnix) : '');
  return el(`
    <div class="activity-item">
      ${iconSvg(icon, `act-icon ${kind}`)}
      <div class="act-body">${html}</div>
      <span class="act-time">${escapeHtml(t)}</span>
    </div>`);
}
