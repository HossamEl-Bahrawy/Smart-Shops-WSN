/* pages/health.js — Page 6: System & Network Health (Industrial Graphite redesign).
   Backend service health, per-shop data freshness, node status transitions,
   the processing-ledger diagnostics INCLUDING the failed-work list and the
   operator retry action (real /api/processing/failed + /api/processing/retry),
   and the live-update feed status (SSE vs polling fallback).
   Redesign: a status-tile row gives the at-a-glance answer, the ledger
   renders as a stat strip, and every status keeps its text label.
   Only supported signals are shown; unavailable diagnostics are explicit,
   never fabricated. */

import {
  escapeHtml, fmtDateTime, fmtAge, fmtInt, state,
} from '../core.js';
import {
  el, pageHead, sectionTitle, card, badge, statusBadge, simBadge, shopChip,
  freshnessBadge, healthChip, pendingBox, emptyState, dataTable, emptyRowSpan,
  feedChip, statusTile,
} from '../components.js';
import { realApi } from '../api.js';
import { liveFeed } from '../events.js';

let rootEl = null;
let retrying = false;

export function createHealthPage() {
  return {
    render(root, snap, ctx) {
      rootEl = root;
      root.innerHTML = '';

      root.appendChild(pageHead(
        'System & Network Health',
        'Observable system status: backend service, data freshness, node transitions, processing durability and the live-update channel. "Offline" claims come only from gateway-reported transitions or freshness.',
      ));

      /* at-a-glance status tiles */
      root.appendChild(el('<div class="status-tiles section" data-role="tiles" data-testid="health-tiles"></div>'));

      const gridTop = el('<div class="grid grid-2 section"></div>');

      /* backend service + feed */
      gridTop.appendChild(card({
        eyebrow: 'BACKEND SERVICE', title: 'Flask API health', testid: 'api-health-card',
        body: `<div class="kv-list" data-role="api"></div>
               <div style="margin-top:12px" data-role="feed"></div>`,
        foot: 'Health is checked with GET /api/health. Push updates come from /api/events (SSE); polling remains the correctness fallback.',
      }));

      /* processing durability */
      gridTop.appendChild(card({
        eyebrow: 'PROCESSING DURABILITY', title: 'Ingestion ledger & recovery', testid: 'processing-card',
        body: `<div data-role="processing"></div>`,
        foot: 'Every accepted message is tracked in the processing_ledger; failures are never silent.',
      }));

      root.appendChild(gridTop);

      /* failed work + retry (real recovery controls) */
      root.appendChild(card({
        eyebrow: 'RECOVERY', title: 'Failed / pending processing work', testid: 'recovery-card',
        body: `<div data-role="failed"></div>`,
        sub: 'Retry reprocesses unfinished ledger rows through the SAME coordinated transaction as fresh messages. Retry is operator-triggered only — page refreshes never start recovery automatically.',
      }));

      /* freshness table */
      root.appendChild(card({
        eyebrow: 'DATA FRESHNESS', title: 'Per-shop freshness & node status', testid: 'freshness-card',
        body: `<div data-role="freshness"></div>`,
        sub: 'RECENT = stored within 30 s · STALE = older · NO_DATA = nothing stored yet.',
      }));

      /* data-quality observations */
      root.appendChild(card({
        eyebrow: 'DATA QUALITY OBSERVATIONS', title: 'Sensor validity signals', testid: 'quality-card',
        body: `<div data-role="quality"></div>`,
        sub: 'Derived from the engine health view (warm-up, invalid, not_installed). These are observations, not Smart Logic alerts.',
      }));

      this.update(snap);
    },

    updateFeedState() {
      if (!rootEl) return;
      const feedSlot = rootEl.querySelector('[data-role="feed"]');
      if (feedSlot) {
        feedSlot.innerHTML = '';
        feedSlot.appendChild(feedChip(describeFeed()));
      }
    },

    update(snap) {
      if (!rootEl || !snap) return;
      this.updateFeedState();
      renderTiles(snap);

      /* backend service */
      const api = rootEl.querySelector('[data-role="api"]');
      if (state.mode === 'DEMO') {
        api.innerHTML = `
          <div class="kv-row"><span class="k">Mode</span><span class="v plain" style="color:var(--warn)">DEMO MODE — simulation active</span></div>
          <div class="kv-row"><span class="k">Telemetry path</span><span class="v plain" style="color:var(--text-faint)">in-browser simulation provider (no backend writes)</span></div>
          <div class="kv-row"><span class="k">Flask API reachable</span><span class="v">${snap.apiHealthy === null ? 'not probed in demo' : (snap.apiHealthy ? 'yes' : 'no')}</span></div>
          <div class="kv-row"><span class="k">Snapshot generated</span><span class="v">${escapeHtml(fmtDateTime(snap.generatedAt))}</span></div>`;
        api.appendChild(el('<div style="padding-top:8px"></div>')).appendChild(simBadge('All values on this page are simulated'));
      } else {
        api.innerHTML = `
          <div class="kv-row"><span class="k">API status</span><span class="v plain">${snap.apiHealthy ? 'OK — /api/health responds' : 'UNREACHABLE — check the Flask process'}</span></div>
          <div class="kv-row"><span class="k">Last snapshot</span><span class="v">${escapeHtml(fmtDateTime(snap.generatedAt))}</span></div>
          <div class="kv-row"><span class="k">Safety poll cadence</span><span class="v plain">${liveFeed.status === 'LIVE' ? '15 s (push channel live) · 5 s when it degrades' : '5 s (fallback)'}</span></div>
          ${snap.errors && snap.errors.length ? `<div class="kv-row"><span class="k">Section errors</span><span class="v plain" style="color:var(--crit)">${escapeHtml(snap.errors.join(' · '))}</span></div>` : ''}`;
      }

      /* processing */
      const proc = rootEl.querySelector('[data-role="processing"]');
      const p = snap.processing;
      if (!p) {
        proc.innerHTML = '';
        proc.appendChild(emptyState('Processing diagnostics unavailable', 'The backend did not return /api/processing/status.', 'layers'));
      } else if (p.simulated) {
        proc.innerHTML = `
          <div class="window-stats" style="margin-bottom:12px">
            <div class="window-stat"><span>Processed (sim)</span><b>${escapeHtml(fmtInt(p.ledger.PROCESSED))}</b></div>
            <div class="window-stat"><span>Failed (sim)</span><b>${escapeHtml(fmtInt(p.ledger.FAILED))}</b></div>
          </div>
          <div class="kv-row"><span class="k">Note</span><span class="v plain" style="color:var(--text-faint)">simulated counts — no real ledger exists in DEMO MODE</span></div>`;
        proc.appendChild(el('<div style="padding-top:8px"></div>')).appendChild(simBadge('Simulated diagnostics'));
      } else {
        const L = p.ledger || {};
        const badCount = (L.FAILED ?? 0) + (L.RETRY_PENDING ?? 0) + (L.DEAD ?? 0);
        proc.innerHTML = `
          <div class="window-stats" style="margin-bottom:12px">
            <div class="window-stat"><span>Processed</span><b>${escapeHtml(fmtInt(L.PROCESSED ?? 0))}</b></div>
            <div class="window-stat"><span>Pending / processing</span><b>${escapeHtml(fmtInt(L.PENDING ?? 0))} / ${escapeHtml(fmtInt(L.PROCESSING ?? 0))}</b></div>
            <div class="window-stat"><span>Failed / retry / dead</span><b style="color:${badCount > 0 ? 'var(--warn)' : 'var(--text-hi)'}">${escapeHtml(fmtInt(L.FAILED ?? 0))} / ${escapeHtml(fmtInt(L.RETRY_PENDING ?? 0))} / ${escapeHtml(fmtInt(L.DEAD ?? 0))}</b></div>
            <div class="window-stat"><span>Active alerts</span><b>${escapeHtml(fmtInt((p.alerts && p.alerts.active) ?? 0))}</b></div>
            <div class="window-stat"><span>Recovery ticks</span><b>${escapeHtml(fmtInt(p.recovery_ticks ?? '—'))}</b></div>
          </div>
          <div class="kv-row"><span class="k">Max attempts per message</span><span class="v">${escapeHtml(fmtInt(p.max_attempts ?? '—'))}</span></div>`;
      }

      /* failed work + retry (REAL only; skip while a retry is in flight so
         its result text is not wiped by the periodic refresh) */
      if (state.mode === 'REAL') {
        if (!retrying) renderFailedWork();
      } else {
        const f = rootEl.querySelector('[data-role="failed"]');
        f.innerHTML = '';
        f.appendChild(emptyState('Recovery controls are REAL-mode features',
          'DEMO MODE has no real ledger; simulated diagnostics above are display-only.', 'layers'));
      }

      /* freshness table */
      const fresh = rootEl.querySelector('[data-role="freshness"]');
      const rows = [1, 2, 3].map((sid) => {
        const s = snap.shops[sid];
        return `
          <tr data-testid="freshness-row-${sid}">
            <td>${shopChip(sid).outerHTML}</td>
            <td>${freshnessBadge(s.dataState).outerHTML}</td>
            <td class="num">${s.readingAgeSeconds === null ? '—' : escapeHtml(fmtAge(s.readingAgeSeconds))}</td>
            <td class="num">${s.reading ? escapeHtml(fmtDateTime(s.reading.receivedAt)) : '—'}</td>
            <td>${s.nodeOnline === false ? '<span class="badge crit">OFFLINE</span>' : s.nodeOnline === true ? '<span class="badge ok">ONLINE</span>' : '<span class="badge neutral">UNKNOWN</span>'}</td>
            <td class="num">${s.lastNodeStatus ? `${escapeHtml(s.lastNodeStatus.status)} · ${escapeHtml(fmtDateTime(s.lastNodeStatus.event_at))}` : 'no transitions'}</td>
          </tr>`;
      }).join('');
      fresh.innerHTML = '';
      fresh.appendChild(dataTable(
        [{ label: 'Shop' }, { label: 'Data state' }, { label: 'Age' }, { label: 'Last reading received' }, { label: 'Node (reported)' }, { label: 'Last transition' }],
        rows,
      ));

      /* quality observations */
      const quality = rootEl.querySelector('[data-role="quality"]');
      quality.innerHTML = '';
      let any = false;
      for (const sid of [1, 2, 3]) {
        const s = snap.shops[sid];
        const h = s.smartLogic && s.smartLogic.health;
        const line = el('<div class="row" style="gap:8px;margin-bottom:8px"></div>');
        line.appendChild(shopChip(sid));
        if (state.mode === 'DEMO' && s.smartLogic.integrationPending) {
          line.appendChild(pendingBox('Smart Logic integration pending', 'no health observations available in this scenario'));
          quality.appendChild(line);
          any = true;
          continue;
        }
        if (!h) {
          line.appendChild(badge('NO ENGINE DATA — start the backend and send telemetry', 'neutral'));
        } else {
          for (const [sensor, value] of Object.entries(h)) {
            line.appendChild(el(healthChip(sensor, value)));
            any = true;
          }
        }
        quality.appendChild(line);
      }
      if (!any && state.mode === 'REAL') {
        quality.appendChild(emptyState('Waiting for engine health data',
          'Health observations appear after the backend processes telemetry.', 'eye'));
      }
    },

    destroy() { rootEl = null; },
  };
}

/* at-a-glance tiles (top of page) */
function renderTiles(snap) {
  const slot = rootEl.querySelector('[data-role="tiles"]');
  if (!slot) return;
  slot.innerHTML = '';

  /* API */
  if (state.mode === 'DEMO') {
    slot.appendChild(statusTile({ tone: 'warn', label: 'Data source', value: 'DEMO — simulation', foot: 'browser-local · no backend writes' }));
  } else {
    slot.appendChild(statusTile({
      tone: snap.apiHealthy ? 'ok' : 'crit',
      label: 'Flask API',
      value: snap.apiHealthy ? 'Connected' : 'Unreachable',
      foot: snap.apiHealthy ? '/api/health responding' : 'check the Flask process',
    }));
  }

  /* feed */
  const d = describeFeed();
  const feedTone = d.status === 'LIVE' ? 'ok' : d.status === 'POLLING' ? 'warn' : d.status === 'DEMO' ? 'warn' : '';
  const feedFoot = d.status === 'LIVE' ? 'SSE push · safety poll 15 s'
    : d.status === 'POLLING' ? 'polling fallback · 5 s cadence'
      : d.status === 'DEMO' ? 'simulation generates its own stream' : 'feed not started';
  slot.appendChild(statusTile({ tone: feedTone, label: 'Live feed', value: d.status, foot: feedFoot }));

  /* processing failures */
  const p = snap.processing;
  if (p && !p.simulated) {
    const L = p.ledger || {};
    const bad = (L.FAILED ?? 0) + (L.RETRY_PENDING ?? 0) + (L.DEAD ?? 0);
    slot.appendChild(statusTile({
      tone: bad > 0 ? 'warn' : 'ok',
      label: 'Processing ledger',
      value: bad > 0 ? `${bad} unfinished` : 'All processed',
      foot: `${fmtInt(L.PROCESSED ?? 0)} processed · retry is operator-triggered`,
    }));
  } else if (p && p.simulated) {
    slot.appendChild(statusTile({ tone: '', label: 'Processing ledger', value: 'Simulated', foot: 'no real ledger in DEMO MODE' }));
  }

  /* active alerts */
  const activeAlerts = (snap.alerts || []).filter((a) => a.status === 'active');
  const crit = activeAlerts.filter((a) => a.severity === 'CRITICAL').length;
  slot.appendChild(statusTile({
    tone: crit > 0 ? 'crit' : activeAlerts.length ? 'warn' : 'ok',
    label: 'Active alerts',
    value: fmtInt(activeAlerts.length),
    foot: activeAlerts.length
      ? `${crit} critical · ${activeAlerts.length - crit} lower severity`
      : 'no active alerts',
  }));
}

function describeFeed() {
  if (state.mode === 'DEMO') {
    return { status: 'DEMO', eventCount: 0, lastEventId: 0 };
  }
  const d = liveFeed.describe();
  return { status: d.status, eventCount: d.eventCount, lastEventId: d.lastEventId };
}

/* ------------------- failed processing work + retry ----------------------- */
async function renderFailedWork() {
  if (!rootEl) return;
  const slot = rootEl.querySelector('[data-role="failed"]');
  if (!slot) return;
  try {
    const res = await realApi.processingFailed(50);
    const rowsAll = res.failed || [];
    slot.innerHTML = '';

    const unfinished = rowsAll.filter((r) => r.status !== 'PROCESSED');
    if (!unfinished.length) {
      slot.appendChild(emptyState('No unfinished processing work',
        'Every accepted message is PROCESSED (or the ledger is empty).', 'check'));
      return;
    }

    const rows = unfinished.slice(0, 10).map((r) => `
      <tr data-testid="ledger-row">
        <td class="num mono" style="font-size:11px">${escapeHtml(String(r.msg_key))}</td>
        <td>${statusBadge(r.status)}</td>
        <td class="num">${escapeHtml(fmtInt(r.attempts))}</td>
        <td class="num">${escapeHtml(String(r.shop_id ?? '—'))}</td>
        <td style="max-width:260px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${escapeHtml(String(r.last_error || ''))}">${r.last_error ? escapeHtml(String(r.last_error)) : '—'}</td>
        <td class="num">${r.next_retry_at ? escapeHtml(fmtDateTime(r.next_retry_at)) : '—'}</td>
      </tr>`).join('');
    slot.appendChild(dataTable(
      [{ label: 'Message' }, { label: 'Status' }, { label: 'Attempts' }, { label: 'Shop' }, { label: 'Last error' }, { label: 'Next retry' }],
      rows,
    ));

    const actions = el('<div class="row" style="gap:10px;margin-top:12px"></div>');
    const retryBtn = el('<button class="primary-button" type="button" data-testid="retry-btn">Retry unfinished work</button>');
    const resultSpan = el('<span class="mini" data-role="retryResult" role="status" aria-live="polite"></span>');
    retryBtn.addEventListener('click', async () => {
      if (retrying) return;
      retrying = true;
      retryBtn.disabled = true;
      resultSpan.textContent = 'Retrying…';
      try {
        const summary = await realApi.retryProcessing(50);
        resultSpan.textContent = `Backend result: attempted ${summary.attempted}, processed ${summary.processed}, still failed ${summary.still_failed}.`;
        await renderFailedWork();
      } catch (err) {
        resultSpan.textContent = `Retry failed: ${err.message}`;
      } finally {
        retrying = false;
        if (retryBtn.isConnected) retryBtn.disabled = false;
      }
    });
    actions.appendChild(retryBtn);
    actions.appendChild(resultSpan);
    actions.appendChild(el('<span class="mini" style="color:var(--text-faint)">DEAD rows are never reprocessed (retry budget exhausted).</span>'));
    slot.appendChild(actions);
  } catch (err) {
    slot.innerHTML = '';
    slot.appendChild(emptyState('Could not load failed work', err.message, 'alert'));
  }
}
