/* pages/branch.js — Page 2: Branch Details (Industrial Graphite redesign).
   Shop-switchable deep view organized into titled sections:
     Climate & environment (tiles + temperature/humidity history chart)
     Electrical (current MEASURED · power DERIVED on the node bus)
     Air quality (MQ-135 raw ADC, Shop 1 only)
     Occupancy (IR-pair count + cumulative counters, kept distinct)
     Fan control (recommended → requested → confirmed pipeline + visual)
     Smart Logic (engine summary + persisted decision history, paginated)
   Every tile carries a provenance chip (MEASURED / DERIVED / …) and honest
   empty/invalid states. Units, timestamps and validity are always shown. */

import {
  escapeHtml, fmtVal, fmtInt, fmtAge, fmtClock, fmtDateTime,
  FAN_WORDS, state,
} from '../core.js';
import {
  el, pageHead, sectionTitle, card, badge, statusBadge, simBadge, sevBadge,
  metricCard, setMetric, freshnessBadge, mqBadge, healthChip, provBadge,
  emptyState, pendingBox, fanStages, setFanStage, shopTabs, fmtTs, pager,
} from '../components.js';
import { realApi } from '../api.js';
import {
  createLineChart, updateLineChart, destroyChart,
  TEMP_COLOR, HUMIDITY_COLOR,
} from '../charts.js';
import { createFanVisual } from '../fanVisual.js';

let rootEl = null;
let shopId = 1;
let ctxRef = null;
let branchFan = null;         // small live fan visual
let intelBodyEl = null;       // compact intelligence summary slot
let climateChart = null;
let decOffset = 0;
const DEC_PAGE = 8;

export function createBranchPage(initialShop) {
  shopId = initialShop || 1;
  decOffset = 0;
  return {
    render(root, snap, ctx) {
      rootEl = root; ctxRef = ctx;
      root.innerHTML = '';
      root.appendChild(pageHead(
        'Branch Details',
        'Deep view per shop: climate, electrical, air quality, occupancy, fan control and Smart Logic outputs. Units, timestamps and validity are always shown.',
      ));
      root.appendChild(el('<div class="section" data-role="tabs"></div>'));
      this.renderTabs(root.querySelector('[data-role="tabs"]'));

      /* ---------- Climate & environment ---------- */
      root.appendChild(sectionTitle('Climate & environment'));
      const climateGrid = el('<div class="grid grid-2 section" style="margin-bottom:16px"></div>');
      const tiles = el('<div class="grid" style="grid-template-columns:1fr 1fr;gap:16px;align-content:start"></div>');
      const tempTile = metricCard({ label: 'Temperature', unit: '°C', foot: 'DHT11 · degrees Celsius', testid: 'temp-tile' });
      const humTile = metricCard({ label: 'Humidity', unit: '% RH', foot: 'DHT11 · relative humidity', testid: 'humidity-tile' });
      tiles.append(tempTile, humTile);
      const chartCardEl = el(`
        <article class="card">
          <div class="card-head"><div class="card-head-text">
            <h3 class="card-title">Recent temperature &amp; humidity</h3>
            <p class="card-sub" data-role="chartsub">Bounded history window · invalid samples stay gaps</p>
          </div>
          <div class="card-head-actions"><span class="chart-tag ${state.mode === 'DEMO' ? '' : 'real'}" data-role="tag">${state.mode === 'DEMO' ? 'SIMULATED DATA' : 'REAL BACKEND DATA'}</span></div></div>
          <div class="chart-frame sm"><canvas id="branchClimateChart" role="img" aria-label="Temperature and humidity history"></canvas>
            <div class="chart-empty" id="branchClimateEmpty" hidden><b>No history yet</b><span>Charts fill once readings arrive.</span></div>
          </div>
        </article>`);
      climateGrid.append(tiles, chartCardEl);
      root.appendChild(climateGrid);

      /* ---------- Electrical ---------- */
      root.appendChild(sectionTitle('Electrical'));
      const elecGrid = el('<div class="grid grid-2 section" style="margin-bottom:16px"></div>');
      const currentTile = metricCard({ label: 'Current', unit: 'A', foot: 'ACS712-20A · 0.100 V/A nominal', testid: 'current-tile' });
      const powerTile = metricCard({ label: 'Power', unit: 'W', foot: 'P = 5.0 V × I (node bus binding)', testid: 'power-tile' });
      currentTile.querySelector('.metric-label').appendChild(provBadge('Measured', 'Direct ACS712 measurement'));
      powerTile.querySelector('.metric-label').appendChild(provBadge('Derived', 'Computed on the node bus from current — not independently measured'));
      elecGrid.append(currentTile, powerTile);
      root.appendChild(elecGrid);

      /* ---------- Air quality ---------- */
      root.appendChild(sectionTitle('Air quality'));
      const airGrid = el('<div class="grid grid-2 section" style="margin-bottom:16px"></div>');
      const mqTile = metricCard({ label: 'MQ-135 raw ADC', foot: 'Uncalibrated raw count · Shop 1 only', testid: 'mq-tile' });
      airGrid.appendChild(mqTile);
      airGrid.appendChild(el(`
        <article class="card">
          <div class="card-head"><div class="card-head-text">
            <h3 class="card-title">About this sensor</h3>
          </div></div>
          <p class="card-sub" style="line-height:1.6">
            The MQ-135 is installed in <b style="color:var(--text-hi)">Shop 1 only</b>. The dashboard shows the
            raw ADC count (0–4095) exactly as the node reports it — no PPM conversion, pollutant concentration
            or air-quality category is inferred, because no validated calibration exists in this system.
          </p>
        </article>`));
      root.appendChild(airGrid);

      /* ---------- Occupancy ---------- */
      root.appendChild(sectionTitle('Occupancy'));
      const occCard = card({
        eyebrow: 'IR ENTRY/EXIT PAIR', title: 'People in the shop', testid: 'occupancy-card',
        body: `<div class="grid" style="grid-template-columns:1fr 1fr;gap:16px">
                 <div id="occSlot"></div>
                 <div class="kv-list" data-role="counters"></div>
               </div>`,
        foot: 'Current occupancy and cumulative entry/exit counters are distinct values; counters appear only when the source provides them.',
      });
      root.appendChild(occCard);
      const occTile = metricCard({ label: 'Current occupancy', unit: 'people', foot: 'IR pair · customers field', testid: 'occupancy-tile' });
      occCard.querySelector('#occSlot').appendChild(occTile);

      /* ---------- Occupancy Intelligence + Fan Logic summary ---------- */
      root.appendChild(sectionTitle('Intelligence summary'));
      const intelCard = card({
        eyebrow: 'THIS SHOP ONLY', title: 'Occupancy & fan-rule summary',
        testid: 'intelligence-summary-card',
        body: `<div class="kv-list" data-role="intelBody"></div>`,
        foot: 'Compact view for the selected shop only — full analytics live on the Analytics page; the complete rule-engine card lives on Devices & Fan Control.',
        actions: `<a class="text-button" href="#/analytics?shop=${shopId}">Open Analytics →</a>`,
      });
      root.appendChild(intelCard);
      intelBodyEl = intelCard.querySelector('[data-role="intelBody"]');

      /* ---------- Fan control ---------- */
      root.appendChild(sectionTitle('Fan control'));
      const fanCard = card({
        eyebrow: 'LEVEL PIPELINE', title: 'Recommended → requested → confirmed', testid: 'fan-card',
        body: `<div id="fanSlot"></div>`,
        foot: 'Fan level is a software command level (0–2: OFF / MEDIUM / HIGH), never a measured RPM. Animation speed illustrates the level only.',
        actions: `<a class="text-button" href="#/devices?shop=${shopId}">Open Devices & Fan Control →</a>`,
      });
      root.appendChild(fanCard);
      const stages = fanStages();
      fanCard.querySelector('#fanSlot').appendChild(stages);

      /* ---------- Smart Logic ---------- */
      root.appendChild(sectionTitle('Smart Logic'));
      const slGrid = el('<div class="grid grid-3-2"></div>');
      slGrid.appendChild(card({
        eyebrow: 'ENGINE SUMMARY', title: 'Supervisor & sensor health', testid: 'smartlogic-card',
        body: `<div class="kv-list" data-role="sl" id="slList"></div>`,
        foot: 'Shadow mode by default: the engine records decisions and never issues commands unless operator-enabled.',
      }));
      slGrid.appendChild(card({
        eyebrow: 'DECISION HISTORY', title: 'Persisted decisions',
        testid: 'decision-history-card',
        sub: 'From smart_logic_decisions via GET /api/decisions — newest first, server-side pagination. Expand a row for gate outcome and evidence.',
        body: `<div data-role="decisions"></div><div data-role="decpager"></div>`,
      }));
      root.appendChild(slGrid);

      /* small live fan visual beside the pipeline stages */
      branchFan = createFanVisual({ size: 116, testid: 'branch-fan-visual' });
      const fanWrap = el('<div class="fan-visual-row" style="margin-top:14px"></div>');
      const fanCell = el('<div class="fan-visual-cell"></div>');
      fanCell.appendChild(branchFan.root);
      fanWrap.appendChild(fanCell);
      fanCard.querySelector('#fanSlot').appendChild(fanWrap);

      /* climate chart */
      climateChart = createLineChart(chartCardEl.querySelector('#branchClimateChart'), [], [
        { label: 'Temperature (°C)', data: [], color: TEMP_COLOR, unit: '°C' },
        { label: 'Humidity (% RH)', data: [], color: HUMIDITY_COLOR, unit: '% RH' },
      ], { yTitle: '' });

      this._tiles = { tempTile, humTile, currentTile, powerTile, mqTile, occTile, stages, fanCard };
      this._tiles.intelBody = intelBodyEl;
      this.update(snap);
    },

    renderTabs(tabsWrap) {
      tabsWrap.innerHTML = '';
      tabsWrap.appendChild(shopTabs(shopId, (sid) => {
        shopId = sid;
        if (ctxRef) ctxRef.navigate(`#/shop/${sid}`);
      }));
    },

    update(snap) {
      if (!rootEl || !snap) return;
      const s = snap.shops[shopId];
      if (!s) return;
      const t = this._tiles;
      if (!t) return;
      const r = s.reading;
      const hist = s.history || [];

      /* climate tiles */
      setMetric(t.tempTile, r ? r.temperatureC : null, {
        unit: '°C',
        footText: r && r.ts ? `reading ts ${fmtClock(r.ts)} · received ${fmtClock(r.receivedAt)} (${fmtAge(s.readingAgeSeconds)})` : 'No reading yet',
      });
      setMetric(t.humTile, r ? r.humidityPct : null, {
        unit: '% RH',
        footText: r && r.humidityPct && !r.humidityPct.valid ? 'Field absent in this reading — displayed as unavailable' : 'DHT11 relative humidity',
      });

      /* climate history chart */
      const labels = hist.map((h) => fmtClock(h.receivedAt || h.ts));
      updateLineChart(climateChart, labels, [
        { label: 'Temperature (°C)', data: hist.map((h) => (h.temperatureC && h.temperatureC.valid ? h.temperatureC.v : null)), color: TEMP_COLOR, unit: '°C' },
        { label: 'Humidity (% RH)', data: hist.map((h) => (h.humidityPct && h.humidityPct.valid ? h.humidityPct.v : null)), color: HUMIDITY_COLOR, unit: '% RH' },
      ]);
      const empty = rootEl.querySelector('#branchClimateEmpty');
      if (empty) {
        const hasData = hist.length >= 2 && hist.some((h) => (h.temperatureC && h.temperatureC.valid) || (h.humidityPct && h.humidityPct.valid));
        empty.hidden = hasData;
      }

      /* electrical */
      setMetric(t.currentTile, r ? r.currentA : null, {
        unit: 'A',
        invalidText: 'Invalid reading',
        footText: r && r.currentA && !r.currentA.valid ? 'Value fails validity handling — never zero-converted' : 'ACS712-20A · plausible range ±21.0 A',
      });
      const powerMeasure = r && r.currentA && r.currentA.valid ? r.powerW : { v: null, valid: false };
      setMetric(t.powerTile, powerMeasure, {
        unit: 'W',
        footText: r && r.currentA && !r.currentA.valid ? 'Withheld: invalid current measurement' : 'Derived on the node bus (5.0 V), engine-verified',
      });

      /* air quality */
      const mqVal = t.mqTile.querySelector('[data-role="value"]');
      const mqFoot = t.mqTile.querySelector('[data-role="foot"]');
      if (shopId !== 1) {
        mqVal.textContent = 'NOT INSTALLED';
        mqVal.className = 'metric-value dim';
        mqFoot.textContent = 'MQ-135 is installed in Shop 1 only — Shops 2 and 3 have no MQ-135 hardware.';
      } else if (r && r.mq135 && r.mq135.state === 'OK') {
        mqVal.textContent = fmtInt(r.mq135.v);
        mqVal.className = 'metric-value';
        mqFoot.textContent = 'Raw ADC count (0–4095) · uncalibrated · no PPM inferred';
      } else {
        mqVal.textContent = 'No data';
        mqVal.className = 'metric-value dim';
        mqFoot.textContent = 'Waiting for a Shop 1 reading containing mq135_raw_adc.';
      }

      /* occupancy */
      setMetric(t.occTile, r && r.customers !== null && r.customers !== undefined ? { v: r.customers, valid: true } : null, {
        unit: 'people', digits: 0,
        footText: 'Current occupancy from the IR entry/exit pair',
      });
      const counters = rootEl.querySelector('[data-role="counters"]');
      if (counters) {
        const hasCounters = r && (r.peopleInTotal !== null || r.peopleOutTotal !== null);
        counters.innerHTML = hasCounters ? `
          <div class="kv-row"><span class="k">Cumulative entries (people_in_total)</span><span class="v">${fmtInt(r.peopleInTotal)}</span></div>
          <div class="kv-row"><span class="k">Cumulative exits (people_out_total)</span><span class="v">${fmtInt(r.peopleOutTotal)}</span></div>
          <div class="kv-row"><span class="k">Counter nature</span><span class="v plain" style="color:var(--warn)">cumulative totals — not current occupancy</span></div>
        ` : `
          <div class="kv-row"><span class="k">Cumulative entry/exit counters</span><span class="v plain" style="color:var(--text-faint)">not provided by this source</span></div>`;
        if (state.mode === 'DEMO' && hasCounters) {
          counters.appendChild(el('<div style="padding-top:8px"></div>')).appendChild(simBadge('Cumulative counters are simulated in DEMO MODE'));
        }
      }

      /* intelligence summary (compact, selected shop only) */
      renderIntelSummary(this, s);

      /* fan pipeline */
      const fan = s.fan;
      const fanSlot = rootEl.querySelector('#fanSlot');
      if (fan.integrationPending) {
        fanSlot.innerHTML = '';
        fanSlot.appendChild(pendingBox('Pending integration',
          'The recommended/requested/confirmed stages will appear here once the fan-command lifecycle is connected for this shop.'));
        branchFan = null;
      } else {
        const stagesEl = t.stages;
        if (!fanSlot.contains(stagesEl)) fanSlot.insertBefore(stagesEl, fanSlot.firstChild);
        setFanStage(stagesEl.children[0], fan.recommendedLevel,
          fan.recommendedReason || (fan.recommendedLevel === null ? 'no engine recommendation yet' : FAN_WORDS[fan.recommendedLevel]),
          null);
        setFanStage(stagesEl.children[1], fan.requestedLevel ?? fan.last_requested_fan_level ?? null,
          fan.requestedLevel != null ? FAN_WORDS[fan.requestedLevel] : 'no command sent',
          fan.requestedAt ?? fan.last_requested_at ?? null);
        setFanStage(stagesEl.children[2], fan.confirmedLevel ?? fan.last_confirmed_fan_level ?? null,
          fan.confirmedLevel != null ? FAN_WORDS[fan.confirmedLevel] : 'no confirmation',
          fan.confirmedAt ?? fan.last_confirmed_at ?? null);
        if (state.mode === 'DEMO') {
          const recLabel = stagesEl.children[0].querySelector('.stage-label');
          if (!recLabel.querySelector('.badge.sim')) {
            recLabel.appendChild(simBadge('Simulated recommendation'));
          }
        }
        if (branchFan) updateBranchFan(s, fan);
      }

      /* smart logic summary */
      const sl = rootEl.querySelector('#slList');
      const slVM = s.smartLogic;
      if (slVM.integrationPending) {
        sl.innerHTML = '';
        sl.appendChild(pendingBox('Integration pending',
          'This placeholder shows where Smart Logic outputs will appear once the engine is connected for this shop.'));
        return;
      }
      const d = slVM.latestDecision && slVM.latestDecision.decision ? slVM.latestDecision.decision : null;
      const rows = [
        ['Supervisor state', slVM.supervisorState ?? '—'],
        ['Sensor health', slVM.health ? Object.entries(slVM.health).map(([k, v]) => healthChip(k, v)).join(' ') : '—'],
        ['Engine-commanded fan', slVM.commandedFan === null || slVM.commandedFan === undefined ? 'none (shadow mode)' : `${slVM.commandedFan} · ${FAN_WORDS[slVM.commandedFan]}`],
        ['EWMA temperature', slVM.ewmaT === null ? '—' : `${fmtVal(slVM.ewmaT, 2)} °C`],
        ['Energy integrated (engine)', slVM.eUsedWh === null ? '—' : `${fmtVal(slVM.eUsedWh, 3)} Wh`],
        ['Latest decision', d ? `tick ${slVM.latestDecision.id ?? '—'} · activity ${escapeHtml(String(d.activity_state ?? '—'))}` : 'no decisions stored yet'],
      ];
      if (d) {
        rows.push(['Decision comfort', d.comfort ? `${fmtVal(d.comfort.temperature_c, 1)} °C · ${fmtVal(d.comfort.humidity_pct, 0)} % RH` : '—']);
        rows.push(['Decision power', d.power ? `${fmtVal(d.power.current_a, 2)} A · ${fmtVal(d.power.power_w, 2)} W` : '—']);
        rows.push(['Decision air validity', d.air ? escapeHtml(String(d.air.validity ?? '—')) : '—']);
      }
      sl.innerHTML = rows.map(([k, v]) => `<div class="kv-row"><span class="k">${escapeHtml(k)}</span><span class="v">${v}</span></div>`).join('');
      if (state.mode === 'DEMO') {
        sl.appendChild(el('<div style="padding-top:8px"></div>')).appendChild(simBadge('Smart Logic outputs are simulated in DEMO MODE'));
      }

      /* decision history (REAL only — DEMO never fabricates engine records) */
      if (state.mode === 'REAL') {
        this.renderDecisions();
      } else {
        const slot = rootEl.querySelector('[data-role="decisions"]');
        const pagerSlot = rootEl.querySelector('[data-role="decpager"]');
        if (slot) {
          slot.innerHTML = '';
          slot.appendChild(emptyState('Decision history is a REAL-mode view',
            'DEMO MODE never fabricates engine decisions.', 'layers'));
        }
        if (pagerSlot) pagerSlot.innerHTML = '';
      }
    },

    async renderDecisions() {
      if (!rootEl) return;
      const slot = rootEl.querySelector('[data-role="decisions"]');
      const pagerSlot = rootEl.querySelector('[data-role="decpager"]');
      if (!slot) return;
      try {
        /* request one extra row to detect "has more" (no total in the API) */
        const res = await realApi.listDecisions({
          shopId, limit: DEC_PAGE + 1, offset: decOffset,
        });
        if (!rootEl) return;
        const all = res.decisions || [];
        const hasMore = all.length > DEC_PAGE;
        const ds = all.slice(0, DEC_PAGE);
        if (!ds.length) {
          slot.innerHTML = '';
          slot.appendChild(emptyState('No decisions stored for this shop yet',
            'The engine persists a decision record when it processes telemetry.', 'layers'));
          if (pagerSlot) pagerSlot.innerHTML = '';
          return;
        }
        slot.innerHTML = '';
        for (const d of ds) {
          slot.appendChild(decisionRow(d));
        }
        if (pagerSlot) {
          pagerSlot.innerHTML = '';
          /* total is a lower-bound estimate when more pages exist (+1 hint);
             the /api/decisions contract returns limit/offset but no total. */
          pagerSlot.appendChild(pager({
            offset: decOffset, limit: DEC_PAGE,
            total: decOffset + ds.length + (hasMore ? 1 : 0),
            onPage: (next) => { decOffset = Math.max(0, next); this.renderDecisions(); },
          }));
        }
      } catch (err) {
        slot.innerHTML = '';
        slot.appendChild(emptyState('Could not load decision history',
          `The backend returned an error: ${escapeHtml(err.message)}`, 'alert'));
      }
    },

    updateFeedState() { /* feed status lives on the Health page */ },

    destroy() {
      destroyChart(climateChart);
      climateChart = null;
      rootEl = null; ctxRef = null; branchFan = null; intelBodyEl = null;
      this._tiles = null;
    },
  };
}

/* Evidence-hierarchy fan binding (mirrors devices.js, compact form). */
function updateBranchFan(s, fan) {
  if (state.mode === 'DEMO') {
    const lvl = fan.confirmedLevel ?? fan.requestedLevel ?? null;
    branchFan.set(lvl, {
      source: lvl === null ? '' : 'SIMULATED', note: 'simulated lifecycle',
    });
    return;
  }
  const nodeReported = s.reading && s.reading.fanLevel !== null && s.reading.fanLevel !== undefined
    ? s.reading.fanLevel : null;
  const confirmed = fan.last_confirmed_fan_level ?? fan.confirmedLevel ?? null;
  if (nodeReported !== null) {
    branchFan.set(nodeReported, { source: 'NODE REPORTED', note: 'telemetry fan_level' });
  } else if (confirmed !== null && confirmed !== undefined) {
    branchFan.set(confirmed, { source: 'EXECUTED (RESULT)', note: 'last EXECUTED result' });
  } else {
    branchFan.set(null, { source: '', note: 'no node-side evidence yet' });
  }
}

function decisionRow(d) {
  const dec = d.decision || {};
  const fc = dec.feasible_command || {};
  const level = dec.desired_action && dec.desired_action.fan_level !== undefined
    ? dec.desired_action.fan_level : null;
  const action = fc.action || (dec.rejected ? 'REJECTED' : '—');
  const reason = fc.block_reason || fc.reason || '';
  const top = dec.alert_top && dec.alert_top.rule_id ? dec.alert_top : null;
  const blocked = typeof action === 'string' && action.startsWith('BLOCKED');
  const row = el(`
    <div class="alert-row" data-testid="decision-row" style="align-items:flex-start">
      <div class="alert-main">
        <div class="alert-title">
          <span class="mono" style="font-size:11.5px;color:var(--text-mid)">#${escapeHtml(String(d.id))}</span>
          <span data-slot="time"></span>
          <span data-slot="sup"></span>
          <span data-slot="mode"></span>
          <span data-slot="action"></span>
        </div>
        <p class="alert-msg">Recommended fan level: <b>${level === null ? '—' : `${escapeHtml(String(level))} · ${escapeHtml(FAN_WORDS[level] || '')}`}</b> — gate outcome <b>${escapeHtml(String(action))}</b></p>
        ${reason ? `<p class="decision-reason"><b>Reason:</b> ${escapeHtml(String(reason))}</p>` : ''}
        ${top ? `<p class="decision-reason"><b>Top alert:</b> ${escapeHtml(String(top.rule_id))} · ${escapeHtml(String(top.severity || ''))}</p>` : ''}
        <div class="alert-actions-slot" data-role="detailSlot"></div>
      </div>
    </div>`);
  row.querySelector('[data-slot="time"]').appendChild(badge(fmtDateTime(Math.round(d.tick_ts)), 'neutral'));
  row.querySelector('[data-slot="sup"]').appendChild(badge(String(dec.supervisor_state || '—'), 'info'));
  row.querySelector('[data-slot="mode"]').appendChild(badge(String(dec.mode || '—'), 'neutral'));
  row.querySelector('[data-slot="action"]').appendChild(badge(String(action), blocked ? 'crit' : 'ok'));

  const detailSlot = row.querySelector('[data-role="detailSlot"]');
  const toggle = el('<button class="detail-toggle" type="button">Show details ▾</button>');
  let open = false;
  toggle.addEventListener('click', () => {
    open = !open;
    toggle.textContent = open ? 'Hide details ▴' : 'Show details ▾';
    detailSlot.querySelectorAll('.evidence-panel').forEach((n) => n.remove());
    if (!open) return;
    const detail = {
      activity_state: dec.activity_state ?? null,
      sensor_health: dec.sensor_health ?? null,
      desired_action: dec.desired_action ?? null,
      feasible_command: dec.feasible_command ?? null,
      command_verification: dec.command_verification ?? null,
      energy: dec.energy ?? null,
      constraints: dec.constraints ?? [],
      trace: dec.trace ?? [],
    };
    detailSlot.appendChild(el(`
      <div class="evidence-panel" data-testid="decision-evidence">
        <pre class="evidence-json">${escapeHtml(JSON.stringify(detail, null, 2))}</pre>
      </div>`));
  });
  detailSlot.appendChild(toggle);
  return row;
}

/* =========================================================================
   Compact intelligence summary (selected shop ONLY):
   occupancy + traffic + active peak + trend from Occupancy Intelligence,
   plus the latest temperature and the matched fan rule / recommendation /
   PWM from Automatic Fan Logic. REAL data comes from the additive backend
   responses embedded in the snapshot; DEMO values are the browser-local
   simulated mirrors and are labelled. Never shows another shop's state.
   ========================================================================= */
function renderIntelSummary(pageObj, s) {
  const slot = intelBodyEl || (pageObj && pageObj._tiles && pageObj._tiles.intelBody);
  if (!slot) return;
  const occ = s.occupancy || null;
  const fl = s.fanLogic || null;
  const r = s.reading;
  const sim = state.mode === 'DEMO';

  const tempTxt = r && r.temperatureC && r.temperatureC.valid
    ? `${fmtVal(r.temperatureC.v, 2)} °C` : '—';
  const occTxt = occ && occ.available
    ? `${occ.current === null ? '—' : occ.current} people`
    : '—';
  const trafficTxt = occ && occ.available ? occ.trafficStatus : 'UNAVAILABLE';
  const peakTxt = occ && occ.peak && occ.peak.active
    ? `ACTIVE since ${fmtClock(occ.peak.startedAt)} · max ${occ.peak.maxOccupancy ?? '—'}`
    : 'none';
  const trendTxt = occ && occ.trend && occ.trend.reliable
    ? `${occ.trend.direction} (${fmtVal(occ.trend.slopePerMinute, 2)}/min)`
    : 'UNAVAILABLE';

  let fanTxt;
  if (fl && fl.available && fl.decisionStatus === 'VALID') {
    fanTxt = `${fl.matchedRule} → level ${fl.recommendedLevel} · PWM ${fl.recommendedPwm}`;
  } else if (fl && fl.available) {
    fanTxt = `${fl.decisionStatus}: ${fl.unavailableReason || 'inputs unavailable'}`;
  } else {
    fanTxt = 'no decision yet';
  }

  /* OrMax shadow + Module 3 electrical lines (additive 2026-12-04) */
  const om = s.ormax || null;
  const pw = s.power || null;
  let ormaxTxt;
  if (om && om.available && om.predictionStatus === 'VALID') {
    const word = { 0: 'OFF', 1: 'MEDIUM', 2: 'HIGH' }[om.ormaxLevel] ?? '—';
    ormaxTxt = `${word} (level ${om.ormaxLevel}) · ${om.agreement === 'AGREE' ? 'agrees with baseline' : om.agreement === 'MISMATCH' ? 'MISMATCH vs baseline (known precision boundary)' : om.agreement || '—'} · shadow only, not a command`;
  } else if (om && om.available) {
    ormaxTxt = `${om.predictionStatus}: ${om.unavailableReason || 'no prediction'}`;
  } else {
    ormaxTxt = 'no OrMax evaluation yet (shadow engine)';
  }
  let elecTxt;
  if (pw && pw.available) {
    const cal = (pw.calibration || []);
    const calOk = cal.filter((c) => c.status === 'CALIBRATED').length;
    elecTxt = `fan ${pw.hardware ? pw.hardware.fan_type : '—'} · calibrated levels ${calOk}/${cal.length || 3} · energy today ${pw.measuredWh === null || pw.measuredWh === undefined ? '—' : `${fmtVal(pw.measuredWh, 4)} Wh`}`;
  } else {
    elecTxt = 'no hardware-aware electrical data yet (Module 3)';
  }

  const rows = [
    ['Current occupancy', occTxt],
    ['Traffic status', trafficTxt],
    ['Active peak', peakTxt],
    ['Traffic trend', trendTxt],
    ['Latest temperature', tempTxt],
    ['Matched fan rule', fanTxt],
    ['Recommended level / PWM',
      fl && fl.available && fl.decisionStatus === 'VALID'
        ? `${fl.recommendedLevel ?? '—'} / ${fl.recommendedPwm ?? '—'} (placeholder, not hardware-verified)`
        : '— (no recommendation)'],
    ['OrMax shadow inference', ormaxTxt],
    ['Electrical profile (Module 3)', elecTxt],
    ['Data source', sim
      ? 'SIMULATED (browser-local DEMO MODE — no backend calls)'
      : 'REAL — backend Occupancy Intelligence + Fan Logic + OrMax Shadow + Module 3'],
  ];
  slot.innerHTML = rows.map(([k, v]) =>
    `<div class="kv-row"><span class="k">${escapeHtml(String(k))}</span><span class="v plain">${escapeHtml(String(v))}</span></div>`).join('');
  if (sim) {
    slot.appendChild(el('<div style="padding-top:8px"></div>'))
      .appendChild(simBadge('Intelligence values are simulated in DEMO MODE'));
  }
}
