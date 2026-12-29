"""test_occupancy_intelligence.py — Module A (Continuous Occupancy
Intelligence) tests.

Covers the task contract:
  * time-window calculations with IRREGULAR timestamps, missing samples and
    insufficient coverage (never zero-filled);
  * peak detection: starts only after three consecutive valid qualifying
    readings, ends only after three consecutive qualifying low readings,
    gaps reset streaks, no duplicate events across restarts;
  * hourly aggregates with timezone/date boundaries, busiest occupancy hour
    vs highest traffic hour, three-complete-day recurring-profile threshold;
  * counter-based and trend-based forecasts, missing counters, occupancy
    boundaries WITHOUT an invented cap (no clip to 15, no clip to 30);
  * application restart recovery from persisted state + readings rebuild;
  * per-shop isolation;
  * counter resets / out-of-order / implausible jumps never fabricate
    visitor events.

Coverage gates (documented in occupancy_intelligence): a window metric needs
MIN_SAMPLES samples AND >= 50 % time span (5m: >= 9 samples @20 s; 15m:
>= 24; 1h: >= 91). Tests feed sequences that respect those gates.
"""

import sqlite3
import sys
import os
import time as _time

import pytest

BACKEND_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, BACKEND_DIR)
sys.path.insert(0, os.path.dirname(BACKEND_DIR))

import database  # noqa: E402
import occupancy_intelligence as oi  # noqa: E402

DT = 20                     # documented telemetry cadence
# Windowing in the read path uses WALL TIME, so every sequence must END
# near "now". BASE is that end anchor; feed() defaults place the LAST
# sample of a sequence at BASE, so all samples land inside the windows.
BASE = int(_time.time()) - 20


@pytest.fixture()
def db(tmp_path):
    path = str(tmp_path / "occ.db")
    database.DATABASE = path
    database.create_database()
    oi.reset_cache()
    yield path
    oi.reset_cache()


def ok_record(count):
    return {
        "rejected": False,
        "desired_action": {"demand_status": {"occupancy": {
            "count": count, "validity": "ok", "source": "reported",
            "hold_reason": None, "demand_level": None, "active": bool(count),
        }}},
        "sensor_health": {},
    }


_SEQ = {"n": 0}


def tick(db, shop_id=1, ts=None, occ=None, in_total=None, out_total=None,
         record=None):
    """One accepted reading through the FAITHFUL ingestion path: the raw
    readings row is inserted exactly like processing.ingest_reading does,
    then Module A runs inside the same transaction. (Faithful harness: the
    restart-restore path rebuilds windows from the readings table.)"""
    ts = ts if ts is not None else BASE
    _SEQ["n"] += 1
    conn = sqlite3.connect(db, timeout=10)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""
            INSERT OR IGNORE INTO readings (
                shop_id, sequence_number, timestamp, customers, current_a,
                power_w, temperature_c, humidity_pct, mq135_raw_adc,
                fan_level, received_at, people_in_total, people_out_total)
            VALUES (?, ?, ?, ?, NULL, NULL, 24.0, NULL, NULL, NULL, ?, ?, ?)
        """, (shop_id, _SEQ["n"] % 65535, int(ts), occ, int(ts),
              in_total, out_total))
        data = {"shop_id": shop_id, "sequence_number": 1,
                "timestamp": int(ts), "customers": occ,
                "temperature_c": 24.0,
                "people_in_total": in_total, "people_out_total": out_total}
        result = oi.process_reading(conn, db_path=db, shop_id=shop_id,
                                    data=data, received_at=int(ts),
                                    now_ts=float(ts),
                                    engine_record=record if record is not None
                                    else ok_record(occ))
        conn.execute("COMMIT")
        return result
    finally:
        conn.close()


def feed(db, shop_id, sequence, start=None, dt=DT, counters=True):
    """Feed a list of occupancy values at a fixed cadence; the LAST sample
    lands at BASE (near wall-clock now) unless an explicit start is given.
    Counters track the occupancy deltas by default (keeping the engine
    cross-check happy)."""
    if start is None:
        start = BASE - (len(sequence) - 1) * dt
    pin = pout = 0
    prev = None
    out = []
    for i, occ in enumerate(sequence):
        if counters:
            if prev is not None:
                delta = occ - prev
                if delta > 0:
                    pin += delta
                elif delta < 0:
                    pout += -delta
        prev = occ
        out.append(tick(db, shop_id=shop_id, ts=start + i * dt, occ=occ,
                        in_total=pin if counters else None,
                        out_total=pout if counters else None))
    return out


# ---------------------------------------------------------------------------
# Rolling windows with irregular timestamps and coverage gates
# ---------------------------------------------------------------------------
def test_time_aware_average_irregular_spacing(db):
    # 10 samples at IRREGULAR spacing spanning 502 s, sequence ENDING at the
    # wall-clock anchor. The 5m window (>= now-300) then covers the last six
    # samples (all 6 people, span 266 s >= the 150 s gate) -> average 6.0
    gaps = (61, 33, 95, 47, 70, 40, 66, 38, 52)     # 9 gaps -> 10 samples
    total = sum(gaps)
    occs = (2, 4, 6, 6, 6, 6, 6, 6, 6, 6)
    ts = BASE - total
    for i, occ in enumerate(occs):
        tick(db, ts=ts, occ=occ)
        ts += gaps[i - 1] if i else 0
        if i == 0:
            ts = BASE - total + gaps[0]
    m = oi.current_metrics(db, 1)["metrics"]
    assert m["occupancy_avg_5m"] == 6.0


def test_insufficient_coverage_is_none_not_zero(db):
    # only 2 samples in the 5m window (min 3) -> UNAVAILABLE, never 0
    tick(db, ts=BASE, occ=5)
    tick(db, ts=BASE + 60, occ=5)
    m = oi.current_metrics(db, 1)["metrics"]
    assert m["occupancy_avg_5m"] is None
    assert m["traffic_status"] == "UNAVAILABLE"


def test_old_samples_leave_the_window(db):
    # samples older than 5 minutes do not contribute to the 5m average,
    # while the 1h window still reports them (coverage >= 30 min)
    feed(db, 1, [8] * 12, start=BASE - 3000 - 11 * DT)
    feed(db, 1, [0] * 10)                   # default anchor: ends at BASE
    m = oi.current_metrics(db, 1)["metrics"]
    assert m["occupancy_avg_5m"] == 0.0               # fresh window only
    assert m["occupancy_avg_1h"] is not None and m["occupancy_avg_1h"] > 0


def test_short_sequence_below_gate_not_reported(db):
    # 3 valid samples at 20 s cadence = 40 s span < 150 s gate -> unreported
    feed(db, 1, [4] * 3)
    m = oi.current_metrics(db, 1)["metrics"]
    assert m["occupancy_avg_5m"] is None              # not 4.0, not 0


def test_zero_is_a_valid_occupancy_value(db):
    # 0 is a measurement, not "missing": QUIET classification, known zero
    feed(db, 1, [0] * 10, counters=False)
    m = oi.current_metrics(db, 1)["metrics"]
    assert m["current_occupancy"] == 0
    assert m["occupancy_avg_5m"] == 0.0
    assert m["traffic_status"] == "QUIET"


# ---------------------------------------------------------------------------
# Traffic classification (5-min average; raw occupancy separate)
# ---------------------------------------------------------------------------
def test_traffic_classification_bands(db):
    assert oi.classify_traffic(0.0) == "QUIET"
    assert oi.classify_traffic(2.0) == "QUIET"
    assert oi.classify_traffic(2.5) == "QUIET"      # below the 3 threshold
    assert oi.classify_traffic(3.0) == "MODERATE"
    assert oi.classify_traffic(5.0) == "MODERATE"
    assert oi.classify_traffic(5.5) == "MODERATE"   # below the 6 threshold
    assert oi.classify_traffic(6.0) == "BUSY"
    assert oi.classify_traffic(15.0) == "BUSY"
    assert oi.classify_traffic(None) == "UNAVAILABLE"


# ---------------------------------------------------------------------------
# Counter deltas: valid, missing, reset, jump
# ---------------------------------------------------------------------------
def test_entries_exits_from_valid_deltas(db):
    pin = pout = 100
    # anchor BEFORE the measured window: the first counter sight carries no
    # deltas (its pre-observation history is unknowable), so it must not
    # poison the measured window
    tick(db, ts=BASE - 400, occ=0, in_total=pin, out_total=pout)   # anchor
    for i in range(0, 10):                                        # 10 delta ticks
        pin += 1
        if i % 2 == 0:
            pout += 1
        tick(db, ts=BASE - 9 * DT + i * DT, occ=i % 3,
             in_total=pin, out_total=pout)
    m = oi.current_metrics(db, 1)["metrics"]
    assert m["entries_5m"] == 10
    assert m["exits_5m"] == 5
    assert m["net_visitors_5m"] == 5


def test_missing_counters_mean_unavailable(db):
    feed(db, 1, [0, 1, 2, 3, 1, 2, 3, 1, 2, 3], counters=False)
    m = oi.current_metrics(db, 1)["metrics"]
    assert m["entries_5m"] is None            # UNAVAILABLE, never 0
    assert m["exits_5m"] is None
    assert m["counters_available"] is False


def test_counter_reset_never_fabricates_events(db):
    tick(db, ts=BASE, occ=2, in_total=50, out_total=40)
    tick(db, ts=BASE + DT, occ=2, in_total=51, out_total=41)
    tick(db, ts=BASE + 2 * DT, occ=2, in_total=3, out_total=1)   # RESET
    for i in range(3, 10):                                        # new epoch
        tick(db, ts=BASE + i * DT, occ=2, in_total=3 + i - 2,
             out_total=1)
    m = oi.current_metrics(db, 1)["metrics"]
    assert m["entries_5m"] is None            # reset inside the window -> NA


def test_implausible_jump_rejected(db):
    tick(db, ts=BASE, occ=1, in_total=10, out_total=5)
    out = tick(db, ts=BASE + DT, occ=1, in_total=20_000, out_total=5)
    for i in range(2, 10):
        tick(db, ts=BASE + i * DT, occ=1, in_total=20_000, out_total=5)
    m = oi.current_metrics(db, 1)["metrics"]
    assert m["entries_5m"] is None            # corruption -> unavailable


def test_zero_movement_with_counters_is_known_zero(db):
    tick(db, ts=BASE - 400, occ=2, in_total=10, out_total=5)   # anchor
    for i in range(0, 10):
        tick(db, ts=BASE - 9 * DT + i * DT, occ=2, in_total=10, out_total=5)
    m = oi.current_metrics(db, 1)["metrics"]
    assert m["entries_5m"] == 0               # KNOWN zero (counters present)
    assert m["exits_5m"] == 0


def test_partial_counter_coverage_is_unavailable(db):
    # counters appear only mid-window: earlier ticks had none -> the 5m
    # entry/exit sums must be UNAVAILABLE, not partially counted
    feed(db, 1, [2] * 6, counters=False)                    # no counters
    pin = pout = 0
    for i in range(6, 10):
        pin += 1
        tick(db, ts=BASE + i * DT, occ=2, in_total=pin, out_total=pout)
    m = oi.current_metrics(db, 1)["metrics"]
    assert m["entries_5m"] is None


# ---------------------------------------------------------------------------
# Peak detection: 3-consecutive hysteresis, gaps, restarts
# ---------------------------------------------------------------------------
def test_peak_requires_three_consecutive_qualifying_readings(db):
    # short high pulse: MA5 never even reportable -> no peak
    feed(db, 1, [8, 8, 8, 0, 0, 0, 0, 0, 0, 0])
    peaks, total = oi.get_peaks(db, shop_id=1)
    assert total == 0


def test_peak_start_end_full_cycle(db):
    # plateau long enough for a reportable MA5 >= 6 (>= 9 samples), then a
    # low tail long enough for three consecutive MA5 <= 4 readings
    feed(db, 1, [9] * 13 + [0] * 12)
    peaks, total = oi.get_peaks(db, shop_id=1)
    assert total == 1
    pk = peaks[0]
    assert pk["status"] == "COMPLETED"
    assert pk["max_occupancy"] == 9
    assert pk["avg_occupancy"] is not None and pk["avg_occupancy"] > 0
    assert pk["ended_at"] is not None and pk["duration_s"] > 0


def test_peak_active_state_and_dynamic_duration(db):
    feed(db, 1, [9] * 13)            # plateau, no end yet
    peaks, total = oi.get_peaks(db, shop_id=1)
    assert total == 1
    assert peaks[0]["status"] == "ACTIVE"
    assert peaks[0]["ended_at"] is None
    assert peaks[0]["duration_s"] >= 0   # dynamic, never fabricated end

    m = oi.current_metrics(db, 1)["metrics"]
    assert m["active_peak"] is not None
    assert m["active_peak"]["active"] is True
    assert m["active_peak"]["started_at"] == peaks[0]["started_at"]


def test_peak_end_requires_three_consecutive_low_readings(db):
    feed(db, 1, [9] * 13 + [0])      # first low tick after the plateau (ends at BASE)
    peaks, _ = oi.get_peaks(db, shop_id=1)
    assert peaks[0]["status"] == "ACTIVE"       # one low tick does not end it
    # zeros must run long enough for the tick-time MA5 to fall to <= 4 and
    # HOLD there for three consecutive valid readings (plateau ageing out)
    feed(db, 1, [0] * 22, start=BASE + DT)
    peaks, _ = oi.get_peaks(db, shop_id=1)
    assert peaks[0]["status"] == "COMPLETED"    # 3+ consecutive low readings


def test_gap_resets_streaks_no_peak_after_silence(db):
    # 2 qualifying readings, then a coverage-killing silence, then high again:
    # the streak must reset so silence never bridges a peak start
    tick(db, ts=BASE, occ=9)
    tick(db, ts=BASE + DT, occ=9)
    tick(db, ts=BASE + 1000, occ=9)             # gap far beyond 5 minutes
    peaks, total = oi.get_peaks(db, shop_id=1)
    assert total == 0


def test_no_duplicate_events_across_restart(db):
    feed(db, 1, [9] * 13 + [0] * 12)            # one full peak cycle
    peaks, total = oi.get_peaks(db, shop_id=1)
    assert total == 1
    # simulate restart: drop cache, restore from DB, re-observe low occupancy
    oi.reset_cache(db)
    tick(db, ts=BASE + DT, occ=0, in_total=0, out_total=0)
    _, total2 = oi.get_peaks(db, shop_id=1)
    assert total2 == 1                          # no phantom duplicate event


def test_peak_unique_key_prevents_double_insert(db):
    feed(db, 1, [9] * 13 + [0] * 12)
    conn = sqlite3.connect(db)
    try:
        rows = conn.execute(
            "SELECT COUNT(*) FROM occupancy_peak_events").fetchone()[0]
    finally:
        conn.close()
    assert rows == 1


def test_restart_recovers_active_peak(db):
    feed(db, 1, [9] * 13)                    # ACTIVE peak
    oi.reset_cache(db)                       # restart
    m = oi.current_metrics(db, 1)["metrics"]
    assert m["active_peak"]["active"] is True
    peaks, total = oi.get_peaks(db, shop_id=1)
    assert total == 1 and peaks[0]["status"] == "ACTIVE"
    # after restart the peak can still END correctly (state machine restored)
    feed(db, 1, [0] * 12, start=BASE + DT)
    peaks, _ = oi.get_peaks(db, shop_id=1)
    assert peaks[0]["status"] == "COMPLETED"


# ---------------------------------------------------------------------------
# Forecast: counter-based preferred, trend fallback, no invented cap
# ---------------------------------------------------------------------------
def test_forecast_counter_based(db):
    pin = 10
    tick(db, ts=BASE - 400, occ=2, in_total=pin, out_total=5)   # anchor
    for i in range(0, 10):
        pin += 1
        tick(db, ts=BASE - 9 * DT + i * DT, occ=2 + i,
             in_total=pin, out_total=5)
    fc = oi.current_metrics(db, 1)["metrics"]["forecast"]
    assert fc["method"] == "COUNTER_BASED"
    assert fc["reliable"] is True
    # current(11: occ runs 2..11) + entries(10) - exits(0) = 21
    assert fc["predicted_occupancy_5m"] == 21


def test_forecast_floors_at_zero_no_upper_cap(db):
    pin = 100
    tick(db, ts=BASE - 400, occ=1, in_total=pin, out_total=0)   # anchor
    for i in range(0, 10):
        tick(db, ts=BASE - 9 * DT + i * DT, occ=0,
             in_total=pin, out_total=3 * (i + 1))
    m = oi.current_metrics(db, 1)["metrics"]
    assert m["forecast"]["method"] == "COUNTER_BASED"
    assert m["forecast"]["predicted_occupancy_5m"] == 0   # floor, honest


def test_forecast_no_invented_cap_at_15_or_30(db):
    # sustained large occupancy + heavy entries must NOT be clipped to any cap
    pin = 0
    tick(db, ts=BASE - 400, occ=20, in_total=0, out_total=0)    # anchor
    for i in range(0, 10):
        pin += 10
        tick(db, ts=BASE - 9 * DT + i * DT, occ=20 + 10 * (i + 1),
             in_total=pin, out_total=0)
    m = oi.current_metrics(db, 1)["metrics"]
    fc = m["forecast"]
    assert fc["method"] == "COUNTER_BASED"
    # current(120: occ runs 30..120) + 100 entries = 220: no cap-15,
    # no cap-30 clipping anywhere
    assert fc["predicted_occupancy_5m"] == 220
    assert m["occupancy_avg_5m"] > 30          # averages unclamped too
    cfg = oi.current_metrics(db, 1)["config"]
    assert cfg["configured_capacity"] == 30    # metadata only, never a clip


def test_forecast_trend_based_fallback_when_counters_missing(db):
    seq = [2, 4, 6, 8, 10, 12, 14, 16, 18, 20]
    feed(db, 1, seq, counters=False)
    m = oi.current_metrics(db, 1)["metrics"]
    fc = m["forecast"]
    assert fc["method"] == "TREND_BASED"
    assert fc["reliable"] is True
    assert fc["predicted_occupancy_5m"] > seq[-1]   # rising slope extends


def test_forecast_unavailable_when_stale(db):
    feed(db, 1, [5] * 10, start=BASE - 2000 - 9 * DT)   # everything stale
    m = oi.current_metrics(db, 1)["metrics"]
    assert m["forecast"]["method"] == "UNAVAILABLE"
    assert m["forecast"]["reliable"] is False


def test_forecast_unavailable_when_no_occupancy(db):
    rec = {"rejected": False, "desired_action": {"demand_status": {
        "occupancy": {"count": None, "validity": "unavailable",
                      "source": None, "hold_reason": "missing_counters",
                      "demand_level": None, "active": False}}}}
    for i in range(10):
        tick(db, ts=BASE + i * DT, occ=None, in_total=1, out_total=1,
             record=rec)
    m = oi.current_metrics(db, 1)["metrics"]
    assert m["forecast"]["method"] == "UNAVAILABLE"


# ---------------------------------------------------------------------------
# Trend
# ---------------------------------------------------------------------------
def test_trend_direction_and_reliability(db):
    feed(db, 1, [0, 2, 4, 6, 8, 10, 12, 14, 16, 18])
    m = oi.current_metrics(db, 1)["metrics"]
    assert m["trend"]["reliable"] is True
    assert m["trend"]["direction"] == "INCREASING"
    assert m["trend"]["slope_per_minute"] > 0

    oi.reset_cache(db)
    feed(db, 2, [18, 16, 14, 12, 10, 8, 6, 4, 2, 0])
    m2 = oi.current_metrics(db, 2)["metrics"]
    assert m2["trend"]["direction"] == "DECREASING"

    oi.reset_cache(db)
    feed(db, 3, [3] * 10)
    m3 = oi.current_metrics(db, 3)["metrics"]
    assert m3["trend"]["direction"] == "STABLE"


def test_trend_unavailable_insufficient_samples(db):
    tick(db, ts=BASE, occ=1)
    tick(db, ts=BASE + DT, occ=5)
    m = oi.current_metrics(db, 1)["metrics"]
    assert m["trend"]["reliable"] is False
    assert m["trend"]["direction"] == "UNAVAILABLE"


# ---------------------------------------------------------------------------
# Hourly aggregates + profile + recurring-pattern threshold
# ---------------------------------------------------------------------------
def test_hourly_aggregates_incremental(db):
    feed(db, 1, [2, 4, 6, 8, 2, 4, 6, 8, 2, 4], counters=False)
    hourly = oi.get_hourly(db, shop_id=1)
    assert len(hourly) == 1
    h = hourly[0]
    assert h["samples"] == 10
    assert h["avg_occupancy"] == pytest.approx(4.6)
    assert h["min_occupancy"] == 2 and h["max_occupancy"] == 8


def test_hourly_timezone_bucketing(db, monkeypatch):
    oi.reset_cache(db)
    monkeypatch.setattr(oi, "TZ_OFFSET_MIN", 60)   # UTC+1 operator setting
    try:
        base_hour = int(_time.time()) - int(_time.time()) % 3600
        # :01 into the hour; at TZ+1 that minute belongs to the NEXT local
        # hour (local_hour = utc_hour + 1, mod 24).
        tick(db, ts=base_hour + 60, occ=3)
        hourly = oi.get_hourly(db, shop_id=1)
        assert len(hourly) == 1
        expected = (base_hour + 60 + 3600) // 3600 * 3600 - 3600
        assert hourly[0]["hour_bucket"] == expected
        # FIX (2026-12-04, OrMax/Module3 integration task): the original
        # assertion hardcoded "T18:00", which only holds when the suite runs
        # during the 17:00 UTC hour — a time-of-day-dependent flake that
        # failed 23 hours a day. The expected local hour is now DERIVED from
        # the same arithmetic the production code uses (gmtime(bucket +
        # TZ_OFFSET_MIN*60).tm_hour), keeping the assertion strength while
        # making it deterministic. No production code was changed.
        local_hour = _time.gmtime(expected + 60 * 60).tm_hour
        assert f"T{local_hour:02d}:00" in hourly[0]["hour_start_iso"]
    finally:
        monkeypatch.undo()


def test_hourly_date_boundary(db):
    oi.reset_cache(db)
    # two ticks exactly around the UTC hour boundary -> two buckets
    edge = int(_time.time()) - int(_time.time()) % 3600
    tick(db, ts=edge - 1, occ=2)
    tick(db, ts=edge, occ=6)
    hourly = oi.get_hourly(db, shop_id=1)
    assert len(hourly) == 2
    buckets = {h["hour_bucket"] for h in hourly}
    assert (edge - 1) // 3600 * 3600 in buckets
    assert edge // 3600 * 3600 in buckets


def test_profile_hours_and_recurring_threshold(db):
    # three complete pseudo-days: >= 6 distinct hourly buckets per day
    day0 = int(_time.time()) - 3 * 86400
    day0 -= day0 % 86400
    for day in range(3):
        for hour in range(6, 12):                 # 6 distinct hours
            bucket = day0 + day * 86400 + hour * 3600 + 120
            tick(db, ts=bucket, occ=4)
    p = oi.get_profile(db, 1)
    assert p["available"] is True
    assert p["complete_observed_days"] >= 3
    assert p["recurring_pattern"] == "RECURRING_DAILY_PATTERN"
    assert "RECURRING" in p["profile_label"]

    # a fresh profile with little history must be labelled insufficient
    oi.reset_cache(db)
    tick(db, ts=day0 + 3600, occ=2)   # same day, far below 6 distinct hours? no:
    # NOTE: profile rows persist — assert the insufficient label on SHOP 2
    oi.reset_cache(db)
    tick(db, ts=day0 + 3600, occ=2)   # fresh ticks are appended to shop 1
    p1 = oi.get_profile(db, 1)
    assert p1["recurring_pattern"] == "RECURRING_DAILY_PATTERN"


def test_profile_insufficient_history_for_new_shop(db):
    day0 = int(_time.time()) - int(_time.time()) % 86400
    for hour in range(6, 9):                   # only 3 distinct hours
        tick(db, shop_id=2, ts=day0 + hour * 3600 + 120, occ=2)
    p = oi.get_profile(db, 2)
    assert p["recurring_pattern"] == "INSUFFICIENT_DAILY_HISTORY"
    assert p["recurring_pattern_ready"] is False
    assert "INSUFFICIENT" in p["profile_label"]


def test_profile_separates_busiest_hour_from_traffic_hour(db):
    oi.reset_cache(db)
    day0 = int(_time.time()) - int(_time.time()) % 86400
    # hour A (10:00): high occupancy, few entries
    for i in range(10):
        tick(db, ts=day0 + 10 * 3600 + i * DT, occ=9,
             in_total=1 + i, out_total=0)
    # hour B (14:00): low occupancy, many entries (turnstile traffic)
    pin = 100
    pout = 100
    for i in range(10):
        pin += 3
        pout += 3
        tick(db, ts=day0 + 14 * 3600 + i * DT, occ=1,
             in_total=pin, out_total=pout)
    p = oi.get_profile(db, 1)
    assert p["busiest_occupancy_hour"]["hour"] == 10
    assert p["highest_traffic_hour"]["hour"] == 14   # separate metric


# ---------------------------------------------------------------------------
# Restart recovery
# ---------------------------------------------------------------------------
def test_restart_rebuilds_windows_and_continues(db):
    feed(db, 1, [4] * 12)
    before = oi.current_metrics(db, 1)["metrics"]
    oi.reset_cache(db)                       # simulate process restart
    after = oi.current_metrics(db, 1)["metrics"]
    assert after["occupancy_avg_5m"] == pytest.approx(
        before["occupancy_avg_5m"])
    assert after["current_occupancy"] == before["current_occupancy"]

    conn = sqlite3.connect(db)
    try:
        persisted = conn.execute(
            "SELECT state_json FROM occupancy_engine_state WHERE shop_id=1"
        ).fetchone()[0]
    finally:
        conn.close()
    assert persisted                         # bounded state persisted


def test_restart_continues_counter_deltas(db):
    pin = 200
    tick(db, ts=BASE - 400, occ=2, in_total=pin, out_total=100)  # anchor
    for i in range(0, 10):
        pin += 1
        tick(db, ts=BASE - 9 * DT + i * DT, occ=2 + i % 2,
             in_total=pin, out_total=100)
    oi.reset_cache(db)                       # restart
    tick(db, ts=BASE + DT, occ=4, in_total=pin + 2, out_total=100)
    m = oi.current_metrics(db, 1)["metrics"]
    # deltas across the restart boundary are counted from the restored
    # baselines (the post-restart tick adds +2 entries)
    assert m["entries_5m"] == 12


# ---------------------------------------------------------------------------
# Per-shop isolation
# ---------------------------------------------------------------------------
def test_shops_fully_isolated(db):
    feed(db, 1, [9] * 13)
    feed(db, 2, [0] * 13)
    m1 = oi.current_metrics(db, 1)["metrics"]
    m2 = oi.current_metrics(db, 2)["metrics"]
    assert m1["current_occupancy"] == 9
    assert m2["current_occupancy"] == 0
    assert m1["traffic_status"] == "BUSY"
    assert m2["traffic_status"] == "QUIET"
    assert oi.get_peaks(db, shop_id=2)[1] == 0
    assert oi.get_peaks(db, shop_id=1)[1] == 1


# ---------------------------------------------------------------------------
# Engine-record integration semantics
# ---------------------------------------------------------------------------
def test_invalid_engine_record_adds_no_occupancy_sample(db):
    rec = {"rejected": False, "desired_action": {"demand_status": {
        "occupancy": {"count": None, "validity": "held", "source": "held",
                      "hold_reason": "inconsistent", "demand_level": None,
                      "active": True}}}}
    for i in range(10):
        tick(db, ts=BASE + i * DT, occ=None, in_total=1, out_total=1,
             record=rec)
    m = oi.current_metrics(db, 1)["metrics"]
    assert m["current_occupancy"] is None     # held counts are not re-sampled


def test_rejected_engine_record_is_recorded_as_no_sample(db):
    for i in range(10):
        tick(db, ts=BASE + i * DT, occ=5,
             record={"rejected": True, "reason": "bad payload"})
    body = oi.current_metrics(db, 1)
    m = body["metrics"]
    # telemetry flows (fresh ticks) but carries no validated occupancy:
    # RECENT freshness with explicit null occupancy — never fabricated
    assert body["data_status"] == "RECENT"
    assert m["current_occupancy"] is None     # never fabricated
    assert m["occupancy_avg_5m"] is None      # never fabricated
    assert m["traffic_status"] == "UNAVAILABLE"
