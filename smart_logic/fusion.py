"""fusion.py — L4 evidence fusion, validity-first ordering (USL Table 10-2,
rules D1–D19; Listing P1 `fuse`). Detectors never actuate; fusion prioritises
without diagnosing; wording is fixed; the data-quality channel is separate and
never inherits a healthy default (D12 decision in USL §6).
"""

from __future__ import annotations

from .records import Alert, SEV_CRITICAL, SEV_DATA_QUALITY, SEV_INFO, SEV_NONE, SEV_WARN

# Fixed wording (USL §8.9 limitation: honest, non-diagnostic)
W_UNEXPLAINED = ("Power unexplained by commanded state; cause not identified")
W_OFF_CURRENT = "Current with all loads commanded OFF; no cause claim; investigate"
W_CONFLICT = ("Cross-node temperature conflict; offending node flagged; unified "
              "temperature = median of valid nodes")
W_CORROBORATION = ("Three-way corroboration (electrical + environmental + MQ-135 "
                   "sustained); operator review required")
W_MQ_EVENT = ("MQ-135 relative-signal persistence event; precautionary ventilation "
              "floor recommended; no concentration claim possible")
W_EXEC_FAIL = "Commanded fan change not observed electrically within the verification window"
W_UNVERIFIED = "Command issued but no electrical feedback evidence available to verify"


def fuse(ev: dict, cfg) -> list:
    """Build the prioritised alert set for one tick.

    ev keys: shop_id, health (snapshot), blocking (S1 list), node_online,
    env (dict), air (dict), traffic (dict), consistent, sustained_excess_n,
    chart_event, step_exp, local_step, z1 (dict), verification (dict),
    manual_active, n_sust.
    """
    alerts: list[Alert] = []
    ts = ev["ts"]
    sid = ev["shop_id"]

    def add(rule_id, severity, message, cond, blocks=None, evidence=None):
        alerts.append(Alert(rule_id, severity, message, f"{sid}:{rule_id}:{cond}",
                            ts, blocks or [], evidence or {}))

    # ------------------------------------------------------------------
    # Family 0 — DATA_QUALITY (validity-first; D8/D9/D10; D12 decision: never
    # a healthy default, never imputed)
    # ------------------------------------------------------------------
    blocked_sensors = ev.get("blocking") or []
    if not ev.get("node_online", True):
        add("D10", SEV_DATA_QUALITY, "Node offline; SCPE midpoint substitutes "
            "(labelled estimate); detectors idle", "offline",
            blocks=["all_dependent_commands"])
    for sensor in blocked_sensors:
        state = (ev.get("health") or {}).get(sensor, "unknown")
        if state == "not_installed":
            continue
        if state == "degraded":
            add("D9", SEV_DATA_QUALITY, f"{sensor} output frozen/degraded; "
                f"dependent decisions blocked", f"{sensor}_degraded",
                blocks=[f"{sensor}_dependent"])
        else:
            add("D8", SEV_DATA_QUALITY, f"{sensor} invalid or missing; dependent "
                f"decisions blocked; data never imputed", f"{sensor}_{state}",
                blocks=[f"{sensor}_dependent"])

    env = ev.get("env") or {}
    if env.get("stale"):
        add("D9", SEV_DATA_QUALITY, "DHT11 zero-range over the stale window; "
            "suspect_stale flagged (stable room vs stale sensor cannot be "
            "distinguished)", "dht11_stale", blocks=["thermal_commands"])

    # ------------------------------------------------------------------
    # Family 1 — CRITICAL (documented hazards only)
    # ------------------------------------------------------------------
    air = ev.get("air") or {}
    if (ev.get("sustained_excess_n", 0) >= ev.get("n_sust", 6)
            and env.get("dev_active") and air.get("event_active")):
        add("D15", SEV_CRITICAL, W_CORROBORATION, "three_way_corroboration",
            blocks=["automatic_commands"],
            evidence={"sustained_excess_n": ev.get("sustained_excess_n")})

    ver = ev.get("verification") or {}
    if ver.get("state") == "FAILED" and ver.get("mandatory"):
        add("D12", SEV_CRITICAL, W_EXEC_FAIL + " while mandatory ventilation "
            "depended on it", "exec_fail_mandatory",
            evidence={"command_id": ver.get("command_id")})
    elif ver.get("state") == "FAILED":
        add("D12", SEV_WARN, W_EXEC_FAIL, "exec_fail",
            evidence={"command_id": ver.get("command_id"),
                      "retries": ver.get("retries")})
    elif ver.get("state") == "UNVERIFIED":
        add("D12", SEV_INFO, W_UNVERIFIED, "unverified",
            evidence={"command_id": ver.get("command_id")})

    # ------------------------------------------------------------------
    # Family 2 — WARN
    # ------------------------------------------------------------------
    if env.get("safety"):
        add("D5", SEV_WARN, "Safety heat threshold sustained; mandatory "
            "ventilation (energy policy may be overridden with reason)",
            "safety_heat")
    if env.get("escalated"):
        add("D4", SEV_WARN, "Comfort band escalation (T_on) sustained for "
            "n_env; fan request priced", "thermal_escalation")
    if ev.get("conflict", {}).get("conflict"):
        off = ",".join(str(s) for s in ev["conflict"]["offenders"])
        add("D7", SEV_WARN, W_CONFLICT, f"conflict_{off}",
            evidence={"offenders": ev["conflict"]["offenders"]})

    if ev.get("chart_event") == "WARN_UNEXPLAINED":
        add("D14", SEV_WARN, W_UNEXPLAINED, "ewma_alarm",
            evidence={"z": ev.get("z"), "limit": ev.get("limit")})
    if ev.get("sustained_excess_n", 0) >= ev.get("n_sust", 6):
        add("D14", SEV_WARN, W_UNEXPLAINED + " (sustained envelope excess)",
            "sustained_excess",
            evidence={"n": ev.get("sustained_excess_n")})
    if ev.get("off_current_sustained"):
        add("D13", SEV_WARN, W_OFF_CURRENT, "off_current")
    if env.get("rh_support_active") and not env.get("escalated") \
            and not env.get("safety"):
        add("D6", SEV_WARN, "RH support rule sustained (heat below T_on); "
            "supporting ventilation recommendation; never sole trigger",
            "rh_support")

    # ------------------------------------------------------------------
    # Family 3 — INFO (evidence without escalation)
    # ------------------------------------------------------------------
    if air.get("event_active"):
        add("D2" if air.get("direction") == "up" else "D3", SEV_INFO, W_MQ_EVENT,
            f"mq_event_{air.get('event_start')}",
            evidence={"direction": air.get("direction"),
                      "peak_z": air.get("peak_z")})
    if ev.get("chart_event") == "CLEARED":
        add("D14", SEV_INFO, "Electrical deviation cleared (hysteresis "
            "recovery satisfied)", "ewma_cleared")
    if ev.get("step_exp") and ev.get("sustained_excess_n", 0) < ev.get("n_sust", 6):
        add("D11", SEV_INFO, "Isolated transient above 3xU_tot; no sustained "
            "anomaly; logged, not escalated", "exp_step_transient")

    traffic = ev.get("traffic") or {}
    if traffic.get("activity") in ("UNCERTAIN", "LIMITED"):
        add("D16", SEV_INFO, "IR evidence degraded/ambiguous/limited; activity "
            f"{traffic.get('activity')}; fail-safe hold of comfort posture; no "
            "shedding on unreliable evidence", f"ir_{traffic.get('activity')}" )

    z1 = ev.get("z1") or {}
    if z1.get("state") == "Z_CORROBORATE":
        add("D17", SEV_INFO, "Z1 (shadow): local step relatively confirmed by "
            "local dispersion view", "z1_corroborate",
            evidence={"scale_a": z1.get("scale")})
    elif z1.get("state") == "Z_DISSENT":
        add("D18", SEV_INFO, "Z1 (shadow): dissent from local step; local "
            "dispersion elevated; absolute checks govern", "z1_dissent",
            evidence={"scale_a": z1.get("scale")})
    elif z1.get("state") == "Z_DEGRADED":
        # edge-triggered: only the transition into degradation is announced
        # (a warming-up window is expected behaviour, not an event)
        if z1.get("just_degraded"):
            add("D19", SEV_INFO, "Z1 (shadow) degraded/suspended; outputs "
                "non-decisional", f"z1_degraded_{z1.get('reason', 'x')}")

    if ver.get("state") == "VERIFIED":
        add("D12", SEV_INFO, "Commanded fan change verified electrically "
            "(delta >= threshold)", "verified",
            evidence={"delta_a": ver.get("delta_a")})

    # ------------------------------------------------------------------
    # D1 — no output when nothing fired
    # ------------------------------------------------------------------
    if not alerts:
        add("D1", SEV_NONE, "All evidence valid and within policy", "quiet")
    return alerts


def top_alert(alerts):
    """Priority order: CRITICAL > DATA_QUALITY > WARN > INFO > none."""
    order = {SEV_CRITICAL: 0, SEV_DATA_QUALITY: 1, SEV_WARN: 2,
             SEV_INFO: 3, SEV_NONE: 4}
    if not alerts:
        return None
    return sorted(alerts, key=lambda a: order.get(a.severity, 9))[0]


def blocked_capabilities(alerts):
    """Union of blocks declared by DATA_QUALITY/CRITICAL alerts (gate S1 input)."""
    out = set()
    for a in alerts:
        if a.severity in (SEV_DATA_QUALITY, SEV_CRITICAL):
            out.update(a.blocks)
    return sorted(out)
