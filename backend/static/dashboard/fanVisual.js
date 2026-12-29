/* fanVisual.js — 3D-style animated fan visualization (Phase 2 final
   integration, MASTER §15). A locally-bundled SVG+CSS asset — no remote
   runtime dependencies, no heavy 3D library.

   Level contract (authoritative, matches firmware/backend 0..2 scale):
     0 = OFF (rotor stationary) · 1 = MEDIUM (moderate)
     2 = HIGH (fast) · null = UNKNOWN (stopped, dimmed — never silently OFF)
     There is no level 3 and no LOW level in this system.

   Honesty rules:
   - Animation speed is an ILLUSTRATION of the software level, never a
     measured RPM (no RPM sensor exists in this system).
   - The `source` label states what the level represents:
     'NODE REPORTED' (telemetry fan_level / EXECUTED result),
     'REQUESTED (COMMAND)', 'SMART LOGIC RECOMMENDATION (preview)',
     'SIMULATED' (DEMO MODE). Physical motion is never claimed from a
     PENDING/DISPATCHED/ACCEPTED command alone.
   - prefers-reduced-motion: the rotor does not spin; the level stays
     readable through the text label and a static rotor angle. */

import { FAN_WORDS, escapeHtml } from './core.js';

const LEVEL_SPEED_S = { 0: 0, 1: 2.6, 2: 1.25 };

function bladeSVG() {
  // Five curved blades around (100,100), each drawn once and rotated.
  let blades = '';
  for (let i = 0; i < 5; i++) {
    blades += `<path class="fan3d-blade" transform="rotate(${i * 72} 100 100)"
      d="M100 68 C126 54 156 62 166 86 C172 102 158 118 136 118 C116 118 102 100 100 82 Z"/>`;
  }
  return `
  <svg class="fan3d-rotor-svg" viewBox="0 0 200 200" aria-hidden="true">
    <defs>
      <linearGradient id="fanBladeGrad" x1="0" y1="0" x2="1" y2="1">
        <stop offset="0" stop-color="#7CCCBF" stop-opacity="0.95"/>
        <stop offset="0.55" stop-color="#55B8A7" stop-opacity="0.85"/>
        <stop offset="1" stop-color="#2E6B60" stop-opacity="0.9"/>
      </linearGradient>
      <radialGradient id="fanHubGrad" cx="0.38" cy="0.32" r="0.9">
        <stop offset="0" stop-color="#DDF0EC"/>
        <stop offset="0.45" stop-color="#7CCCBF"/>
        <stop offset="1" stop-color="#1E4A42"/>
      </radialGradient>
      <radialGradient id="fanHousingGrad" cx="0.5" cy="0.42" r="0.75">
        <stop offset="0" stop-color="#22323E"/>
        <stop offset="0.72" stop-color="#192630"/>
        <stop offset="1" stop-color="#0C1319"/>
      </radialGradient>
    </defs>
    <circle cx="100" cy="100" r="94" fill="url(#fanHousingGrad)"/>
    <circle cx="100" cy="100" r="94" fill="none" stroke="#344652" stroke-width="2.5"/>
    <circle cx="100" cy="100" r="86" fill="none" stroke="#101820" stroke-width="6" opacity="0.55"/>
    <g class="fan3d-rotor">${blades}</g>
    <circle class="fan3d-hub" cx="100" cy="100" r="24" fill="url(#fanHubGrad)"/>
    <circle cx="100" cy="100" r="24" fill="none" stroke="#101820" stroke-width="2" opacity="0.65"/>
    <circle cx="93" cy="92" r="6.5" fill="#F1F5F9" opacity="0.5"/>
    <g class="fan3d-grill" fill="none" stroke="#8C9AA4">
      <circle cx="100" cy="100" r="88" stroke-width="2.4" opacity="0.75"/>
      <circle cx="100" cy="100" r="66" stroke-width="1.4" opacity="0.4"/>
      <circle cx="100" cy="100" r="44" stroke-width="1.4" opacity="0.4"/>
      <circle cx="100" cy="100" r="26" stroke-width="1.2" opacity="0.35"/>
      ${Array.from({ length: 12 }, (_, i) => {
        const a = (i * 30 * Math.PI) / 180;
        const x1 = 100 + Math.cos(a) * 26, y1 = 100 + Math.sin(a) * 26;
        const x2 = 100 + Math.cos(a) * 88, y2 = 100 + Math.sin(a) * 88;
        return `<line x1="${x1.toFixed(1)}" y1="${y1.toFixed(1)}" x2="${x2.toFixed(1)}" y2="${y2.toFixed(1)}" stroke-width="1.3" opacity="0.35"/>`;
      }).join('')}
    </g>
    <ellipse cx="100" cy="182" rx="58" ry="7" fill="#101820" opacity="0.8"/>
  </svg>`;
}

export function createFanVisual({ size = 148, testid = '' } = {}) {
  const root = document.createElement('div');
  root.className = 'fan3d';
  if (testid) root.setAttribute('data-testid', testid);
  root.style.setProperty('--fan3d-size', `${size}px`);
  root.innerHTML = `
    <div class="fan3d-stage">
      <div class="fan3d-body">${bladeSVG()}</div>
    </div>
    <div class="fan3d-readout">
      <span class="fan3d-level" data-role="level">—</span>
      <span class="fan3d-word" data-role="word">UNKNOWN</span>
    </div>
    <div class="fan3d-source" data-role="source"></div>`;

  const rotor = root.querySelector('.fan3d-rotor');
  const levelEl = root.querySelector('[data-role="level"]');
  const wordEl = root.querySelector('[data-role="word"]');
  const sourceEl = root.querySelector('[data-role="source"]');
  const rmQuery = (window.matchMedia
    ? window.matchMedia('(prefers-reduced-motion: reduce)') : null);
  let reducedMotion = !!(rmQuery && rmQuery.matches);
  /* Adapt if the OS preference changes while the page is open. */
  if (rmQuery && typeof rmQuery.addEventListener === 'function') {
    try {
      rmQuery.addEventListener('change', () => {
        reducedMotion = rmQuery.matches;
        if (!reducedMotion) rotor.style.transform = '';
        set(currentLevel, lastOpts);
      });
    } catch (_) { /* older engines: preference fixed per load */ }
  }

  let currentLevel = null;
  let lastOpts = {};

  function set(level, { source = '', note = '' } = {}) {
    lastOpts = { source, note };
    /* 0..2 only — the firmware scale. Any other value renders UNKNOWN. */
    const known = level === 0 || level === 1 || level === 2;
    currentLevel = level;
    root.classList.toggle('is-unknown', !known);
    root.classList.toggle('is-off', level === 0);
    root.classList.toggle('is-running', known && level > 0);

    if (known) {
      levelEl.textContent = String(level);
      wordEl.textContent = FAN_WORDS[level];
    } else {
      levelEl.textContent = '—';
      wordEl.textContent = 'UNKNOWN';
    }

    if (known && level > 0 && !reducedMotion) {
      rotor.style.animationDuration = `${LEVEL_SPEED_S[level]}s`;
      rotor.style.animationPlayState = 'running';
      root.classList.toggle('is-high', level === 2);
    } else {
      rotor.style.animationPlayState = 'paused';
      root.classList.remove('is-high');
      if (reducedMotion && known && level > 0) {
        // Static offset angle keeps the rotor visibly "energized but still".
        rotor.style.transform = 'rotate(24deg)';
      }
    }

    const srcLabel = source
      ? `<span class="fan3d-src-badge">${escapeHtml(source)}</span>`
      : '';
    const noteLabel = note ? `<span class="fan3d-src-note">${escapeHtml(note)}</span>` : '';
    sourceEl.innerHTML = `${srcLabel}${noteLabel}`;
  }

  return { root, set };
}

/* Convenience: recommendation preview variant (its own explicit label). */
export function createRecommendationPreview({ size = 120, testid = '' } = {}) {
  const fan = createFanVisual({ size, testid });
  fan.root.classList.add('fan3d-preview');
  return fan;
}
