/* pages/devices.js — Page 5: Devices & Fan Control (Industrial Graphite redesign).
   Three distinct fan-level sources, each with its own visual:
     1. Smart Logic RECOMMENDATION (preview only — labelled, never "moving")
     2. REQUESTED level (real command lifecycle: PENDING → DISPATCHED → …)
     3. NODE-REPORTED level (telemetry fan_level / EXECUTED result evidence)
   The manual command form is an explicit three-option level selector (0–2)
   that shows which level is node-confirmed and which is requested; the send
   button stays locked while a command is in flight (existing API rule).
   The latest command renders as a lifecycle timeline — ACCEPTED is always
   marked informational (radio ack ≠ execution). The firmware contract is
   levels 0..2 ONLY (0=OFF, 1=MEDIUM, 2=HIGH; PWM placeholders 0/675/1023);
   level 3 does not exist and is never offered. RPM does not exist in this
   system. REAL mode sends commands through the existing control API; DEMO
   MODE stays browser-local. */

import {
  escapeHtml, fmtVal, fmtDateTime, fmtAge, state, toast, FAN_WORDS,
} from '../core.js';
import {
  el, pageHead, sectionTitle, card, badge, statusBadge, simBadge, shopChip,
  fanStages, setFanStage, pendingBox, emptyState, dataTable, emptyRowSpan,
  shopTabs, levelSelect, paintLevelSelect, timeline, provBadge,
} from '../components.js';
import { realApi } from '../api.js';
import { createFanVisual, createRecommendationPreview } from '../fanVisual.js';

let rootEl = null;
let shopId = 1;
let ctxRef = null;
let realFan = null;      // bound to the strongest node-side evidence
let recFan = null;       // recommendation preview (own explicit label)
let lastSnap = null;
let desiredLevel = null; // desired level chosen in the level selector
let levelWrap = null;
let fanLogicEls = {};    // Automatic Fan Logic card slots
let fanLogicHistoryRows = null;
let ormaxEls = {};       // OrMax shadow card slots (additive 2026-12-04)

export function createDevicesPage(initialShop) {
  shopId = initialShop || 1;
  desiredLevel = null;
  return {
    render(root, snap, ctx) {
      rootEl = root; ctxRef = ctx; lastSnap = snap;
      root.innerHTML = '';

      root.appendChild(pageHead(
        'Devices & Fan Control',
        'Shop node status and the complete fan-control pipeline: what Automatic Fan Logic recommends, what was requested, and what the node reported. Fan level 0–2 is a software level (0=OFF, 1=MEDIUM, 2=HIGH) — RPM is not measured and is never shown.',
      ));

      root.appendChild(el('<div class="section" data-role="tabs"></div>'));
      renderTabs(root.querySelector('[data-role="tabs"]'));

      /* fan visualization row (spans full width) */
      root.appendChild(card({
        eyebrow: 'FAN VISUALIZATION', title: 'Live fan state & recommendation preview',
        testid: 'fan-visual-card',
        body: `
          <div class="fan-visual-row">
            <div class="fan-visual-cell">
              <div class="cell-title">Real state (node-side evidence)</div>
              <div data-role="fanRealSlot"></div>
            </div>
            <div class="fan-visual-cell">
              <div class="cell-title">Smart Logic recommendation (preview)</div>
              <div data-role="fanRecSlot"></div>
            </div>
          </div>`,
        foot: 'Animation speed illustrates the software level — it is not a measured RPM. A pending or merely radio-accepted command never moves the "real state" visual.',
      }));

      /* ================== AUTOMATIC FAN LOGIC (Module B, gated command path) ========= */
      root.appendChild(buildFanLogicCard());

      /* ============ ORMAX SHADOW ENGINE (staged adoption, additive) ======= */
      root.appendChild(buildOrmaxCard());

      /* device / node status */
      root.appendChild(sectionTitle('Device status'));
      const nodeCard = card({
        eyebrow: 'NODE & GATEWAY', title: 'Shop node status', testid: 'device-status-card',
        body: `<div class="kv-list" data-role="device"></div>`,
        foot: 'Radio-level diagnostics (RSSI, packet delivery, latency) are not available from the current API — they will not be fabricated here.',
      });
      root.appendChild(nodeCard);

      /* fan pipeline */
      root.appendChild(sectionTitle('Fan control'));
      const grid = el('<div class="grid grid-2 section" style="margin-bottom:16px"></div>');
      grid.appendChild(card({
        eyebrow: 'THREE-STAGE PIPELINE', title: 'Recommended → requested → confirmed', testid: 'fan-pipeline-card',
        body: `<div data-role="fanstages"></div><div class="kv-list" data-role="gates" style="margin-top:12px"></div>`,
        foot: 'Each stage is shown only when its data source exists. In shadow mode the engine recommends but never commands.',
      }));

      /* control workflow */
      const controlCard = card({
        eyebrow: 'MANUAL COMMAND', title: 'Set desired fan level', testid: 'fan-control-card',
        actions: '<span class="badge neutral" data-role="controlTag">LIVE</span>',
        body: `
          <div data-role="controlbody"></div>
          <div data-role="levelSelect" style="margin-top:14px"></div>
          <div class="row" style="margin-top:14px;gap:12px">
            <button class="primary-button" type="button" data-role="sendBtn" disabled>Send command</button>
            <p class="card-sub" data-role="feedback" style="margin:0;flex:1;min-width:200px" role="status" aria-live="polite">Select a level, then send. No command sent from this session yet.</p>
          </div>`,
        foot: 'A command is only "confirmed" after the node result reaches the backend. Pending commands block new ones (existing API rule).',
      });
      grid.appendChild(controlCard);

      /* command history */
      grid.appendChild(card({
        eyebrow: 'COMMAND ACTIVITY', title: 'Recent fan commands', testid: 'fan-commands-card',
        body: `<div data-role="commands"></div><div data-role="lastTimeline"></div>`,
        sub: 'Lifecycle: PENDING → DISPATCHED → (ACCEPTED, informational) → EXECUTED / FAILED / TIMEOUT.',
      }));
      root.appendChild(grid);

      root.querySelector('[data-role="fanstages"]').appendChild(fanStages());

      realFan = createFanVisual({ size: 158, testid: 'fan-visual-real' });
      recFan = createRecommendationPreview({ size: 120, testid: 'fan-visual-recommendation' });
      root.querySelector('[data-role="fanRealSlot"]').appendChild(realFan.root);
      root.querySelector('[data-role="fanRecSlot"]').appendChild(recFan.root);

      levelWrap = levelSelect({
        onPick: (lv) => {
          desiredLevel = lv;
          paintLevelSelect(levelWrap, currentMarks());
          updateSendButton();
        },
      });
      controlCard.querySelector('[data-role="levelSelect"]').appendChild(levelWrap);
      controlCard.querySelector('[data-role="sendBtn"]').addEventListener('click', submitCommand);

      this.update(snap);
    },

    update(snap) {
      if (!rootEl || !snap) return;
      lastSnap = snap;
      const s = snap.shops[shopId];
      if (!s) return;
      const fan = s.fan;

      /* device status card */
      const dev = rootEl.querySelector('[data-role="device"]');
      const lastStatus = s.lastNodeStatus;
      dev.innerHTML = `
        <div class="kv-row"><span class="k">Shop node</span><span class="v plain">Shop ${shopId} WSN node (1 node per shop)</span></div>
        <div class="kv-row"><span class="k">Node status (reported)</span><span class="v">${s.nodeOnline === false ? 'OFFLINE' : s.nodeOnline === true ? 'ONLINE' : 'UNKNOWN'}</span></div>
        <div class="kv-row"><span class="k">Last status transition</span><span class="v">${lastStatus ? `${escapeHtml(lastStatus.status)} at ${escapeHtml(fmtDateTime(lastStatus.event_at))}` : 'no transitions stored'}</span></div>
        <div class="kv-row"><span class="k">Latest reading received</span><span class="v">${s.reading ? escapeHtml(fmtDateTime(s.reading.receivedAt)) : '—'}</span></div>
        <div class="kv-row"><span class="k">Data freshness</span><span class="v">${s.dataState}${s.readingAgeSeconds !== null ? ` · ${fmtAge(s.readingAgeSeconds)}` : ''}</span></div>
        <div class="kv-row"><span class="k">Radio diagnostics</span><span class="v plain" style="color:var(--text-faint)">not provided by current API (not fabricated)</span></div>`;

      /* Automatic Fan Logic (independent of the snapshot fetch loop for
         history; the live decision comes embedded in the snapshot) */
      renderFanLogicCard(s);

      /* OrMax Shadow Engine card (additive 2026-12-04) */
      renderOrmaxCard(s, snap);

      /* 3D fan visuals */
      updateFanVisuals(s, fan);

      /* fan stages + gate explanation */
      const stages = rootEl.querySelector('[data-role="fanstages"] .fan-level-row');
      if (fan.integrationPending) {
        stages.innerHTML = '';
        stages.appendChild(pendingBox('Pending integration',
          'The recommended/requested/confirmed stages will activate when the fan-command lifecycle is connected for this shop.'));
      } else {
        setFanStage(stages.children[0], fan.recommendedLevel,
          fan.recommendedReason || (fan.recommendedLevel === null ? 'no engine recommendation yet' : FAN_WORDS[fan.recommendedLevel]), null);
        setFanStage(stages.children[1], fan.requestedLevel ?? fan.last_requested_fan_level ?? null,
          (fan.requestedLevel ?? fan.last_requested_fan_level) != null ? FAN_WORDS[(fan.requestedLevel ?? fan.last_requested_fan_level)] : 'no command sent',
          fan.requestedAt ?? fan.last_requested_at ?? null);
        setFanStage(stages.children[2], fan.confirmedLevel ?? fan.last_confirmed_fan_level ?? null,
          (fan.confirmedLevel ?? fan.last_confirmed_fan_level) != null ? FAN_WORDS[(fan.confirmedLevel ?? fan.last_confirmed_fan_level)] : 'no confirmation',
          fan.confirmedAt ?? fan.last_confirmed_at ?? null);
      }

      /* Module-B command mode + hardware-readiness gate */
      const gates = rootEl.querySelector('[data-role="gates"]');
      const moduleMode = s.fanLogic && s.fanLogic.executionMode;
      const gateRows = [
        ['Module B dispatch mode', escapeHtml(String(moduleMode || 'not yet recorded'))],
        ['Legacy Supervisor path', 'recommendation-only while Module B is selected as the command authority'],
      ];
      const d = s.smartLogic.latestDecision && s.smartLogic.latestDecision.decision;
      if (d && Array.isArray(d.constraints) && d.constraints.length) {
        const c = d.constraints[d.constraints.length - 1];
        gateRows.push(['Legacy Supervisor diagnostic', `<span style="color:var(--warn)">${escapeHtml(String(c.gate || '—'))}</span> — ${escapeHtml(String(c.reason || ''))}`]);
      }
      gateRows.push(['Hardware verification', 'Module B real dispatch requires WSN_FANLOGIC_MODE=auto_command AND WSN_SM_FAN_VERIFIED=1 after physically checking fan supply, driver, GPIO/PWM levels and ESP-NOW command/result round-trip.']);
      gates.innerHTML = gateRows.map(([k, v]) => `<div class="kv-row"><span class="k">${escapeHtml(k)}</span><span class="v plain">${v}</span></div>`).join('');

      /* control card */
      const tag = rootEl.querySelector('[data-role="controlTag"]');
      const body = rootEl.querySelector('[data-role="controlbody"]');
      const feedback = rootEl.querySelector('[data-role="feedback"]');
      if (state.mode === 'DEMO') {
        tag.innerHTML = ''; tag.appendChild(simBadge('SIMULATED — no hardware command'));
        body.innerHTML = `<div class="pending-box"><b>Simulated control lifecycle.</b> Commands advance PENDING → DISPATCHED → EXECUTED/FAILED locally every few seconds. Nothing is sent to the gateway, the backend or the node.</div>`;
      } else {
        tag.textContent = 'LIVE';
        body.innerHTML = `<p class="card-sub" style="margin:0">Commands go through the existing control API (POST /api/control/commands). The fan stage display updates only from confirmed backend state.</p>`;
      }
      paintLevelSelect(levelWrap, currentMarks());
      updateSendButton(feedback);

      /* command history table + latest command timeline */
      renderCommands(snap);
    },

    updateFeedState() { /* feed status lives on the Health page */ },

    destroy() {
      rootEl = null; ctxRef = null; realFan = null; recFan = null; lastSnap = null;
      levelWrap = null; desiredLevel = null;
    },
  };
}

/* ----------------------------- level selector ------------------------------ */
function nodeReportedLevel(s) {
  return s && s.reading && s.reading.fanLevel !== null && s.reading.fanLevel !== undefined
    ? s.reading.fanLevel : null;
}

function currentMarks() {
  const s = lastSnap && lastSnap.shops[shopId];
  const fan = s ? s.fan : {};
  return {
    current: nodeReportedLevel(s) ?? fan.last_confirmed_fan_level ?? fan.confirmedLevel ?? null,
    requested: fan.last_requested_fan_level ?? fan.requestedLevel ?? null,
    desired: desiredLevel,
  };
}

function updateSendButton(feedback) {
  const btn = rootEl && rootEl.querySelector('[data-role="sendBtn"]');
  if (!btn) return;
  const fb = feedback || rootEl.querySelector('[data-role="feedback"]');
  const hasPending = lastSnap && (lastSnap.commands || []).some((c) => c.shop_id === shopId
    && ['PENDING', 'DISPATCHED', 'ACCEPTED'].includes(c.status));
  if (hasPending) {
    btn.disabled = true;
    if (fb && !fb.dataset.baseNote) fb.textContent = 'A command for this shop is still in flight — wait for its result before sending another.';
    return;
  }
  btn.disabled = desiredLevel === null;
  if (fb && !fb.dataset.baseNote) {
    fb.textContent = desiredLevel === null
      ? 'Select a level, then send. No command sent from this session yet.'
      : `Desired level: ${desiredLevel} · ${FAN_WORDS[desiredLevel]}. Awaiting your confirmation — nothing is sent automatically.`;
  }
}

/* ------------------------------ command submit ----------------------------- */
async function submitCommand() {
  if (desiredLevel === null) return;
  const feedback = rootEl.querySelector('[data-role="feedback"]');
  const sendBtn = rootEl.querySelector('[data-role="sendBtn"]');
  sendBtn.disabled = true;
  try {
    if (state.mode === 'DEMO') {
      const { simulation } = await import('../simulation.js');
      const cmd = simulation.requestFanLevel(shopId, desiredLevel);
      feedback.dataset.baseNote = '1';
      feedback.innerHTML = `Simulated command <span class="mono">${escapeHtml(cmd.command_id)}</span> created — lifecycle advances locally. <strong>No hardware command was sent.</strong>`;
      toast(`Simulated fan command for Shop ${shopId}: level ${desiredLevel}`, 'warn');
    } else {
      const res = await realApi.sendFanCommand(shopId, desiredLevel);
      feedback.dataset.baseNote = '1';
      feedback.innerHTML = `Command <span class="mono">${escapeHtml(res.command_id)}</span> created (PENDING). Waiting for gateway dispatch and node confirmation.`;
      toast(`Command ${res.command_id} created for Shop ${shopId}`, 'ok');
    }
  } catch (err) {
    feedback.textContent = `Command failed: ${err.message}`;
    toast(`Command failed: ${err.message}`, 'err');
  } finally {
    /* Re-enable ONLY when no incompatible command is still in flight.
       A just-created command (PENDING/DISPATCHED/ACCEPTED) must keep the
       button disabled until its result arrives (prevent repeated or
       conflicting submissions). update() maintains this too. */
    const snap = lastSnap;
    const stillPending = snap && (snap.commands || []).some((c) => c.shop_id === shopId
      && ['PENDING', 'DISPATCHED', 'ACCEPTED'].includes(c.status));
    sendBtn.disabled = stillPending;
  }
}

/* ------------------------------ command history ---------------------------- */
function renderCommands(snap) {
  const cmdSlot = rootEl.querySelector('[data-role="commands"]');
  const timelineSlot = rootEl.querySelector('[data-role="lastTimeline"]');
  const cmds = (snap.commands || []).filter((c) => c.shop_id === shopId).slice(0, 8);
  if (cmds.length === 0) {
    cmdSlot.innerHTML = '';
    cmdSlot.appendChild(emptyState('No commands recorded for this shop',
      state.mode === 'DEMO' ? 'Send a simulated command above to see the lifecycle.' : 'Send a command above, or let Smart Logic auto-dispatch when enabled.', 'fan'));
    if (timelineSlot) timelineSlot.innerHTML = '';
    return;
  }
  const rows = cmds.map((c) => `
    <tr data-testid="command-row">
      <td class="num">${escapeHtml(c.command_id)}${c.simulated ? ' <span class="badge sim">SIM</span>' : ''}</td>
      <td class="num">${c.fan_level} · ${escapeHtml(FAN_WORDS[c.fan_level] || '')}</td>
      <td>${statusBadgeHtml(c.status)}${c.applied_fan_level !== null && c.applied_fan_level !== undefined ? ` <span class="mini" style="color:var(--text-faint)">applied ${c.applied_fan_level}</span>` : ''}${c.status === 'ACCEPTED' ? ' <span class="mini" style="color:var(--text-faint)">radio ack — not execution</span>' : ''}</td>
      <td class="num">${escapeHtml(fmtDateTime(c.issued_at))}</td>
      <td class="num">${c.completed_at ? escapeHtml(fmtDateTime(c.completed_at)) : '—'}</td>
    </tr>`).join('');
  cmdSlot.innerHTML = '';
  cmdSlot.appendChild(dataTable(
    [{ label: 'Command' }, { label: 'Level' }, { label: 'Status' }, { label: 'Issued' }, { label: 'Completed' }],
    rows,
  ));

  /* lifecycle timeline for the newest command of this shop */
  if (timelineSlot) {
    timelineSlot.innerHTML = '';
    const latest = cmds[0];
    timelineSlot.appendChild(el('<div class="mini" style="color:var(--text-low);margin:14px 0 4px;font-weight:650">Latest command lifecycle</div>'));
    timelineSlot.appendChild(commandTimeline(latest));
  }
}

function commandTimeline(c) {
  const reached = (step) => {
    const order = ['PENDING', 'DISPATCHED', 'ACCEPTED', 'EXECUTED', 'FAILED', 'TIMEOUT'];
    const ci = order.indexOf(c.status);
    const si = order.indexOf(step);
    if (c.status === 'FAILED' || c.status === 'TIMEOUT') {
      // failed after dispatch: dispatch happened, terminal step is failed/current
      if (step === 'DISPATCHED') return true;
      if (step === c.status) return 'current';
      return false;
    }
    if (c.status === 'EXECUTED' && step === 'ACCEPTED') return true;  // informational node
    return si <= ci;
  };
  const terminal = c.status === 'FAILED' ? 'failed' : c.status === 'TIMEOUT' ? 'failed' : c.status === 'EXECUTED' ? 'done' : '';
  const rows = [
    { label: 'Command created (PENDING)', timeUnix: c.issued_at, state: 'done', detail: `level ${c.fan_level} · ${FAN_WORDS[c.fan_level] || ''}` },
    { label: 'Dispatched to gateway', timeUnix: null, state: reached('DISPATCHED') === true ? 'done' : reached('DISPATCHED'), detail: null },
    { label: 'Node radio acceptance (ACCEPTED — informational)', timeUnix: null, state: reached('ACCEPTED') === true ? 'done' : '', detail: 'radio ack is not execution' },
    c.status === 'FAILED' || c.status === 'TIMEOUT'
      ? { label: `Terminal: ${c.status}`, timeUnix: c.completed_at, state: 'failed', detail: c.error || 'no error detail provided by the API' }
      : { label: 'Executed — node result confirmed', timeUnix: c.completed_at, state: c.status === 'EXECUTED' ? 'done' : (c.status === 'PENDING' || c.status === 'DISPATCHED' || c.status === 'ACCEPTED' ? 'current' : ''), detail: c.applied_fan_level !== null && c.applied_fan_level !== undefined ? `applied level ${c.applied_fan_level}` : null },
  ];
  const wrap = timeline(rows);
  if (terminal === 'failed') wrap.classList.add('failed');
  return wrap;
}

function statusBadgeHtml(status) {
  const kind = { PENDING: 'warn', DISPATCHED: 'warn', ACCEPTED: 'info', EXECUTED: 'ok', FAILED: 'crit', TIMEOUT: 'crit' }[status] || 'neutral';
  return `<span class="badge ${kind}">${escapeHtml(status)}</span>`;
}

function renderTabs(tabsWrap) {
  tabsWrap.innerHTML = '';
  tabsWrap.appendChild(shopTabs(shopId, (sid) => {
    shopId = sid;
    desiredLevel = null;   // re-select per shop
    if (ctxRef) ctxRef.navigate(`#/devices?shop=${sid}`);
  }));
}

/* Bind the two visuals to real data with honest source labels. */
function updateFanVisuals(s, fan) {
  if (!realFan || !recFan) return;

  if (state.mode === 'DEMO') {
    if (fan.integrationPending) {
      realFan.set(null, { source: '', note: 'pending integration' });
      recFan.set(null, { source: '', note: 'pending integration' });
      return;
    }
    // DEMO: strongest local evidence = simulated confirmed/requested level.
    const demoLevel = fan.confirmedLevel ?? fan.requestedLevel ?? null;
    realFan.set(demoLevel, {
      source: demoLevel === null ? '' : 'SIMULATED',
      note: 'simulated lifecycle — no hardware',
    });
    recFan.set(fan.recommendedLevel, {
      source: fan.recommendedLevel === null ? '' : 'SIMULATED RECOMMENDATION',
      note: fan.recommendedReason || '',
    });
    return;
  }

  /* REAL mode — evidence hierarchy:
     1. node-reported telemetry fan_level (the node itself reports what it applies)
     2. EXECUTED result evidence (last_confirmed_fan_level)
     3. requested level (command created — NOT proof of motion) */
  const nodeReported = nodeReportedLevel(s);
  const confirmed = fan.last_confirmed_fan_level ?? fan.confirmedLevel ?? null;
  if (nodeReported !== null) {
    realFan.set(nodeReported, {
      source: 'NODE REPORTED',
      note: `telemetry fan_level · reading ${fmtClockShort(s.reading.receivedAt)}`,
    });
  } else if (confirmed !== null && confirmed !== undefined) {
    realFan.set(confirmed, {
      source: 'EXECUTED (RESULT)',
      note: 'last EXECUTED command result',
    });
  } else {
    const requested = fan.last_requested_fan_level ?? fan.requestedLevel ?? null;
    realFan.set(null, {
      source: requested !== null && requested !== undefined ? 'COMMAND PENDING' : '',
      note: requested !== null && requested !== undefined
        ? `level ${requested} requested — waiting for node evidence`
        : 'no node-side evidence yet',
    });
  }

  recFan.set(fan.recommendedLevel, {
    source: fan.recommendedLevel === null ? '' : 'RECOMMENDATION (PREVIEW)',
    note: fan.recommendedReason || 'no engine recommendation yet',
  });
}

function fmtClockShort(unix) {
  if (!unix) return '';
  const d = new Date(unix * 1000);
  return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}:${String(d.getSeconds()).padStart(2, '0')}`;
}


/* =========================================================================
   AUTOMATIC FAN LOGIC (Module B — Rule-Based)
   The authoritative recommendation comes exclusively from backend
   /api/fan-logic responses (REAL) or the browser-local simulated mirror
   (DEMO, clearly labelled). Real dispatch is environment-controlled and
   fail-closed until the owner verifies the physical fan/PWM path. Recommended
   level ≠ requested level ≠ node-reported/confirmed level.
   ========================================================================= */
/* ============ ORMAX SHADOW ENGINE CARD (staged adoption, additive) =========
   Displays the OrMax inference next to the authoritative rule-based baseline:
   level, PWM, probability distribution, agreement and the promotion gate.
   The card states in THREE places that an OrMax shadow prediction is NOT an
   active fan command and NOT the authoritative recommendation (until an
   owner-controlled promotion). Inputs are never rounded; mismatches (the
   documented precision-boundary behaviour) are shown, never hidden. */
const ORMAX_FAN_WORDS = { 0: 'OFF', 1: 'MEDIUM', 2: 'HIGH' };

function buildOrmaxCard() {
  const c = card({
    eyebrow: 'ORMAX SHADOW ENGINE — STAGED ADOPTION',
    title: 'OrMax inference vs rule-based baseline',
    testid: 'ormax-shadow-card',
    actions: '<span class="badge info" data-role="ormaxModeBadge">SHADOW — NOT A COMMAND</span>',
    body: `
      <div class="kv-list" data-role="ormaxInputs"></div>
      <div class="kv-list" style="margin-top:12px" data-role="ormaxDecision"></div>
      <div data-role="ormaxProbs" style="margin-top:12px"></div>
      <p class="card-sub" data-role="ormaxExplanation" style="margin-top:10px"></p>
      <p class="card-sub" data-role="ormaxStatus" style="margin-top:6px"></p>`,
    foot: 'OrMax is a separate inference path evaluated on the SAME validated inputs as the rule baseline (no other occupancy calculation). It never writes the command outbox, never enqueues commands and never executes hardware actions. Model thresholds are unmodified; inputs are never rounded; known precision-boundary disagreements stay visible.',
  });
  ormaxEls.inputs = c.querySelector('[data-role="ormaxInputs"]');
  ormaxEls.decision = c.querySelector('[data-role="ormaxDecision"]');
  ormaxEls.probs = c.querySelector('[data-role="ormaxProbs"]');
  ormaxEls.explanation = c.querySelector('[data-role="ormaxExplanation"]');
  ormaxEls.status = c.querySelector('[data-role="ormaxStatus"]');
  ormaxEls.modeBadge = c.querySelector('[data-role="ormaxModeBadge"]');
  return c;
}

function ormaxProbBar(probabilities) {
  const rows = [['OFF', probabilities.OFF, 'var(--text-mid)'],
    ['MEDIUM', probabilities.MEDIUM, 'var(--warn)'],
    ['HIGH', probabilities.HIGH, 'var(--danger, #e5484d)']];
  const bars = rows.map(([name, p, color]) => {
    const pct = (typeof p === 'number' && Number.isFinite(p))
      ? Math.round(p * 1000) / 10 : null;
    return `
      <div style="display:flex;align-items:center;gap:10px;margin:4px 0">
        <span class="mini mono" style="width:70px">${name}</span>
        <div style="flex:1;height:10px;background:var(--border);border-radius:5px;overflow:hidden">
          <div style="width:${pct === null ? 0 : pct}%;height:100%;background:${color}"></div>
        </div>
        <span class="mini mono" style="width:64px;text-align:right">${pct === null ? '—' : `${pct.toFixed(1)}%`}</span>
      </div>`;
  }).join('');
  return `<div style="max-width:520px">${bars}
    <div class="mini" style="color:var(--text-faint);margin-top:4px">P(fan level) from the trained OrMax noisy-MAX model — probabilities, not commands.</div></div>`;
}

function renderOrmaxCard(s, snap) {
  if (!ormaxEls.inputs) return;
  const vm = s && s.ormax ? s.ormax : null;
  const status = snap && snap.ormaxStatus ? snap.ormaxStatus : null;

  /* mode badge */
  if (ormaxEls.modeBadge) {
    const mode = (status && status.mode && status.mode.effective) || 'shadow';
    ormaxEls.modeBadge.textContent = mode === 'primary'
      ? 'PRIMARY RECOMMENDATION (PROMOTED) — STILL NOT A COMMAND'
      : 'SHADOW — NOT A COMMAND';
  }

  if (!vm || !vm.available) {
    ormaxEls.inputs.innerHTML = ormaxKv('OrMax status', 'No OrMax evaluation recorded yet for this shop.');
    ormaxEls.decision.innerHTML = '';
    ormaxEls.probs.innerHTML = '';
    ormaxEls.explanation.textContent = '';
    ormaxEls.status.textContent = 'Evaluations appear once telemetry is processed by the backend (one OrMax inference per accepted reading).';
    return;
  }

  const baseWord = vm.baselineLevel === null ? '—' : (ORMAX_FAN_WORDS[vm.baselineLevel] || '—');
  ormaxEls.inputs.innerHTML = `
    <div class="kv-row"><span class="k">Prediction status</span><span class="v">${escapeHtml(String(vm.predictionStatus))}${vm.fresh ? '' : ' <span class="badge dim">AGED</span>'}</span></div>
    ${vm.predictionStatus !== 'VALID' ? `<div class="kv-row"><span class="k">Reason (no prediction)</span><span class="v">${escapeHtml(String(vm.unavailableReason || '—'))}</span></div>` : ''}
    <div class="kv-row"><span class="k">Rule-based baseline (authoritative)</span><span class="v">${vm.baselineLevel === null ? '—' : `${baseWord} (level ${vm.baselineLevel})`}</span></div>
    <div class="kv-row"><span class="k">OrMax level</span><span class="v">${vm.ormaxLevel === null ? '—' : `${escapeHtml(String(vm.ormaxWord || ORMAX_FAN_WORDS[vm.ormaxLevel] || '—'))} (level ${vm.ormaxLevel}) · PWM ${vm.ormaxPwm ?? '—'}`}</span></div>
    <div class="kv-row"><span class="k">Agreement</span><span class="v">${escapeHtml(String(vm.agreement || '—'))}${vm.agreement === 'MISMATCH' ? ' <span class="badge warn">KNOWN PRECISION BOUNDARY</span>' : ''}</span></div>
    <div class="kv-row"><span class="k">Model version</span><span class="v mono mini">${escapeHtml(String(vm.modelVersion || '—'))}</span></div>`;

  ormaxEls.decision.innerHTML = vm.outOfRangeFlags && vm.outOfRangeFlags.length
    ? `<div class="kv-row"><span class="k">Out-of-training-range flags</span><span class="v">${vm.outOfRangeFlags.map((f) => escapeHtml(String(f))).join(', ')}</span></div>`
    : '';

  ormaxEls.probs.innerHTML = vm.predictionStatus === 'VALID'
    ? ormaxProbBar(vm.probabilities) : '';

  ormaxEls.explanation.textContent = vm.predictionStatus === 'VALID'
    ? (vm.explanation || '') : '';

  /* promotion gate summary */
  if (ormaxEls.status) {
    if (status && status.mode) {
      const m = status.mode;
      const gate = status.promotion_gate || {};
      ormaxEls.status.textContent = m.effective === 'primary'
        ? `Mode: PRIMARY (owner-promoted). ${m.reason || ''}`
        : `Mode: SHADOW (default). ${m.reason || ''} Gate eligible: ${gate.eligible === true ? 'yes' : 'no'}.`;
    } else {
      ormaxEls.status.textContent = 'Promotion gate status unavailable (shown honestly — nothing invented).';
    }
  }
}

function ormaxKv(label, value) {
  return `<div class="kv-row"><span class="k">${escapeHtml(String(label))}</span><span class="v">${value}</span></div>`;
}

const FAN_RULES = [
  { rule: 'HIGH', level: 2, pwm: 1023,
    condition: 'temperature >= 30 °C OR occupancy >= 6' },
  { rule: 'OFF', level: 0, pwm: 0,
    condition: 'temperature < 25 °C AND occupancy <= 2' },
  { rule: 'MEDIUM', level: 1, pwm: 675,
    condition: 'all remaining valid cases' },
];

function buildFanLogicCard() {
  const c = card({
    eyebrow: 'AUTOMATIC FAN LOGIC — RULE-BASED', title: 'Rule engine recommendation',
    testid: 'fan-logic-card',
    actions: '<span class="badge warn" data-role="modeBadge">RECOMMENDATION ONLY (SHADOW)</span>',
    body: `
      <div class="kv-list" data-role="inputs"></div>
      <div class="rule-chips" data-role="rules" style="display:flex;flex-wrap:wrap;gap:8px;margin-top:12px"></div>
      <div class="kv-list" style="margin-top:12px" data-role="decision"></div>
      <p class="card-sub" data-role="unavailable" style="margin-top:10px"></p>`,
    foot: 'When enabled, valid decisions enter the existing command queue (not a direct hardware call). Real dispatch remains blocked until the owner verifies fan supply, driver, GPIO/PWM levels and the ESP-NOW command/result round-trip. Recommended ≠ requested ≠ node-reported.',
  });
  fanLogicEls.inputs = c.querySelector('[data-role="inputs"]');
  fanLogicEls.rules = c.querySelector('[data-role="rules"]');
  fanLogicEls.decision = c.querySelector('[data-role="decision"]');
  fanLogicEls.unavailable = c.querySelector('[data-role="unavailable"]');
  fanLogicEls.shadowBadge = c.querySelector('[data-role="modeBadge"]');

  /* decision history */
  const hist = card({
    eyebrow: 'DECISION HISTORY', title: 'Recent rule decisions', testid: 'fan-logic-history-card',
    sub: 'Persisted per accepted reading — newest first, bounded window.',
    body: `<div data-role="histBody"></div>`,
    foot: 'UNAVAILABLE decisions are recorded too: a missing, invalid or stale input never produces a recommendation.',
  });
  fanLogicEls.histBody = hist.querySelector('[data-role="histBody"]');
  const wrap = el('<div class="section"></div>');
  wrap.append(c, el('<div style="height:16px"></div>'), hist);
  return wrap;
}

function fanLogicVMFor(s) {
  return s && s.fanLogic ? s.fanLogic : null;
}

function renderRuleChips(matchedRule, hysteresisEnabled) {
  fanLogicEls.rules.innerHTML = '';
  for (const r of FAN_RULES) {
    const matched = r.rule === matchedRule;
    const chip = el(`
      <div class="rule-chip ${matched ? 'matched' : ''}"
           style="border:1px solid var(--border);border-radius:8px;padding:8px 12px;min-width:200px;${matched ? 'border-color:var(--accent);box-shadow:0 0 0 1px var(--accent) inset;' : 'opacity:0.75;'}">
        <div style="display:flex;justify-content:space-between;gap:12px;align-items:baseline">
          <b>${r.rule}</b><span class="mini mono">level ${r.level} · PWM ${r.pwm}</span>
        </div>
        <div class="mini" style="color:var(--text-mid);margin-top:2px">${escapeHtml(r.condition)}</div>
        ${matched ? '<div class="mini" style="color:var(--accent);font-weight:650;margin-top:2px">◀ MATCHED</div>' : ''}
      </div>`);
    fanLogicEls.rules.appendChild(chip);
  }
  if (hysteresisEnabled) {
    fanLogicEls.rules.appendChild(el(
      '<span class="badge warn" style="align-self:center">HYSTERESIS ENABLED (experimental)</span>'));
  }
}

function renderFanLogicCard(s) {
  if (!fanLogicEls.inputs) return;
  const vm = fanLogicVMFor(s);
  const r = s.reading;
  const modeBadge = fanLogicEls.shadowBadge;
  if (modeBadge) {
    const simulated = state.mode === 'DEMO';
    const mode = vm && vm.executionMode;
    const labels = {
      AUTO_COMMAND: 'AUTO COMMAND ENABLED',
      AUTO_COMMAND_BLOCKED_UNVERIFIED: 'AUTO COMMAND BLOCKED — HARDWARE UNVERIFIED',
      RECOMMENDATION_ONLY: 'RECOMMENDATION ONLY (SHADOW)',
      INVALID_MODE_BLOCKED: 'AUTO COMMAND BLOCKED — INVALID MODE',
    };
    modeBadge.textContent = simulated
      ? 'RECOMMENDATION ONLY — SIMULATED'
      : (labels[mode] || 'MODE NOT YET RECORDED');
    modeBadge.className = `badge ${mode === 'AUTO_COMMAND' ? 'ok' : 'warn'}`;
  }

  if (!vm || !vm.available) {
    fanLogicEls.inputs.innerHTML = kv([
      ['Temperature', r && r.temperatureC.valid ? `${fmtVal(r.temperatureC.v, 2)} °C` : '—'],
      ['Validated occupancy', r && r.customers !== null && r.customers !== undefined ? `${r.customers} customers` : '—'],
    ]);
    fanLogicEls.decision.innerHTML = '';
    renderRuleChips(null, false);
    fanLogicEls.unavailable.textContent =
      'No rule decision yet — the engine records one for each accepted reading with valid inputs.';
    fanLogicEls.histBody.innerHTML = '';
    fanLogicEls.histBody.appendChild(emptyState('No decisions recorded',
      state.mode === 'DEMO' ? 'Start the simulation to see the rule engine evaluate its inputs.' :
      'Decisions appear once telemetry is processed by the backend module.', 'fan'));
    return;
  }

  /* inputs + validity/freshness */
  fanLogicEls.inputs.innerHTML = kv([
    ['Temperature', vm.temperature === null ? '—'
      : `${fmtVal(vm.temperature, 2)} °C (${vm.temperatureValid ? 'valid' : vm.temperatureValid === false ? 'invalid' : 'unknown validity'}${vm.temperatureAgeSeconds !== null ? ` · ${Math.round(vm.temperatureAgeSeconds)} s old at decision` : ''})`],
    ['Validated occupancy', vm.occupancy === null ? '— (unavailable)'
      : `${vm.occupancy} customers · validity ${escapeHtml(String(vm.occupancyValidity || '—'))}${vm.occupancySource ? ` · source ${escapeHtml(String(vm.occupancySource))}` : ''}`],
    ['Shop scope', `Shop ${shopId} — inputs always come from this shop's own validated telemetry`],
  ]);

  if (vm.decisionStatus !== 'VALID') {
    fanLogicEls.decision.innerHTML = '';
    renderRuleChips(null, vm.hysteresisEnabled);
    fanLogicEls.unavailable.textContent =
      `${vm.decisionStatus}: ${vm.unavailableReason || 'inputs missing, invalid or stale — no recommendation is invented'}`;
  } else {
    fanLogicEls.unavailable.textContent = '';
    fanLogicEls.decision.innerHTML = kv([
      ['Matched rule', `${vm.matchedRule} → fan level ${vm.recommendedLevel} · ${({ 0: 'OFF', 1: 'MEDIUM', 2: 'HIGH' })[vm.recommendedLevel] || ''}`],
      ['Recommended PWM', `${vm.recommendedPwm} (placeholder — not hardware-verified)`],
      ['Reason', escapeHtml(String(vm.reason || '—'))],
      ['Decision time', vm.generatedAt ? `${fmtDateTime(vm.generatedAt)} (${fmtAge(lastSnap && lastSnap.generatedAt ? lastSnap.generatedAt - vm.generatedAt : null)} ago)` : '—'],
      ['Execution mode', escapeHtml(String(vm.executionMode || 'RECOMMENDATION_ONLY'))],
      ['Command status', escapeHtml(String(vm.commandStatus || 'NOT_ISSUED'))],
      ['Command ID', vm.commandId ? `<span class="mono">${escapeHtml(String(vm.commandId))}</span>` : '—'],
      ['Config', escapeHtml(String(vm.configVersion || 'baseline'))],
    ]);
    renderRuleChips(vm.matchedRule, vm.hysteresisEnabled);
  }

  /* decision history (bounded; server-filtered per shop in REAL mode) */
  renderFanLogicHistory(s);
}

async function renderFanLogicHistory(s) {
  if (!fanLogicEls.histBody) return;
  if (state.mode === 'DEMO') {
    /* browser-local mirror: only the current simulated decision is shown,
       clearly labelled — no fabricated history */
    const vm = fanLogicVMFor(s);
    fanLogicEls.histBody.innerHTML = vm && vm.available ? `
      <div class="table-wrap"><table class="data"><thead><tr>
        <th>Time</th><th>Temp (°C)</th><th>Customers</th><th>Rule</th>
        <th>Level</th><th>PWM</th><th>Command</th><th>Reason</th></tr></thead><tbody>
        <tr data-testid="fanlogic-demo-row">
          <td class="num">${vm.generatedAt ? escapeHtml(fmtDateTime(vm.generatedAt)) : '—'} <span class="badge sim">SIM</span></td>
          <td class="num">${vm.temperature === null ? '—' : fmtVal(vm.temperature, 2)}</td>
          <td class="num">${vm.occupancy ?? '—'}</td>
          <td class="num">${escapeHtml(String(vm.matchedRule || '—'))}</td>
          <td class="num">${vm.recommendedLevel ?? '—'}</td>
          <td class="num">${vm.recommendedPwm ?? '—'}</td>
          <td>SIMULATED — no hardware command</td>
          <td>${escapeHtml(String(vm.reason || '—'))}</td>
        </tr></tbody></table></div>
      <p class="card-sub" style="margin-top:8px">DEMO MODE keeps one simulated evaluation — a decision history is never fabricated in the browser.</p>`
      : '';
    return;
  }
  try {
    const body = await realApi.fanLogicHistory(shopId, { limit: 8, offset: 0 });
    const ds = body.decisions || [];
    if (!ds.length) {
      fanLogicEls.histBody.innerHTML = '';
      fanLogicEls.histBody.appendChild(emptyState('No decisions recorded yet',
        'The backend persists one decision per accepted reading.', 'fan'));
      return;
    }
    const rows = ds.map((d) => `
      <tr data-testid="fanlogic-history-row">
        <td class="num">${escapeHtml(fmtDateTime(Math.round(d.tick_ts)))}</td>
        <td class="num">${d.temperature_c === null ? '—' : fmtVal(d.temperature_c, 2)}</td>
        <td class="num">${d.occupancy ?? '—'}</td>
        <td class="num">${d.decision_status === 'VALID'
          ? `<b>${escapeHtml(String(d.matched_rule))}</b>`
          : `<span class="badge dim">${escapeHtml(String(d.decision_status))}</span>`}</td>
        <td class="num">${d.recommended_fan_level ?? '—'}</td>
        <td class="num">${d.recommended_pwm ?? '—'}</td>
        <td>${escapeHtml(String(d.command_status || '—'))}${d.command_id ? ` · ${escapeHtml(String(d.command_id))}` : ''}</td>
        <td>${escapeHtml(String(d.reason || d.unavailable_reason || '—'))}</td>
      </tr>`).join('');
    fanLogicEls.histBody.innerHTML = `
      <div class="table-wrap"><table class="data"><thead><tr>
        <th>Time</th><th>Temp (°C)</th><th>Customers</th><th>Rule</th>
        <th>Level</th><th>PWM</th><th>Command</th><th>Reason</th></tr></thead><tbody>${rows}</tbody></table></div>`;
  } catch (err) {
    fanLogicEls.histBody.innerHTML = '';
    fanLogicEls.histBody.appendChild(emptyState('Could not load decision history',
      err.message, 'alert'));
  }
}

/* small key/value renderer for this page's intelligence cards */
function kv(pairs) {
  return pairs.map(([k, v]) =>
    `<div class="kv-row"><span class="k">${escapeHtml(String(k))}</span><span class="v plain">${v}</span></div>`).join('');
}
