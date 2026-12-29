"""ir_counter.py — L1 IR activity features from cumulative counters (USL §8.4,
E10d; MASTER §6.3). Rate-first design; the derived occupancy accumulator is
secondary context anchored to the accepted reported count (never zero-init).
Missing counters -> LIMITED/UNCERTAIN, never zero-converted (conflict C-10).
Counter resets/reboots are re-baselined without emitting an event burst.
"""

from __future__ import annotations

from dataclasses import dataclass, field

ACT_IDLE = "IDLE"
ACT_ACTIVE = "ACTIVE"
ACT_HIGH = "HIGH"
ACT_CLOSED = "CLOSED"
ACT_UNCERTAIN = "UNCERTAIN"
ACT_LIMITED = "LIMITED"          # legacy payload without cumulative counters


@dataclass
class IRState:
    last_in_total: int | None = None
    last_out_total: int | None = None
    last_pkt_ts: float | None = None
    event_ring: list = field(default_factory=list)   # (ts, +1 entry / -1 exit)
    intensity: float = 0.0                            # EMA of window entries (alpha_rho)
    occupancy_derived: int | None = None
    resets: int = 0
    invalid_deltas: int = 0
    last_rate: float = 0.0


def _trim_ring(st: IRState, now: float, cfg):
    horizon = cfg.act_window_s * 1.0
    while st.event_ring and (now - st.event_ring[0][0]) > horizon:
        st.event_ring.pop(0)


def process_ir(st: IRState, in_total: int | None, out_total: int | None,
               customers: int | None, now: float, cfg) -> dict:
    """Compute validated deltas from cumulative counters and activity features.

    Returns dict with entries/exits this tick, windowed rate, intensity,
    occupancy view and data-quality state. Missing counters (legacy payload)
    degrade activity to LIMITED — occupancy alone never fabricates events.
    """
    out = {"entries": 0, "exits": 0, "rate_5min": 0.0, "intensity": st.intensity,
           "activity": ACT_LIMITED, "occupancy": customers,
           "occupancy_derived": st.occupancy_derived,
           "consistency": "unknown", "resets": st.resets,
           "counters_present": in_total is not None and out_total is not None,
           "invalid": False}

    if in_total is None or out_total is None:
        # legacy payload: rate features suspended, no fabrication (§6.3)
        out["activity"] = ACT_LIMITED
        return out

    # reset / reboot detection: any decrease is an epoch change, not events
    if (st.last_in_total is not None and in_total < st.last_in_total) or \
       (st.last_out_total is not None and out_total < st.last_out_total):
        st.resets += 1
        st.last_in_total = in_total
        st.last_out_total = out_total
        st.event_ring.clear()                     # history before reset is gone
        # the derived accumulator tracked the PREVIOUS epoch; new-epoch deltas
        # must never accumulate onto it (they would fabricate a wrong count and
        # a permanently inconsistent cross-check). The last VALIDATED count is
        # preserved by the occupancy validator's hold window, not here.
        st.occupancy_derived = None
        out["occupancy_derived"] = None
        out["resets"] = st.resets
        out["reset_detected"] = True
        out["activity"] = ACT_UNCERTAIN           # uncertain until next valid delta
        return out

    if st.last_in_total is None:
        st.last_in_total, st.last_out_total = in_total, out_total
        # 2026-11-26 fix: anchor the derived accumulator from the ACCEPTED
        # reported count when the Node is first observed. A Node that has been
        # running before the Backend saw it already carries nonzero counters
        # and a real current count; blind zero-init fabricated a spurious
        # derived 0, poisoned the consistency cross-check (INCONSISTENT) and
        # eventually zeroed/unavailabled a valid occupancy.
        if isinstance(customers, int) and not isinstance(customers, bool) \
                and customers >= 0:
            st.occupancy_derived = customers
            out["occupancy_derived"] = st.occupancy_derived
        out["activity"] = ACT_UNCERTAIN           # baseline uncertainty at first sight
        return out

    d_in = in_total - st.last_in_total
    d_out = out_total - st.last_out_total
    st.last_in_total, st.last_out_total = in_total, out_total

    if d_in > 10_000 or d_out > 10_000:           # absurd jump: counter corruption
        st.invalid_deltas += 1
        out["invalid"] = True
        out["activity"] = ACT_UNCERTAIN
        return out

    # elapsed-time sanity for rate maths (use real elapsed timestamps)
    elapsed = now - st.last_pkt_ts if st.last_pkt_ts else cfg.decision_tick_s
    st.last_pkt_ts = now
    if elapsed <= 0:
        elapsed = cfg.decision_tick_s

    for _ in range(min(d_in, 64)):                # bounded registration per tick
        st.event_ring.append((now, +1))
    for _ in range(min(d_out, 64)):
        st.event_ring.append((now, -1))
    _trim_ring(st, now, cfg)

    entries_win = sum(1 for _, d in st.event_ring if d > 0)
    # E10d: rho = entries per 5-min window (the window count itself; R1/R2
    # thresholds are defined in events-per-window)
    rate = float(entries_win)
    st.last_rate = rate
    st.intensity = cfg.alpha_rho * rate + (1 - cfg.alpha_rho) * st.intensity

    # derived occupancy as secondary context (reported `customers` stays primary)
    if st.occupancy_derived is None:
        if isinstance(customers, int) and not isinstance(customers, bool) \
                and customers >= 0:
            # no anchor yet (first counter sight carried no valid reported
            # count, or a reset invalidated it): anchor from this tick's
            # reported value. The deltas of this tick are already contained
            # in the reported CURRENT count — adding them would double-count.
            st.occupancy_derived = customers
        # else: leave None — without a validated anchor a count is never
        # fabricated from deltas alone (and never zero-initialized)
    else:
        # anchored: accumulate the validated deltas on top of the anchor.
        # Floor at 0 (occupancy cannot go negative); NO upper clamp — a cap
        # would fabricate drift for legitimately crowded shops and defeat the
        # §6.3 cross-check, which is the drift detector.
        st.occupancy_derived = max(st.occupancy_derived + d_in - d_out, 0)

    consistency = "consistent"
    if customers is not None and abs(customers - st.occupancy_derived) > max(2, 0.2 * cfg.n_cap):
        consistency = "inconsistent"              # §6.3 occupancy inconsistency

    out.update(entries=d_in, exits=d_out, rate_5min=rate, intensity=st.intensity,
               occupancy=customers, occupancy_derived=st.occupancy_derived,
               consistency=consistency)
    out["activity"] = "OK" if consistency == "consistent" else "UNCERTAIN"
    return out


def classify_activity(ir_features: dict, now: float, cfg,
                      schedule=None) -> str:
    """Table 10-6 activity classifier (pure function of current evidence).

    schedule: callable(now)->bool 'open'. Default schedule from config hours.
    """
    if schedule is None:
        hour = 0.0
        try:  # now may be any epoch; use UTC hour as the documented default anchor
            from datetime import datetime, timezone
            hour = datetime.fromtimestamp(now, tz=timezone.utc).hour + \
                datetime.fromtimestamp(now, tz=timezone.utc).minute / 60.0
        except Exception:
            hour = 12.0
        open_now = cfg.schedule_open_hour <= hour < cfg.schedule_close_hour
    else:
        open_now = bool(schedule(now))

    act = ir_features.get("activity")
    if act == ACT_LIMITED:
        return ACT_LIMITED
    if act == ACT_UNCERTAIN or ir_features.get("consistency") == "inconsistent":
        return ACT_UNCERTAIN
    if not open_now:
        return ACT_CLOSED
    rate = ir_features.get("rate_5min", 0.0)
    if rate >= cfg.r2_events:
        return ACT_HIGH
    if rate >= cfg.r1_events:
        return ACT_ACTIVE
    return ACT_IDLE


# ---------------------------------------------------------------------------
# Current-customer occupancy validation (2026-11-26 occupancy policy)
#
# The fan policy consumes the CURRENT customer count, not the 5-minute entry
# rate (rate stays an activity/LED indicator only). Two occupancy views exist:
#   * traffic["occupancy"]          — the payload-reported `customers` field
#                                     (node's own current-occupancy estimate);
#   * traffic["occupancy_derived"]  — locally accumulated entries - exits.
# Neither is blindly trusted: the reported value must agree with the derived
# accumulator (consistency cross-check), the derived accumulator needs a
# reported anchor for its zero point and is untrusted after a counter reset.
#
# Validation outcomes (documented fallback ladder — a missing, invalid,
# inconsistent or reset-related reading is NEVER treated as zero customers):
#   1. ok          — fresh validated evidence this tick (reported, or derived
#                    when the payload omits `customers`).
#   2. held        — no fresh evidence, but a previously validated count is
#                    retained for occ_hold_s (default 300 s): the last validated
#                    count keeps driving demand (documented fallback).
#   3. unavailable — no evidence and the hold window expired: occupancy
#                    contributes NO demand (None, not 0) — other demand
#                    categories still apply.
# ---------------------------------------------------------------------------
OCC_OK = "ok"
OCC_HELD = "held"
OCC_UNAVAILABLE = "unavailable"


@dataclass
class OccupancyState:
    count: int | None = None            # last validated current-customer count
    validity: str = OCC_UNAVAILABLE     # ok | held | unavailable
    source: str | None = None           # reported | derived | held
    last_valid_ts: float | None = None
    hold_reason: str | None = None      # missing_counters | inconsistent |
                                        # counter_reset | invalid_deltas |
                                        # hold_expired
    resets_seen: int = 0                # reset counter at last acceptance
    anchored: bool = False              # a reported value was accepted before
                                        # (anchors the derived accumulator)
    updates: int = 0


def process_occupancy(st: OccupancyState, traffic: dict, now: float,
                      cfg) -> dict:
    """Validate the CURRENT customer count from L1 IR features.

    Pure decision input (no side effects on the IR rate features). Returns
    {count, validity, source, hold_reason, demand_ready} where `count` is the
    validated-or-held current customer count (None when unavailable). The
    occupancy->fan-level mapping itself lives centrally in the Supervisor."""
    resets = int(traffic.get("resets") or 0)
    out = {"count": None, "validity": OCC_UNAVAILABLE, "source": None,
           "hold_reason": None, "demand_ready": False}

    def _accept(count: int, source: str):
        st.count = int(count)
        st.validity = OCC_OK
        st.source = source
        st.last_valid_ts = now
        st.hold_reason = None
        st.resets_seen = resets
        st.updates += 1
        if source == "reported":
            st.anchored = True
        out.update(count=st.count, validity=OCC_OK, source=source,
                   hold_reason=None, demand_ready=True)
        return out

    def _hold(reason: str):
        fresh = (st.last_valid_ts is not None
                 and (now - st.last_valid_ts) <= cfg.occ_hold_s)
        if fresh and st.count is not None:
            st.validity = OCC_HELD
            st.source = "held"
            st.hold_reason = reason
            out.update(count=st.count, validity=OCC_HELD, source="held",
                       hold_reason=reason, demand_ready=True)
            return out
        _expire(reason)
        return out

    def _expire(reason: str):
        st.validity = OCC_UNAVAILABLE
        st.source = None
        st.hold_reason = reason
        out.update(count=None, validity=OCC_UNAVAILABLE, source=None,
                   hold_reason=reason, demand_ready=False)
        return out

    # counter reset / corrupted deltas: history is gone — hold, never zero
    if traffic.get("reset_detected") or traffic.get("invalid"):
        return _hold("counter_reset" if traffic.get("reset_detected")
                     else "invalid_deltas")

    if not traffic.get("counters_present"):
        # legacy payload (no cumulative counters): the reported customers
        # field is parser-validated (int >= 0) and is the only occupancy
        # evidence — accept it when present (the consistency cross-check is
        # simply unavailable without counters); otherwise hold-last (C-10:
        # activity degrades to LIMITED, occupancy alone fabricates nothing)
        if traffic.get("occupancy") is not None:
            return _accept(traffic["occupancy"], "reported")
        return _hold("missing_counters")

    if traffic.get("consistency") == "inconsistent":
        # reported vs derived disagree beyond tolerance (USL §6.3): trust
        # neither this tick — hold the last validated count
        return _hold("inconsistent")

    # fresh, non-contradicted evidence
    if traffic.get("occupancy") is not None:
        return _accept(traffic["occupancy"], "reported")
    # payload without `customers` but with consistent counters: the derived
    # accumulator is usable once it has a reported anchor and no reset since
    if st.anchored and resets == st.resets_seen \
            and traffic.get("occupancy_derived") is not None:
        return _accept(traffic["occupancy_derived"], "derived")
    return _hold("missing_counters")
