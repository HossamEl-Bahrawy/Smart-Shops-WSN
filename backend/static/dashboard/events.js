/* events.js — Server-Sent Events client for the dashboard (Phase 2 final
   integration, MASTER §13). REAL mode only; DEMO MODE never opens one.

   Design:
   - EventSource('/api/events') receives post-commit events from the Flask
     process (telemetry.new, decision.new, alert.changed, node.status,
     command.changed, processing.changed, snapshot.refresh).
   - Events do NOT carry full records: pages render exclusively from the
     snapshot view-model, so an event triggers a debounced snapshot refresh.
     This makes duplicate delivery harmless (no duplicate UI records when a
     push event overlaps with polling) and reconnects self-healing.
   - The browser re-connects automatically; on `error` we mark the feed
     POLLING so the UI stays honest, and keep the 5 s poll; on a successful
     `open` the feed is LIVE and the safety poll slows to 15 s. If the
     EventSource closes permanently (e.g. proxy killed it), we fall back to
     polling and retry the stream on a bounded backoff.
   - Every event carries a monotonic server id; a jump or the stream's own
     reconnect `snapshot.refresh` hint triggers an immediate full refresh. */

import {
  on, state, emit,
  POLL_REAL_SSE_MS, SSE_DEBOUNCE_MS, SSE_RECONNECT_MAX_MS,
} from './core.js';

class LiveFeed {
  constructor() {
    this.es = null;
    this.status = 'OFF';          // 'LIVE' | 'POLLING' | 'OFF'
    this.lastEventId = 0;
    this.lastEventAt = 0;
    this.eventCount = 0;
    this.debounceTimer = null;
    this.retryTimer = null;
    this.retryAttempt = 0;
    this.onRefresh = null;        // set by app.js: () => pollNow(true)
    this.onPollModeChanged = null; // set by app.js: (fast|slow) => adjust timer
  }

  /* Wire the bus: any REAL-mode domain event refreshes the snapshot. */
  start() {
    on('sse:event', (ev) => this._handleEvent(ev));
    this.connect();
  }

  stop() {
    if (this.es) { try { this.es.close(); } catch (_) { /* noop */ } this.es = null; }
    if (this.retryTimer) { clearTimeout(this.retryTimer); this.retryTimer = null; }
    if (this.debounceTimer) { clearTimeout(this.debounceTimer); this.debounceTimer = null; }
    this.status = 'OFF';
    this.retryAttempt = 0;
    emit('feed:changed', this.status);
  }

  connect() {
    if (this.es) { try { this.es.close(); } catch (_) { /* noop */ } }
    if (typeof EventSource === 'undefined') {
      this.status = 'POLLING';
      emit('feed:changed', this.status);
      return;
    }
    try {
      this.es = new EventSource('/api/events');
    } catch (_) {
      this.status = 'POLLING';
      emit('feed:changed', this.status);
      this._scheduleRetry();
      return;
    }
    this.es.onopen = () => {
      this.status = 'LIVE';
      this.retryAttempt = 0;
      emit('feed:changed', this.status);
      if (this.onPollModeChanged) this.onPollModeChanged(POLL_REAL_SSE_MS);
    };
    this.es.onerror = () => {
      // EventSource retries on its own; we surface the honest state. If it
      // gave up (readyState CLOSED) fall back to polling + manual retry.
      const closed = this.es && this.es.readyState === 2;
      if (this.status !== 'POLLING') {
        this.status = 'POLLING';
        emit('feed:changed', this.status);
        if (this.onPollModeChanged) this.onPollModeChanged(5000);
      }
      if (closed) {
        try { this.es.close(); } catch (_) { /* noop */ }
        this.es = null;
        this._scheduleRetry();
      }
    };
    for (const type of ['telemetry.new', 'decision.new', 'alert.changed',
      'node.status', 'command.changed', 'processing.changed',
      'snapshot.refresh',
      /* additive 2026-12-04: intelligence module pushes (Occupancy
         Intelligence, Rule-Based Fan Logic, OrMax Shadow Engine, Module 3
         Power & Energy). Previously the backend emitted occupancy.changed /
         fanlogic.changed without a browser-side listener, so those frames
         were dropped until the next poll; all four are registered now. */
      'occupancy.changed', 'fanlogic.changed', 'ormax.changed',
      'power.changed']) {
      this.es.addEventListener(type, (e) => this._onFrame(type, e));
    }
    // Frames with an unrecognised event name still refresh (forward compat).
    this.es.onmessage = (e) => this._onFrame('message', e);
  }

  _onFrame(type, e) {
    let id = this.lastEventId;
    if (e.lastEventId) {
      const n = Number(e.lastEventId);
      if (Number.isFinite(n)) id = n;
    }
    let payload = {};
    try { payload = e.data ? JSON.parse(e.data) : {}; } catch (_) { payload = {}; }
    this.eventCount += 1;
    this.lastEventAt = Math.floor(Date.now() / 1000);
    emit('sse:event', { type, id, payload });
  }

  _handleEvent(ev) {
    this.lastEventId = Math.max(this.lastEventId, ev.id || 0);
    const immediate = ev.type === 'snapshot.refresh'
      || (ev.payload && ev.payload.reason === 'reconnect');
    if (immediate) {
      if (this.debounceTimer) { clearTimeout(this.debounceTimer); this.debounceTimer = null; }
      if (this.onRefresh) this.onRefresh();
      return;
    }
    // Debounce bursts (a single reading can emit telemetry+decision+alerts).
    if (this.debounceTimer) clearTimeout(this.debounceTimer);
    this.debounceTimer = setTimeout(() => {
      this.debounceTimer = null;
      if (this.onRefresh) this.onRefresh();
    }, SSE_DEBOUNCE_MS);
  }

  _scheduleRetry() {
    if (this.retryTimer) return;
    this.retryAttempt += 1;
    const backoff = Math.min(SSE_RECONNECT_MAX_MS, 2000 * this.retryAttempt);
    this.retryTimer = setTimeout(() => {
      this.retryTimer = null;
      if (state.mode === 'REAL') this.connect();
    }, backoff);
  }

  describe() {
    return {
      status: this.status,
      lastEventId: this.lastEventId,
      lastEventAt: this.lastEventAt,
      eventCount: this.eventCount,
      connected: !!(this.es && this.es.readyState === 1),
    };
  }
}

export const liveFeed = new LiveFeed();
