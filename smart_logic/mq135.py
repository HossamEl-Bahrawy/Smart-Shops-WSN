"""mq135.py — L1 MQ-135 pipeline (USL §8.3, E10c; binding MQ-135 v2 package contract).

Exact executed-package semantics (mq135_lib.py, run final_v2_20261012):
  b_short  = trailing median, 12 min (min_periods 10)
  b_long   = trailing median, 6 h   (context feature; min_periods 10)
  scale    = trailing median(|dev|) over 60 min / 0.6745, floored at 1 ADC count
             (min_periods 20) — the pre-registered 1-count MAD floor
  z        = dev / scale
  event    = |z| > k sustained across the ENTIRE trailing 2-min window AND hot now
             (k = 4 pre-registered; z-maxima are severity diagnostics, never the
             event decision)
  recovery = 5-min rolling median of |z| < 1
  validity = ok | warmup (first hour) | untrusted_gap (window > 50 % missing)

Claims bounded to the uncalibrated relative signal: no ppm/AQI/gas identity is
computable or emitted anywhere downstream (package forbidden_use honoured).
Shop mapping (Shop 1 only) is enforced by the engine, not here.
"""

from __future__ import annotations

from dataclasses import dataclass, field

VALIDITY_OK = "ok"
VALIDITY_WARMUP = "warmup"
VALIDITY_UNTRUSTED_GAP = "untrusted_gap"
VALIDITY_BURN_IN = "burn_in"


def _median(xs):
    if not xs:
        return None
    s = sorted(xs)
    n = len(s)
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2.0


@dataclass
class MQEvent:
    start_ts: float
    end_ts: float | None = None
    direction: str = "up"            # sign of peak z ('up'/'down')
    peak_z: float = 0.0
    peak_dev: float = 0.0
    recovered: bool = False
    recovery_s: float | None = None


@dataclass
class MQ135State:
    stream_start_ts: float | None = None
    samples: list = field(default_factory=list)      # (ts, adc)
    last_ts: float | None = None
    event_active: bool = False
    event: MQEvent | None = None
    events_closed: int = 0
    validity: str = VALIDITY_WARMUP
    last_z: float | None = None
    last_dev: float | None = None
    baseline_short: float | None = None
    baseline_long: float | None = None
    untrusted: bool = False


def _trim(samples, ts, window_s):
    while samples and (ts - samples[0][0]) > window_s:
        samples.pop(0)


def process_mq135(st: MQ135State, adc: int | None, now: float, cfg) -> dict:
    """One MQ-135 step with a raw ADC count (or None when missing/invalid)."""
    if st.stream_start_ts is None:
        st.stream_start_ts = now

    if adc is not None:
        # record actual cadence sample; gap handling is time-based (window trim)
        st.samples.append((now, int(adc)))
        st.last_ts = now
    _trim(st.samples, now, cfg.mq_long_win_s)

    short = [(t, v) for (t, v) in st.samples if now - t <= cfg.mq_short_win_s]
    long_w = st.samples
    scale_w = [(t, v) for (t, v) in st.samples if now - t <= cfg.mq_scale_win_s]

    # ---- validity machine -------------------------------------------------
    burn_in_s = cfg.mq_burn_in_h * 3600.0
    stream_age = now - st.stream_start_ts
    short_window_filled = stream_age >= cfg.mq_short_win_s
    if stream_age < burn_in_s:
        st.validity = VALIDITY_BURN_IN
    elif len(short) < cfg.mq_mad_min_periods or (
            st.last_ts is not None and now - st.last_ts > 3 * cfg.decision_tick_s):
        st.validity = VALIDITY_UNTRUSTED_GAP
    elif not short_window_filled:
        # stream younger than the short window: statistical warmup (the window
        # is still filling — this is not missing data)
        st.validity = VALIDITY_WARMUP
    elif stream_age < cfg.mq_warmup_s:
        st.validity = VALIDITY_WARMUP
    else:
        st.validity = VALIDITY_OK
    # untrusted-gap fraction inside the short window (only meaningful once the
    # stream is older than the window — before that it is warmup, above)
    if short_window_filled:
        expected = max(1.0, cfg.mq_short_win_s / cfg.decision_tick_s)
        missing_frac = 1.0 - (len(short) / expected)
        st.untrusted = (missing_frac > cfg.mq_untrusted_missing_frac
                        or not short)
    else:
        st.untrusted = not short
    if st.untrusted and st.validity == VALIDITY_OK:
        st.validity = VALIDITY_UNTRUSTED_GAP

    st.baseline_short = _median([v for _, v in short]) if len(short) >= 10 else None
    st.baseline_long = _median([v for _, v in long_w]) if len(long_w) >= 10 else None

    out = {
        "validity": st.validity,
        "b_short": st.baseline_short, "b_long": st.baseline_long,
        "dev": None, "z": None, "event_active": st.event_active,
        "event_start": st.event.start_ts if st.event else None,
        "direction": st.event.direction if st.event else None,
        "peak_z": st.event.peak_z if st.event else None,
        "events_closed": st.events_closed,
        "untrusted": st.untrusted,
        "event_flag": False,
    }
    if adc is None or st.baseline_short is None:
        return out                                    # nothing computable this tick

    dev = int(adc) - st.baseline_short
    st.last_dev = dev
    absd = sorted(abs(t_v[1] - st.baseline_short) for t_v in scale_w)
    if len(absd) < cfg.mq_mad_min_periods:
        return out
    mad_sigma = (_median(absd) or 0.0) / 0.6745
    scale = max(mad_sigma, cfg.mq_z_floor)            # 1-count floor (pre-registered)
    z = dev / scale
    st.last_z = z
    out.update(dev=dev, z=z)

    # ---- persistence rule (exact executed semantics) -----------------------
    # flag = |z| > k sustained across the ENTIRE trailing 2-min window
    # (min_periods = min(n_per, max(2, n_per//2)), as in mq135_lib.persistence_flags)
    hot = abs(z) > cfg.mq_k
    if hot and st.validity == VALIDITY_OK:
        evt_win = [(t, v) for (t, v) in st.samples
                   if now - t <= cfg.mq_event_win_s]
        n_per = max(1, int(cfg.mq_event_win_s / cfg.decision_tick_s))
        min_needed = min(n_per, max(2, n_per // 2))
        if len(evt_win) >= min_needed:
            flag = all(abs((v - st.baseline_short) / scale) > cfg.mq_k
                       for (_, v) in evt_win)
        else:
            flag = False
    else:
        flag = False
    out["event_flag"] = flag

    if flag and not st.event_active:
        st.event_active = True
        st.event = MQEvent(start_ts=now, direction="up" if z > 0 else "down",
                           peak_z=abs(z), peak_dev=abs(dev))
    elif flag and st.event_active:
        if abs(z) > st.event.peak_z:
            st.event.peak_z = abs(z)
            st.event.peak_dev = abs(dev)
            st.event.direction = "up" if z > 0 else "down"
    elif not flag and st.event_active:
        st.event.end_ts = now
        st.event.recovered = _recovered(short, st, cfg, now)
        st.events_closed += 1
        st.event_active = False

    out.update(event_active=st.event_active,
               event_start=st.event.start_ts if st.event else None,
               direction=st.event.direction if st.event else None,
               peak_z=st.event.peak_z if st.event else None,
               events_closed=st.events_closed)
    return out


def _recovered(short, st: MQ135State, cfg, now: float) -> bool:
    """5-min rolling median of |z| < recover_z (median semantics, robust)."""
    win = [(t, v) for (t, v) in st.samples if now - t <= cfg.mq_recover_win_s]
    if not win or st.baseline_short is None:
        return False
    zs = []
    for _, v in win:
        dev = v - st.baseline_short
        absd = sorted(abs(t_v[1] - st.baseline_short)
                      for t_v in st.samples if now - t_v[0] <= cfg.mq_scale_win_s)
        if len(absd) < cfg.mq_mad_min_periods:
            return False
        scale = max((_median(absd) or 0.0) / 0.6745, cfg.mq_z_floor)
        zs.append(abs(dev / scale))
    return bool(zs) and _median(zs) < cfg.mq_recover_z
