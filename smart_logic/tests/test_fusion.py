"""fusion.py — validity-first ordering, fixed wording, blocks, D1 quiet."""

from smart_logic.fusion import blocked_capabilities, fuse, top_alert
from smart_logic.records import (SEV_CRITICAL, SEV_DATA_QUALITY, SEV_INFO,
                                 SEV_NONE, SEV_WARN)
from smart_logic.spec_config import SmartLogicConfig


def cfg():
    return SmartLogicConfig(decision_tick_s=5.0, u_acs_override_w=0.30)


def ev(**kw):
    base = {
        "shop_id": 2, "ts": 0.0,
        "health": {"dht11": "ok", "acs712": "ok", "mq135": "not_installed",
                   "ir_pair": "ok"},
        "blocking": [], "node_online": True,
        "env": {"escalated": False, "safety": False, "stale": False,
                "dev_active": False, "rh_support_active": False, "held": False},
        "air": {"event_active": False, "validity": "not_installed"},
        "traffic": {"activity": "IDLE"},
        "consistent": "consistent", "sustained_excess_n": 0, "n_sust": 6,
        "chart_event": None, "step_exp": False, "local_step": False,
        "z1": {"state": "Z_SILENT"},
        "verification": {"state": "idle"},
        "manual_active": False, "conflict": {"conflict": False},
    }
    base.update(kw)
    return base


def test_d1_quiet_shop():
    alerts = fuse(ev(), cfg())
    assert len(alerts) == 1
    assert alerts[0].rule_id == "D1" and alerts[0].severity == SEV_NONE


def test_validity_first_data_quality():
    alerts = fuse(ev(blocking=["acs712"], health={"acs712": "invalid"}),
                  cfg())
    top = top_alert(alerts)
    assert top.severity == SEV_DATA_QUALITY and top.rule_id == "D8"
    assert "acs712_dependent" in top.blocks
    # data-quality channel names the sensor and declares no-imputation
    assert "never imputed" in top.message
    assert all("imputed" not in a.message or "never imputed" in a.message
               for a in alerts)


def test_critical_corroboration_top():
    e = ev(sustained_excess_n=6, chart_event="WARN_UNEXPLAINED",
           env={"escalated": True, "safety": False, "stale": False,
                "dev_active": True, "rh_support_active": False, "held": False},
           air={"event_active": True, "validity": "ok", "direction": "up",
                "event_start": 1.0, "peak_z": 5.0})
    top = top_alert(fuse(e, cfg()))
    assert top.severity == SEV_CRITICAL and top.rule_id == "D15"


def test_safety_heat_warn():
    e = ev(env={"escalated": False, "safety": True, "stale": False,
                "dev_active": True, "rh_support_active": False, "held": False})
    top = top_alert(fuse(e, cfg()))
    assert top.rule_id == "D5" and top.severity == SEV_WARN


def test_execution_failure_wiring():
    e = ev(verification={"state": "FAILED", "mandatory": True,
                         "command_id": "cmd-000001"})
    alerts = fuse(e, cfg())
    top = top_alert(alerts)
    assert top.rule_id == "D12" and top.severity == SEV_CRITICAL
    e2 = ev(verification={"state": "FAILED", "mandatory": False,
                          "command_id": "cmd-000002", "retries": 1})
    top2 = top_alert(fuse(e2, cfg()))
    assert top2.severity == SEV_WARN


def test_mq_event_info_only_wording():
    e = ev(air={"event_active": True, "validity": "ok", "direction": "up",
                "event_start": 42.0, "peak_z": 4.6},
           shop_id=1)
    alerts = fuse(e, cfg())
    mq = [a for a in alerts if a.rule_id in ("D2", "D3")]
    assert mq and mq[0].severity == SEV_INFO
    assert "no concentration claim" in mq[0].message


def test_off_current_warn():
    e = ev(off_current_sustained=True)
    alerts = fuse(e, cfg())
    d13 = [a for a in alerts if a.rule_id == "D13"]
    assert d13 and d13[0].severity == SEV_WARN
    assert "all loads commanded OFF" in d13[0].message


def test_z1_rules_info_only():
    e = ev(z1={"state": "Z_CORROBORATE", "scale": 0.045})
    alerts = fuse(e, cfg())
    d17 = [a for a in alerts if a.rule_id == "D17"]
    assert d17 and d17[0].severity == SEV_INFO
    e2 = ev(z1={"state": "Z_DEGRADED", "reason": "scale_over_cap",
                "just_degraded": True})
    d19 = [a for a in fuse(e2, cfg()) if a.rule_id == "D19"]
    assert d19 and d19[0].severity == SEV_INFO
    # level (non-edge) degradation is NOT re-announced
    e3 = ev(z1={"state": "Z_DEGRADED", "reason": "scale_over_cap"})
    assert not [a for a in fuse(e3, cfg()) if a.rule_id == "D19"]


def test_blocked_capabilities_union():
    alerts = fuse(ev(blocking=["dht11"], health={"dht11": "missing"}), cfg())
    caps = blocked_capabilities(alerts)
    assert "dht11_dependent" in caps
