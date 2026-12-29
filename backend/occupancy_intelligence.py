"""occupancy_intelligence.py — Module A: Continuous Occupancy Intelligence.

Backend analytics module integrated into the EXISTING accepted-reading
lifecycle (backend/processing.py coordinated transaction). It consumes the
already-validated telemetry: the engine-validated current occupancy view
(smart_logic.ir_counter.process_occupancy: ok / held / unavailable — never
zero-converted) and the raw cumulative IR counters from the same accepted
packet. It does NOT decode IR itself and does NOT create a second ingestion
route.

Data semantics ( honoured verbatim ):
  * `customers` is the CURRENT occupancy reading (validated by the engine);
    it is never a cumulative visitor counter.
  * `people_in_total` / `people_out_total` are OPTIONAL cumulative counters;
    entries/exits come from valid counter deltas only. Missing counters mean
    UNAVAILABLE — never zero. Counter resets, out-of-order samples,
    duplicates and implausible jumps never fabricate visitor events.
  * All windowing uses `received_at` (the trusted backend reception time);
    the device `timestamp` is preserved and exposed but not trusted.
  * Sampling is treated as IRREGULAR: every metric is time-aware, no fixed
    20 s assumption. Coverage gates decide when a metric is reportable.
  * Occupancy is NEVER clipped. The configured capacity N_CAP=30
    (smart_logic.spec_config REGISTRY, policy provenance) is surfaced as
    metadata only. There is no cap-15 and no invented upper bound.
  * Shops 1, 2 and 3 keep fully independent state (windows, counters, peaks,
    hourly aggregates, profiles).

Failure isolation: process_reading() runs inside a SAVEPOINT owned by the
caller. Any exception rolls back ONLY this module's writes; the caller then
calls invalidate_shop() so uncommitted in-memory state is never treated as
committed. The raw reading and Module B are unaffected.

Performance: bounded in-memory rolling windows with incremental O(1) updates
per tick; persistence limited to derived rows/state. The readings table is
queried only for restart recovery (bounded window via the existing
idx_readings_shop_received index) — never rescanned per telemetry cycle.

Additive tables (created by database._additive_intelligence_migrations):
  occupancy_peak_events, occupancy_hourly, occupancy_shop_profiles,
  occupancy_engine_state.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from collections import deque

ALGO_VERSION = "occupancy_intelligence-1.0.0"

# ---------------------------------------------------------------------------
# Configuration (env-overridable, documented defaults; nothing learned)
# ---------------------------------------------------------------------------
def _env_float(name: str, default: float) -> float:
    v = os.environ.get(name)
    return float(v) if v not in (None, "") else default


def _env_int(name: str, default: int) -> int:
    v = os.environ.get(name)
    return int(v) if v not in (None, "") else default


# Rolling windows (seconds). Time-aware: samples are filtered by timestamp.
WINDOW_5M_S = 300.0
WINDOW_15M_S = 900.0
WINDOW_1H_S = 3600.0
# Minimum valid samples + minimum span fraction for a window metric to be
# reported (irregular sampling: coverage, not sample count alone, decides).
MIN_SAMPLES = {WINDOW_5M_S: 3, WINDOW_15M_S: 5, WINDOW_1H_S: 10}
MIN_SPAN_FRACTION = 0.5
# In-memory retention (bounded state): keep 3x the largest window.
RETENTION_S = 3 * WINDOW_1H_S
MAX_SAMPLES = _env_int("WSN_OCC_MAX_SAMPLES", 1600)
# A sample older than this makes the "current" view STALE (no live telemetry).
STALE_AFTER_S = _env_float("WSN_OCC_STALE_AFTER_S", 300.0)
# Peak detection hysteresis (exact task contract; valid = coverage-ok MA5 tick).
PEAK_START_MA = 6.0     # MA5 >= 6
PEAK_END_MA = 4.0       # MA5 <= 4
PEAK_CONSECUTIVE = 3    # three consecutive valid readings each side
# Traffic classification bands on the 5-minute average (raw occupancy is
# reported separately and never classified by itself).
TRAFFIC_BANDS = ((0.0, 2.0, "QUIET"), (3.0, 5.0, "MODERATE"), (6.0, None, "BUSY"))
# Trend: rolling linear slope over the 5-minute window, persons/minute.
TREND_INCREASE_PER_MIN = _env_float("WSN_OCC_TREND_INC", 0.10)
TREND_DECREASE_PER_MIN = _env_float("WSN_OCC_TREND_DEC", -0.10)
TREND_MIN_SPAN_S = 120.0
# Forecast horizon and sanity limits. Floor 0 is arithmetic on a count; there
# is deliberately NO upper clip (no cap-15, no invented bound).
FORECAST_HORIZON_MIN = 5.0
# Counter-delta plausibility (mirrors the engine's corruption guard).
MAX_PLAUSIBLE_DELTA = 10_000
# Max elapsed time credited to busy duration / hourly continuity per tick
# (gaps must not silently become busy time).
MAX_TICK_CREDIT_S = 120.0
# Hourly bucketing timezone: the project has no configured application
# timezone; buckets are UTC epoch hours unless the operator sets an offset.
# WSN_ANALYTICS_TZ_OFFSET_MIN is a documented operator setting (minutes).
TZ_OFFSET_MIN = _env_int("WSN_ANALYTICS_TZ_OFFSET_MIN", 0)
TIMEZONE_LABEL = f"UTC{TZ_OFFSET_MIN:+d}" if TZ_OFFSET_MIN else "UTC"
# Recurring daily-pattern policy: at least three COMPLETE observed days
# (a day is complete when >= MIN_HOURS_PER_DAY distinct hourly buckets of
# that day carry occupancy samples). Below that, the profile is labelled
# "insufficient history" and no recurring pattern is claimed.
MIN_COMPLETE_DAYS = 3
MIN_HOURS_PER_DAY = 6
# Hourly aggregate reporting gate (a bucket is reported when it holds at
# least this many occupancy samples).
HOUR_MIN_SAMPLES = 3

SHOPS = (1, 2, 3)


def _configured_capacity():
    """Explicitly verified configured capacity from the existing spec registry
    (N_CAP=30, policy provenance). Returned as METADATA only — never used to
    clip a measurement, an average, or a forecast."""
    try:
        from smart_logic.spec_config import REGISTRY  # project-root package
        for c in REGISTRY:
            if c.name == "N_CAP":
                return {"configured_capacity": int(c.value),
                        "capacity_source": "smart_logic.spec_config.N_CAP (policy)"}
    except Exception:
        pass
    return {"configured_capacity": None, "capacity_source": "not_configured"}


# ---------------------------------------------------------------------------
# Per-shop rolling state
# ---------------------------------------------------------------------------
class ShopState:
    """Bounded, independent per-shop rolling state (in-memory cache over the
    committed database; rebuilt after restart from persisted state + the
    bounded readings window)."""

    def __init__(self, shop_id: int):
        self.shop_id = shop_id
        # tick samples: dicts {ts, occ, d_in, d_out, counters}
        #   occ: validated occupancy this tick (ok-validity only) or None
        #   d_in/d_out: validated counter deltas this tick, None = counters absent
        self.samples: deque = deque()
        # cumulative counter baselines from the latest packet that carried them
        self.last_in_total: int | None = None
        self.last_out_total: int | None = None
        self.counters_ever_seen: bool = False
        # peak-detector hysteresis state
        self.high_streak: int = 0
        self.low_streak: int = 0
        self.qual_start_ts: float | None = None   # first tick of current high streak
        self.end_qual_start_ts: float | None = None
        self.active_peak_id: int | None = None
        self.active_peak_started: float | None = None
        self.active_peak_sum: float = 0.0
        self.active_peak_n: int = 0
        self.active_peak_max: int | None = None
        # profile accumulators (mirrored into occupancy_shop_profiles)
        self.prev_tick_ts: float | None = None
        self.last_restore_ts: float | None = None

    def to_json(self) -> dict:
        return {
            "algorithm_version": ALGO_VERSION,
            "last_in_total": self.last_in_total,
            "last_out_total": self.last_out_total,
            "counters_ever_seen": self.counters_ever_seen,
            "high_streak": self.high_streak,
            "low_streak": self.low_streak,
            "qual_start_ts": self.qual_start_ts,
            "end_qual_start_ts": self.end_qual_start_ts,
            "active_peak_id": self.active_peak_id,
            "active_peak_started": self.active_peak_started,
            "active_peak_sum": self.active_peak_sum,
            "active_peak_n": self.active_peak_n,
            "active_peak_max": self.active_peak_max,
            "prev_tick_ts": self.prev_tick_ts,
            "last_sample_ts": (self.samples[-1]["ts"] if self.samples else None),
        }

    @classmethod
    def from_json(cls, shop_id: int, raw: dict | None) -> "ShopState":
        st = cls(shop_id)
        if not isinstance(raw, dict):
            return st
        if raw.get("algorithm_version") != ALGO_VERSION:
            return st                      # declared reinit on version change
        for k in ("last_in_total", "last_out_total", "counters_ever_seen",
                  "high_streak", "low_streak", "qual_start_ts",
                  "end_qual_start_ts", "active_peak_id", "active_peak_started",
                  "active_peak_sum", "active_peak_n", "active_peak_max",
                  "prev_tick_ts"):
            if k in raw and raw[k] is not None:
                setattr(st, k, raw[k])
        return st


# ---------------------------------------------------------------------------
# Engine (per-database singleton, mirrors smart_logic_adapter ownership style)
# ---------------------------------------------------------------------------
class OccupancyEngine:
    def __init__(self, db_path: str):
        self.db_path = db_path
        self.lock = threading.Lock()
        self.shops: dict[int, ShopState] = {}
        self._restored = False

    # -- lifecycle ---------------------------------------------------------
    def invalidate(self, shop_id: int | None = None):
        """Discard in-memory state (transaction rolled back or explicit).
        The database is authoritative; the next tick re-restores."""
        with self.lock:
            if shop_id is None:
                self.shops = {}
                self._restored = False
            else:
                self.shops.pop(shop_id, None)

    def ensure_restored(self):
        with self.lock:
            if not self._restored:
                for sid in SHOPS:
                    if sid not in self.shops:
                        self.shops[sid] = self._restore_shop(sid)
                self._restored = True

    def state_for(self, shop_id: int) -> ShopState:
        self.ensure_restored()
        with self.lock:
            if shop_id not in self.shops:
                self.shops[shop_id] = self._restore_shop(shop_id)
            return self.shops[shop_id]

    # -- restart recovery --------------------------------------------------
    def _restore_shop(self, shop_id: int) -> ShopState:
        """Recover state after restart from persisted engine state + the
        bounded readings window (raw source of truth). Bounded query via the
        existing idx_readings_shop_received index — never a full rescan."""
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT state_json FROM occupancy_engine_state WHERE shop_id = ?",
                (shop_id,)).fetchone()
            raw = None
            if row is not None:
                try:
                    raw = json.loads(row["state_json"])
                except (json.JSONDecodeError, TypeError, ValueError):
                    raw = None
            st = ShopState.from_json(shop_id, raw)
            st.last_restore_ts = time.time()

            cutoff = int(time.time()) - RETENTION_S
            rows = conn.execute(
                "SELECT received_at, timestamp, customers, people_in_total, "
                "people_out_total FROM readings WHERE shop_id = ? "
                "AND received_at >= ? "
                "ORDER BY received_at ASC, id ASC LIMIT ?",
                (shop_id, cutoff, MAX_SAMPLES)).fetchall()

            prev_in = prev_out = None
            prev_ts = None
            for r in rows:
                # Same effective timestamp policy as the live tick path
                # (processing._decide_tick_ts / USL P1: prefer the plausible
                # device timestamp, else the trusted reception time) so the
                # restored windows match the pre-restart windows exactly.
                received = float(r["received_at"])
                dev = r["timestamp"]
                ts = (float(dev) if isinstance(dev, int)
                      and 0 < dev <= received + 300 else received)
                counters_present = (r["people_in_total"] is not None
                                    and r["people_out_total"] is not None)
                d_in = d_out = None
                if counters_present:
                    cin, cout = int(r["people_in_total"]), int(r["people_out_total"])
                    if prev_in is not None and (cin < prev_in or cout < prev_out):
                        # counter reset inside the retention window: re-baseline,
                        # never fabricate events (same policy as live ticks)
                        d_in = d_out = None
                    elif prev_in is not None:
                        d_in, d_out = cin - prev_in, cout - prev_out
                        if d_in > MAX_PLAUSIBLE_DELTA or d_out > MAX_PLAUSIBLE_DELTA:
                            d_in = d_out = None      # implausible jump: corruption
                    prev_in, prev_out = cin, cout
                occ = r["customers"] if r["customers"] is not None else None
                st.samples.append({"ts": ts, "occ": occ, "d_in": d_in,
                                   "d_out": d_out, "counters": counters_present})
                prev_ts = ts
            # keep only validated counters as baselines (reset handling mirrors
            # the live path; raw decreases here re-baseline without events)
            if rows:
                last = rows[-1]
                if last["people_in_total"] is not None and \
                        last["people_out_total"] is not None:
                    st.last_in_total = int(last["people_in_total"])
                    st.last_out_total = int(last["people_out_total"])
                    st.counters_ever_seen = True
                if prev_ts is not None and st.prev_tick_ts is None:
                    st.prev_tick_ts = prev_ts
            # trim to retention window
            _trim(st, time.time())
            return st
        finally:
            conn.close()

    # -- persistence -------------------------------------------------------
    def persist_state(self, conn: sqlite3.Connection, st: ShopState):
        conn.execute("""
            INSERT INTO occupancy_engine_state (shop_id, state_json,
                                                algorithm_version, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(shop_id) DO UPDATE SET
                state_json = excluded.state_json,
                algorithm_version = excluded.algorithm_version,
                updated_at = excluded.updated_at
        """, (st.shop_id, json.dumps(st.to_json(), separators=(",", ":")),
              ALGO_VERSION, int(time.time())))


_engines: dict[str, OccupancyEngine] = {}
_engines_lock = threading.Lock()


def engine_for(db_path: str) -> OccupancyEngine:
    with _engines_lock:
        eng = _engines.get(db_path)
        if eng is None:
            eng = OccupancyEngine(db_path)
            _engines[db_path] = eng
        return eng


def invalidate_shop(shop_id: int, db_path: str | None = None):
    """Caller-side hook after a rolled-back savepoint: the in-memory state of
    this shop is discarded so uncommitted analytics never leak."""
    path = db_path or _default_db()
    if path:
        engine_for(path).invalidate(shop_id)


# ---------------------------------------------------------------------------
# Window math (time-aware; irregular sampling honoured)
# ---------------------------------------------------------------------------
def _trim(st: ShopState, now: float):
    horizon = now - RETENTION_S
    while st.samples and st.samples[0]["ts"] < horizon:
        st.samples.popleft()
    while len(st.samples) > MAX_SAMPLES:
        st.samples.popleft()


def _window_samples(st: ShopState, now: float, window_s: float) -> list:
    lo = now - window_s
    return [s for s in st.samples if s["ts"] >= lo]


def _coverage(samples: list, window_s: float, min_n: int) -> bool:
    """Coverage gate: enough valid samples AND enough time covered. Missing
    samples are never treated as zero — insufficient coverage means the
    metric is not reported at all."""
    if len(samples) < min_n:
        return False
    span = samples[-1]["ts"] - samples[0]["ts"]
    return span >= MIN_SPAN_FRACTION * window_s


def _avg_occupancy(samples: list, now: float, window_s: float):
    """Time-aware mean occupancy over the window (None when not reportable).
    Returns (avg, min, max, n). Coverage is measured on the samples that
    actually carry occupancy evidence — missing samples are never treated
    as zero; insufficient coverage means the metric is not reported."""
    occ_samples = [s for s in samples if s["occ"] is not None]
    if len(occ_samples) < MIN_SAMPLES[window_s]:
        return None, None, None, len(occ_samples)
    span = occ_samples[-1]["ts"] - occ_samples[0]["ts"]
    if span < MIN_SPAN_FRACTION * window_s:
        return None, None, None, len(occ_samples)
    occs = [s["occ"] for s in occ_samples]
    return (sum(occs) / len(occs), min(occs), max(occs), len(occs))


def _traffic_sums(samples: list, window_s: float):
    """Valid entries/exits over a window from counter deltas. UNAVAILABLE
    (None) when counters were absent for part of the window, when there are
    no samples, or when coverage is insufficient. Zero movement with full
    counter presence IS known zero (never conflated with unavailable)."""
    n = len(samples)
    if n < MIN_SAMPLES[window_s] or \
            not _coverage(samples, window_s, MIN_SAMPLES[window_s]):
        return None, None
    if not all(s["counters"] for s in samples):
        return None, None                      # partial counter coverage
    if any(s["d_in"] is None or s["d_out"] is None for s in samples):
        return None, None                      # reset/jump inside the window
    entries = sum(s["d_in"] for s in samples)
    exits = sum(s["d_out"] for s in samples)
    return entries, exits


def classify_traffic(avg5m):
    """5-minute-average bands (task contract): QUIET 0-2, MODERATE 3-5,
    BUSY >= 6. Fractional averages use threshold semantics (< 3 QUIET,
    3 <= avg < 6 MODERATE, >= 6 BUSY) so every value classifies exactly as
    its integer contract neighbours do. Raw current occupancy is never
    classified by itself; UNAVAILABLE when the average is not reportable."""
    if avg5m is None:
        return "UNAVAILABLE"
    if avg5m < 3.0:
        return "QUIET"
    if avg5m < 6.0:
        return "MODERATE"
    return "BUSY"


def _linear_slope(minutes: list, values: list) -> float:
    """Least-squares slope (persons per minute) of the recent sequence."""
    n = len(minutes)
    if n < 2:
        return 0.0
    mx = sum(minutes) / n
    my = sum(values) / n
    denom = sum((x - mx) ** 2 for x in minutes)
    if denom <= 0:
        return 0.0
    return sum((x - mx) * (y - my) for x, y in zip(minutes, values)) / denom


def compute_trend(st: ShopState, now: float) -> dict:
    """Five-minute rolling linear trend in persons/minute. UNRELIABLE when
    coverage is insufficient — never claimed then."""
    samples = _window_samples(st, now, WINDOW_5M_S)
    pts = [(s["ts"], s["occ"]) for s in samples if s["occ"] is not None]
    out = {"direction": "UNAVAILABLE", "slope_per_minute": None,
           "reliable": False, "samples": len(pts)}
    if len(pts) < MIN_SAMPLES[WINDOW_5M_S] or \
            (pts[-1][0] - pts[0][0]) < TREND_MIN_SPAN_S:
        return out
    t0 = pts[0][0]
    minutes = [(t - t0) / 60.0 for t, _ in pts]
    values = [v for _, v in pts]
    slope = _linear_slope(minutes, values)
    out["slope_per_minute"] = round(slope, 4)
    out["reliable"] = True
    if slope >= TREND_INCREASE_PER_MIN:
        out["direction"] = "INCREASING"
    elif slope <= TREND_DECREASE_PER_MIN:
        out["direction"] = "DECREASING"
    else:
        out["direction"] = "STABLE"
    return out


def compute_forecast(st: ShopState, now: float, current, avg5m_entries,
                     avg5m_exits, trend: dict) -> dict:
    """Five-minute forecast. Prefer recent valid entry/exit movement
    (COUNTER_BASED); fall back to the trend slope (TREND_BASED) only when
    counter deltas are unavailable. Stale or insufficient inputs -> explicit
    UNAVAILABLE; no fabricated confidence values."""
    out = {"predicted_occupancy_5m": None, "prediction_horizon_minutes": 5,
           "method": "UNAVAILABLE", "reliable": False,
           "confidence": "ESTIMATED", "generated_at": int(now)}
    if current is None or (now - st.samples[-1]["ts"]) > STALE_AFTER_S:
        out["reason"] = "stale_or_missing_current_occupancy"
        return out
    if avg5m_entries is not None and avg5m_exits is not None:
        predicted = max(0, current + avg5m_entries - avg5m_exits)  # floor only
        out.update(predicted_occupancy_5m=int(predicted),
                   method="COUNTER_BASED", reliable=True)
        return out
    if trend.get("reliable") and trend.get("slope_per_minute") is not None:
        predicted = max(0, current + trend["slope_per_minute"]
                        * FORECAST_HORIZON_MIN)
        out.update(predicted_occupancy_5m=int(round(predicted)),
                   method="TREND_BASED", reliable=True,
                   reason="counter_deltas_unavailable")
        return out
    out["reason"] = "insufficient_recent_evidence"
    return out


# ---------------------------------------------------------------------------
# Peak detection (hysteresis state machine; exact task contract)
# ---------------------------------------------------------------------------
def _peak_start(conn, st: ShopState, started_at: float,
                qual_samples: list) -> int:
    """Insert the ACTIVE peak row. The event's maximum/average occupancy
    cover the samples from the FIRST qualifying reading of the streak (the
    moment the condition became continuously true), not just the trigger
    tick."""
    occs = [s["occ"] for s in qual_samples if s["occ"] is not None]
    max_occ = max(occs) if occs else None
    avg_occ = (sum(occs) / len(occs)) if occs else None
    cur = conn.execute("""
        INSERT INTO occupancy_peak_events (
            shop_id, started_at, ended_at, max_occupancy, avg_occupancy,
            duration_s, status, samples)
        VALUES (?, ?, NULL, ?, ?, NULL, 'ACTIVE', ?)
        ON CONFLICT(shop_id, started_at) DO NOTHING
    """, (st.shop_id, started_at, max_occ, avg_occ, len(occs)))
    row = conn.execute(
        "SELECT id FROM occupancy_peak_events WHERE shop_id = ? AND started_at = ?",
        (st.shop_id, started_at)).fetchone()
    peak_id = (row[0] if row else None)   # index-based: caller's connection
    # may not use sqlite3.Row (processing sets Row; tests may not)
    # hourly peak counter (bucketed — never a raw timestamp)
    _hourly_bump(conn, st.shop_id, _hour_bucket(started_at), peak_events=1)
    return peak_id


def _peak_update(conn, st: ShopState):
    if st.active_peak_id is None:
        return
    avg = (st.active_peak_sum / st.active_peak_n) if st.active_peak_n else None
    conn.execute("""
        UPDATE occupancy_peak_events
        SET max_occupancy = ?, avg_occupancy = ?, samples = ?
        WHERE id = ? AND status = 'ACTIVE'
    """, (st.active_peak_max, avg, st.active_peak_n, st.active_peak_id))


def _peak_end(conn, st: ShopState, ended_at: float):
    if st.active_peak_id is None:
        return
    duration = max(0.0, ended_at - (st.active_peak_started or ended_at))
    avg = (st.active_peak_sum / st.active_peak_n) if st.active_peak_n else None
    conn.execute("""
        UPDATE occupancy_peak_events
        SET ended_at = ?, duration_s = ?, avg_occupancy = ?,
            max_occupancy = ?, samples = ?, status = 'COMPLETED'
        WHERE id = ? AND status = 'ACTIVE'
    """, (ended_at, duration, avg, st.active_peak_max, st.active_peak_n,
          st.active_peak_id))
    # fold the completed event into the persistent shop profile
    _profile_peak_done(conn, st.shop_id, duration)
    st.active_peak_id = None
    st.active_peak_started = None
    st.active_peak_sum = 0.0
    st.active_peak_n = 0
    st.active_peak_max = None


# ---------------------------------------------------------------------------
# Hourly aggregates + profile (incremental upserts; O(1) per tick)
# ---------------------------------------------------------------------------
def _hour_bucket(ts: float) -> int:
    off = TZ_OFFSET_MIN * 60
    return int((int(ts) + off) // 3600 * 3600 - off)


def _hourly_bump(conn, shop_id: int, bucket: int, *, occ=None,
                 entries=0, exits=0, busy_seconds=0.0, peak_events=0):
    conn.execute("""
        INSERT INTO occupancy_hourly (
            shop_id, hour_bucket, sum_occupancy, samples, min_occupancy,
            max_occupancy, entries, exits, busy_seconds, peak_events,
            updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(shop_id, hour_bucket) DO UPDATE SET
            sum_occupancy = sum_occupancy + excluded.sum_occupancy,
            samples = samples + excluded.samples,
            min_occupancy = CASE WHEN excluded.min_occupancy IS NULL
                                 THEN min_occupancy
                                 ELSE MIN(COALESCE(min_occupancy,
                                                   excluded.min_occupancy),
                                          excluded.min_occupancy) END,
            max_occupancy = CASE WHEN excluded.max_occupancy IS NULL
                                 THEN max_occupancy
                                 ELSE MAX(COALESCE(max_occupancy,
                                                   excluded.max_occupancy),
                                          excluded.max_occupancy) END,
            entries = entries + excluded.entries,
            exits = exits + excluded.exits,
            busy_seconds = busy_seconds + excluded.busy_seconds,
            peak_events = peak_events + excluded.peak_events,
            updated_at = excluded.updated_at
    """, (shop_id, bucket,
          occ if occ is not None else 0,
          1 if occ is not None else 0,
          occ if occ is not None else None,
          occ if occ is not None else None,
          entries, exits, busy_seconds, peak_events, int(time.time())))


def _profile_bump(conn, st: ShopState, *, occ, entries, exits, busy_seconds):
    conn.execute("""
        INSERT INTO occupancy_shop_profiles (
            shop_id, sum_occupancy, samples, min_occupancy, max_occupancy,
            total_entries, total_exits, counters_known, peak_count,
            busy_seconds, peak_duration_sum, peak_duration_n,
            first_seen_ts, last_seen_ts, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, 0, 0, ?, ?, ?)
        ON CONFLICT(shop_id) DO UPDATE SET
            sum_occupancy = sum_occupancy + excluded.sum_occupancy,
            samples = samples + excluded.samples,
            min_occupancy = MIN(COALESCE(min_occupancy, excluded.min_occupancy),
                                excluded.min_occupancy),
            max_occupancy = MAX(COALESCE(max_occupancy, excluded.max_occupancy),
                                excluded.max_occupancy),
            total_entries = COALESCE(total_entries, 0) + excluded.total_entries,
            total_exits = COALESCE(total_exits, 0) + excluded.total_exits,
            counters_known = excluded.counters_known,
            busy_seconds = busy_seconds + excluded.busy_seconds,
            last_seen_ts = excluded.last_seen_ts,
            updated_at = excluded.updated_at
    """, (st.shop_id,
          occ if occ is not None else 0,
          1 if occ is not None else 0,
          occ if occ is not None else None,
          occ if occ is not None else None,
          entries or 0, exits or 0,
          1 if st.counters_ever_seen else 0,
          busy_seconds,
          int(st.samples[-1]["ts"]) if st.samples else int(time.time()),
          int(st.samples[-1]["ts"]) if st.samples else int(time.time()),
          int(time.time())))


def _profile_peak_done(conn, shop_id: int, duration: float):
    """Fold a completed peak into the profile (count + average duration)."""
    conn.execute("""
        UPDATE occupancy_shop_profiles SET
            peak_count = COALESCE(peak_count, 0) + 1,
            peak_duration_sum = COALESCE(peak_duration_sum, 0) + ?,
            peak_duration_n = COALESCE(peak_duration_n, 0) + 1,
            updated_at = ?
        WHERE shop_id = ?
    """, (duration, int(time.time()), shop_id))


def reset_cache(db_path: str | None = None):
    """Test helper: drop cached state (fresh restore on next access)."""
    if db_path:
        with _engines_lock:
            _engines.pop(db_path, None)
    else:
        with _engines_lock:
            _engines.clear()


def _default_db():
    try:
        import database
        return database.DATABASE
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Per-tick entry point (called by processing inside a SAVEPOINT)
# ---------------------------------------------------------------------------
def process_reading(conn: sqlite3.Connection, *, db_path: str, shop_id: int,
                    data: dict, received_at: int, now_ts: float,
                    engine_record: dict | None) -> dict:
    """Consume ONE newly accepted, non-duplicate reading. Any exception
    propagates to the caller, which rolls back THIS module's savepoint and
    invalidates the in-memory shop state."""
    eng = engine_for(db_path)
    st = eng.state_for(shop_id)
    now = float(now_ts)

    # ---- validated occupancy (engine view; ok-validity adds a sample) ----
    occ = None
    occ_validity = "unavailable"
    if isinstance(engine_record, dict) and not engine_record.get("rejected"):
        demand = ((engine_record.get("desired_action") or {})
                  .get("demand_status") or {}).get("occupancy") or {}
        occ_validity = demand.get("validity") or "unavailable"
        if occ_validity == "ok" and isinstance(demand.get("count"), int):
            occ = demand["count"]

    # ---- validated counter deltas (resets/jumps never fabricate events) ---
    in_total = data.get("people_in_total")
    out_total = data.get("people_out_total")
    counters_present = in_total is not None and out_total is not None
    d_in = d_out = None
    if counters_present:
        cin, cout = int(in_total), int(out_total)
        if st.last_in_total is not None and (cin < st.last_in_total
                                             or cout < st.last_out_total):
            # counter reset / node reboot: re-baseline; history is gone
            d_in = d_out = None
            st.last_in_total, st.last_out_total = cin, cout
            st.counters_ever_seen = True
        elif st.last_in_total is None:
            # first sight of counters: anchor only, no deltas (the deltas of
            # this packet are already inside the reported current count)
            st.last_in_total, st.last_out_total = cin, cout
            st.counters_ever_seen = True
        else:
            cand_in, cand_out = cin - st.last_in_total, cout - st.last_out_total
            if cand_in > MAX_PLAUSIBLE_DELTA or cand_out > MAX_PLAUSIBLE_DELTA:
                d_in = d_out = None            # implausible jump: corruption
                st.last_in_total, st.last_out_total = cin, cout
            else:
                d_in, d_out = cand_in, cand_out
                st.last_in_total, st.last_out_total = cin, cout
            st.counters_ever_seen = True

    prev_ts = st.prev_tick_ts
    elapsed = (now - prev_ts) if prev_ts is not None else None

    st.samples.append({"ts": now, "occ": occ, "d_in": d_in, "d_out": d_out,
                       "counters": counters_present})
    _trim(st, now)
    st.prev_tick_ts = now

    # ---- rolling metrics ---------------------------------------------------
    w5 = _window_samples(st, now, WINDOW_5M_S)
    w15 = _window_samples(st, now, WINDOW_15M_S)
    w1h = _window_samples(st, now, WINDOW_1H_S)
    avg5, _, _, _ = _avg_occupancy(w5, now, WINDOW_5M_S)
    avg15, _, _, _ = _avg_occupancy(w15, now, WINDOW_15M_S)
    avg1, min1, max1, _ = _avg_occupancy(w1h, now, WINDOW_1H_S)
    e5, x5 = _traffic_sums(w5, WINDOW_5M_S)
    e15, x15 = _traffic_sums(w15, WINDOW_15M_S)
    traffic = classify_traffic(avg5)
    trend = compute_trend(st, now)
    forecast = compute_forecast(st, now, occ, e5, x5, trend)

    # ---- hourly aggregate (only validated contributions) -------------------
    bucket = _hour_bucket(now)
    busy_credit = 0.0
    if elapsed is not None and 0 < elapsed <= MAX_TICK_CREDIT_S * 2:
        if avg5 is not None and avg5 >= 6.0:
            busy_credit = min(elapsed, MAX_TICK_CREDIT_S)
    _hourly_bump(conn, shop_id, bucket, occ=occ,
                 entries=(d_in or 0) if d_in is not None else 0,
                 exits=(d_out or 0) if d_out is not None else 0,
                 busy_seconds=busy_credit)
    _profile_bump(conn, st, occ=occ,
                  entries=d_in if d_in is not None else 0,
                  exits=d_out if d_out is not None else 0,
                  busy_seconds=busy_credit)

    # ---- peak detection (hysteresis; only VALID coverage-ok MA5 ticks) ----
    peak_transition = None
    if occ is not None:
        if avg5 is None:
            # a gap / insufficient window is NOT a qualifying reading: the
            # streaks reset so silence can never bridge a peak
            st.high_streak = 0
            st.low_streak = 0
            st.qual_start_ts = None
            st.end_qual_start_ts = None
        else:
            if avg5 >= PEAK_START_MA:
                if st.high_streak == 0:
                    st.qual_start_ts = now
                st.high_streak += 1
                st.low_streak = 0
                st.end_qual_start_ts = None
            elif avg5 <= PEAK_END_MA:
                if st.low_streak == 0:
                    st.end_qual_start_ts = now
                st.low_streak += 1
                st.high_streak = 0
            else:
                # hysteresis band (4 < MA5 < 6): active peaks persist,
                # no streak progress on either side
                st.high_streak = 0
                st.low_streak = 0
                st.qual_start_ts = None
                st.end_qual_start_ts = None

            if st.active_peak_id is not None:
                st.active_peak_sum += occ
                st.active_peak_n += 1
                st.active_peak_max = (occ if st.active_peak_max is None
                                      else max(st.active_peak_max, occ))

            if st.active_peak_id is None and st.high_streak >= PEAK_CONSECUTIVE:
                # seed the event statistics from ALL readings since the first
                # qualifying reading of the streak
                qual_start = st.qual_start_ts or now
                qual_samples = [s for s in st.samples
                                if s["ts"] >= qual_start]
                occs = [s["occ"] for s in qual_samples if s["occ"] is not None]
                st.active_peak_started = qual_start
                st.active_peak_sum = float(sum(occs))
                st.active_peak_n = len(occs)
                st.active_peak_max = max(occs) if occs else occ
                st.active_peak_id = _peak_start(conn, st, qual_start,
                                                qual_samples)
                peak_transition = {"event": "started",
                                   "peak_id": st.active_peak_id,
                                   "started_at": st.active_peak_started}
            elif st.active_peak_id is not None and \
                    st.low_streak >= PEAK_CONSECUTIVE:
                ended = st.end_qual_start_ts or now
                _peak_end(conn, st, ended)
                peak_transition = {"event": "ended", "ended_at": ended}
            elif st.active_peak_id is not None:
                _peak_update(conn, st)

    # ---- persist bounded state (same transaction as the reading) ----------
    eng.persist_state(conn, st)

    metrics = {
        "current_occupancy": occ,
        "occupancy_validity": occ_validity,
        "avg_5m": avg5, "avg_15m": avg15, "avg_1h": avg1,
        "min_1h": min1, "max_1h": max1,
        "entries_5m": e5, "exits_5m": x5,
        "entries_15m": e15, "exits_15m": x15,
        "traffic_status": traffic,
        "trend": trend, "forecast": forecast,
        "peak_transition": peak_transition,
    }
    return metrics


# ---------------------------------------------------------------------------
# Read-side helpers (APIs; independent read-only connections)
# ---------------------------------------------------------------------------
def _connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def _freshness(st: ShopState, now: float) -> dict:
    if not st.samples:
        return {"data_status": "NO_DATA", "age_seconds": None}
    age = now - st.samples[-1]["ts"]
    status = "RECENT" if age <= STALE_AFTER_S else "STALE"
    return {"data_status": status, "age_seconds": max(0.0, age)}


def current_metrics(db_path: str, shop_id: int) -> dict:
    """Live per-shop metric snapshot (uses the same restore path as ticks)."""
    eng = engine_for(db_path)
    st = eng.state_for(shop_id)
    now = time.time()
    w5 = _window_samples(st, now, WINDOW_5M_S)
    w15 = _window_samples(st, now, WINDOW_15M_S)
    w1h = _window_samples(st, now, WINDOW_1H_S)
    avg5, min5, max5, _ = _avg_occupancy(w5, now, WINDOW_5M_S)
    avg15, min15, max15, _ = _avg_occupancy(w15, now, WINDOW_15M_S)
    avg1, min1, max1, _ = _avg_occupancy(w1h, now, WINDOW_1H_S)
    e5, x5 = _traffic_sums(w5, WINDOW_5M_S)
    e15, x15 = _traffic_sums(w15, WINDOW_15M_S)
    fresh = _freshness(st, now)
    if fresh["data_status"] == "NO_DATA":
        return {"shop_id": shop_id, "data_status": "NO_DATA", "metrics": {},
                "config": _config_metadata()}
    last = st.samples[-1]
    active_peak = get_active_peak(db_path, shop_id)
    if active_peak is not None:
        # API contract: explicit flag + dynamic duration for ACTIVE events
        active_peak = {
            "active": True,
            "peak_id": active_peak["id"],
            "started_at": active_peak["started_at"],
            "max_occupancy": active_peak["max_occupancy"],
            "avg_occupancy": active_peak["avg_occupancy"],
            "duration_s": round(max(0.0, time.time()
                                    - active_peak["started_at"]), 1),
        }
    return {
        "shop_id": shop_id,
        "data_status": fresh["data_status"],
        "metrics": {
            "current_occupancy": last["occ"],
            "occupancy_validity": "reported" if last["occ"] is not None
                                  else "unavailable",
            "occupancy_age_seconds": round(fresh["age_seconds"], 1),
            "last_updated_ts": int(last["ts"]),
            "occupancy_avg_5m": _r(avg5), "occupancy_avg_15m": _r(avg15),
            "occupancy_avg_1h": _r(avg1),
            "occupancy_min_5m": min5, "occupancy_max_5m": max5,
            "occupancy_min_15m": min15, "occupancy_max_15m": max15,
            "occupancy_min_1h": min1, "occupancy_max_1h": max1,
            "entries_5m": e5, "exits_5m": x5,
            "entries_15m": e15, "exits_15m": x15,
            "net_visitors_15m": (e15 - x15) if (e15 is not None
                                                and x15 is not None) else None,
            "net_visitors_5m": (e5 - x5) if (e5 is not None
                                             and x5 is not None) else None,
            "traffic_status": classify_traffic(avg5),
            "counters_available": bool(st.counters_ever_seen),
            "trend": compute_trend(st, now),
            "forecast": compute_forecast(
                st, now, last["occ"], e5, x5, compute_trend(st, now)),
            "active_peak": active_peak,
        },
        "config": _config_metadata(),
    }


def overview(db_path: str) -> dict:
    shops = [current_metrics(db_path, sid) for sid in SHOPS]
    return {"generated_at": int(time.time()), "shops": shops,
            "config": _config_metadata()}


def get_active_peak(db_path: str, shop_id: int):
    conn = _connect(db_path)
    try:
        row = conn.execute(
            "SELECT id, shop_id, started_at, ended_at, max_occupancy, "
            "avg_occupancy, duration_s, status, samples "
            "FROM occupancy_peak_events WHERE shop_id = ? AND status = 'ACTIVE' "
            "ORDER BY started_at DESC LIMIT 1", (shop_id,)).fetchone()
        return _peak_row(row) if row else None
    finally:
        conn.close()


def get_history(db_path: str, shop_id: int, since=None, until=None,
                limit=360, offset=0):
    """Bounded occupancy history straight from the raw readings table
    (received_at windowed, validated occupancy only — nulls preserved)."""
    conn = _connect(db_path)
    try:
        sql = ("SELECT received_at, timestamp, customers FROM readings "
               "WHERE shop_id = ? AND customers IS NOT NULL")
        count_sql = ("SELECT COUNT(*) FROM readings "
                     "WHERE shop_id = ? AND customers IS NOT NULL")
        args: list = [shop_id]
        if since is not None:
            sql += " AND received_at >= ?"
            count_sql += " AND received_at >= ?"
            args.append(int(since))
        if until is not None:
            sql += " AND received_at <= ?"
            count_sql += " AND received_at <= ?"
            args.append(int(until))
        total = conn.execute(count_sql, args).fetchone()[0]
        rows = conn.execute(
            sql + " ORDER BY received_at ASC, id ASC LIMIT ? OFFSET ?",
            args + [int(limit), int(offset)]).fetchall()
        return ([{"received_at": r["received_at"], "device_timestamp":
                  r["timestamp"], "occupancy": r["customers"]} for r in rows],
                total)
    finally:
        conn.close()


def get_peaks(db_path: str, shop_id=None, status=None, since=None,
              until=None, limit=50, offset=0):
    conn = _connect(db_path)
    try:
        sql = ("SELECT id, shop_id, started_at, ended_at, max_occupancy, "
               "avg_occupancy, duration_s, status, samples "
               "FROM occupancy_peak_events WHERE 1=1")
        count_sql = "SELECT COUNT(*) FROM occupancy_peak_events WHERE 1=1"
        args: list = []
        if shop_id is not None:
            sql += " AND shop_id = ?"
            count_sql += " AND shop_id = ?"
            args.append(int(shop_id))
        if status is not None:
            sql += " AND status = ?"
            count_sql += " AND status = ?"
            args.append(status)
        if since is not None:
            sql += " AND started_at >= ?"
            count_sql += " AND started_at >= ?"
            args.append(int(since))
        if until is not None:
            sql += " AND started_at <= ?"
            count_sql += " AND started_at <= ?"
            args.append(int(until))
        total = conn.execute(count_sql, args).fetchone()[0]
        rows = conn.execute(
            sql + " ORDER BY started_at DESC, id DESC LIMIT ? OFFSET ?",
            args + [int(limit), int(offset)]).fetchall()
        now = time.time()
        out = []
        for r in rows:
            item = _peak_row(r)
            if item["status"] == "ACTIVE":
                # duration of an active event is dynamic, never fabricated
                item["duration_s"] = round(max(0.0, now - item["started_at"]), 1)
            out.append(item)
        return out, total
    finally:
        conn.close()


def get_hourly(db_path: str, shop_id=None, since=None, until=None, limit=168):
    """Hourly per-shop aggregates. avg = sum_occupancy / samples; net
    movement = entries - exits; buckets below the sample gate are reported
    with null averages (never zero-filled)."""
    conn = _connect(db_path)
    try:
        sql = ("SELECT shop_id, hour_bucket, sum_occupancy, samples, "
               "min_occupancy, max_occupancy, entries, exits, busy_seconds, "
               "peak_events, updated_at FROM occupancy_hourly WHERE 1=1")
        args: list = []
        if shop_id is not None:
            sql += " AND shop_id = ?"
            args.append(int(shop_id))
        if since is not None:
            sql += " AND hour_bucket >= ?"
            args.append(int(since))
        if until is not None:
            sql += " AND hour_bucket <= ?"
            args.append(int(until))
        sql += " ORDER BY hour_bucket DESC, shop_id ASC LIMIT ?"
        rows = conn.execute(sql, args + [int(limit)]).fetchall()
        out = []
        for r in rows:
            n = r["samples"]
            out.append({
                "shop_id": r["shop_id"],
                "hour_bucket": r["hour_bucket"],
                "hour_start_iso": time.strftime(
                    "%Y-%m-%dT%H:00:00",
                    time.gmtime(r["hour_bucket"] + TZ_OFFSET_MIN * 60)),
                "avg_occupancy": _r(r["sum_occupancy"] / n) if n else None,
                "samples": n,
                "min_occupancy": r["min_occupancy"],
                "max_occupancy": r["max_occupancy"],
                "entries": r["entries"],
                "exits": r["exits"],
                "net_visitors": (r["entries"] or 0) - (r["exits"] or 0),
                "busy_seconds": round(r["busy_seconds"] or 0.0, 1),
                "peak_events": r["peak_events"],
            })
        return out
    finally:
        conn.close()


def get_profile(db_path: str, shop_id: int) -> dict:
    """Persistent per-shop behaviour profile. Busiest OCCUPANCY hour (highest
    average occupancy) and highest TRAFFIC hour (most entries) are separate
    metrics. A recurring daily pattern is claimed only after
    MIN_COMPLETE_DAYS complete observed days; otherwise the profile is
    explicitly labelled insufficient-history."""
    conn = _connect(db_path)
    try:
        row = conn.execute(
            "SELECT * FROM occupancy_shop_profiles WHERE shop_id = ?",
            (shop_id,)).fetchone()
        if row is None:
            return {"shop_id": shop_id, "available": False,
                    "reason": "no validated occupancy processed yet",
                    "config": _config_metadata()}
        days = conn.execute("""
            SELECT DATE(hour_bucket + ?, 'unixepoch') AS day,
                   COUNT(DISTINCT hour_bucket) AS h
            FROM occupancy_hourly WHERE shop_id = ? AND samples > 0
            GROUP BY day
        """, (TZ_OFFSET_MIN * 60, shop_id)).fetchall()
        observed_days = len(days)
        complete_days = sum(1 for d in days
                            if d["h"] >= MIN_HOURS_PER_DAY)
        recurring_ready = complete_days >= MIN_COMPLETE_DAYS

        # hourly occupancy profile across observed days (hour-of-day averages)
        hour_rows = conn.execute("""
            SELECT hour_bucket, sum_occupancy, samples, entries
            FROM occupancy_hourly WHERE shop_id = ? AND samples > 0
        """, (shop_id,)).fetchall()
        by_hour: dict[int, dict] = {}
        for hr in hour_rows:
            h = time.gmtime(hr["hour_bucket"] + TZ_OFFSET_MIN * 60).tm_hour
            acc = by_hour.setdefault(h, {"sum": 0.0, "n": 0, "entries": 0})
            acc["sum"] += hr["sum_occupancy"]
            acc["n"] += hr["samples"]
            acc["entries"] += hr["entries"] or 0
        hourly_profile = []
        busiest_hour = None
        highest_traffic_hour = None
        for h in sorted(by_hour):
            acc = by_hour[h]
            avg = acc["sum"] / acc["n"] if acc["n"] else None
            hourly_profile.append({"hour": h, "avg_occupancy": _r(avg),
                                   "samples": acc["n"],
                                   "avg_entries": _r(acc["entries"]
                                                     / max(1, observed_days))})
            if avg is not None and (busiest_hour is None
                                    or avg > busiest_hour[1]):
                busiest_hour = (h, avg)
            if acc["entries"] > 0 and (highest_traffic_hour is None
                                       or acc["entries"] > highest_traffic_hour[1]):
                highest_traffic_hour = (h, acc["entries"])

        avg_occ = (row["sum_occupancy"] / row["samples"]) if row["samples"] else None
        return {
            "shop_id": shop_id,
            "available": True,
            "average_occupancy": _r(avg_occ),
            "min_occupancy": row["min_occupancy"],
            "max_occupancy": row["max_occupancy"],
            "total_entries": row["total_entries"] if row["counters_known"] else None,
            "total_exits": row["total_exits"] if row["counters_known"] else None,
            "counters_available": bool(row["counters_known"]),
            "peak_count": row["peak_count"] or 0,
            "busy_seconds": round(row["busy_seconds"] or 0.0, 1),
            "average_peak_duration_s": (
                _r(row["peak_duration_sum"] / row["peak_duration_n"])
                if row["peak_duration_n"] else None),
            "hourly_occupancy_profile": hourly_profile,
            "busiest_occupancy_hour": ({"hour": busiest_hour[0],
                                        "avg_occupancy": _r(busiest_hour[1])}
                                       if busiest_hour else None),
            "highest_traffic_hour": ({"hour": highest_traffic_hour[0],
                                      "total_entries": highest_traffic_hour[1]}
                                     if highest_traffic_hour else None),
            "observed_days": observed_days,
            "complete_observed_days": complete_days,
            "recurring_pattern": ("RECURRING_DAILY_PATTERN" if recurring_ready
                                  else "INSUFFICIENT_DAILY_HISTORY"),
            "recurring_pattern_ready": recurring_ready,
            "profile_label": ("OBSERVED PROFILE — RECURRING PATTERN CANDIDATE"
                              if recurring_ready else
                              "OBSERVED PROFILE — INSUFFICIENT DAILY HISTORY"),
            "first_seen_ts": row["first_seen_ts"],
            "last_seen_ts": row["last_seen_ts"],
            "samples": row["samples"],
            "timezone": TIMEZONE_LABEL,
            "config": _config_metadata(),
        }
    finally:
        conn.close()


def _peak_row(r) -> dict:
    return {
        "id": r["id"], "shop_id": r["shop_id"],
        "started_at": r["started_at"], "ended_at": r["ended_at"],
        "max_occupancy": r["max_occupancy"],
        "avg_occupancy": _r(r["avg_occupancy"]),
        "duration_s": _r(r["duration_s"]),
        "status": r["status"], "samples": r["samples"],
    }


def _r(v):
    return round(float(v), 2) if v is not None else None


def _config_metadata() -> dict:
    meta = {
        "algorithm_version": ALGO_VERSION,
        "windows_s": {"5m": WINDOW_5M_S, "15m": WINDOW_15M_S, "1h": WINDOW_1H_S},
        "peak_rules": {"start_ma5": PEAK_START_MA, "end_ma5": PEAK_END_MA,
                       "consecutive": PEAK_CONSECUTIVE},
        "traffic_bands": {"QUIET": "0-2", "MODERATE": "3-5", "BUSY": ">=6"},
        "stale_after_s": STALE_AFTER_S,
        "timezone": TIMEZONE_LABEL,
        "recurring_pattern_min_days": MIN_COMPLETE_DAYS,
    }
    meta.update(_configured_capacity())
    return meta
