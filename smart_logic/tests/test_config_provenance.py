"""Config provenance, no-fit audit, Table 9-1 envelope reproduction."""

import math

from sm_helpers import base_payload

from smart_logic.spec_config import REGISTRY, SmartLogicConfig


def test_every_constant_has_provenance():
    for c in REGISTRY:
        assert c.provenance in ("usl_pdf", "owner_binding", "executed_pkg",
                                "datasheet", "policy", "engineering", "derived",
                                "owner_estimate"), c.name
        assert c.source, c.name


def test_acs_sensitivity_owner_bound():
    cfg = SmartLogicConfig.integrated_default()
    # 2026-10-22 hardware correction: installed sensor is ACS712-20A (100 mV/A)
    assert cfg.acs712_sensitivity_v_per_a == 0.100
    assert cfg.u_acs_override_w is None                   # formula-derived


def test_no_fit_marker():
    """Strip-the-data audit: no config field is labelled fitted/learned."""
    banned = ("fitted", "learned", "huber", "trained")
    for c in REGISTRY:
        for w in banned:
            assert w not in c.provenance and w not in (c.note or ""), c.name


def test_envelope_table_9_1_exact(ref_cfg):
    """All 8 rows of USL Table 9-1 (interval, midpoint, U_est) for both classes."""
    rows = [
        # (class, fan, led, p_lo, p_hi, mid)
        ("std", False, False, 0.6, 1.3, 0.95),
        ("std", True, False, 1.6, 2.3, 1.95),
        ("std", False, True, 1.1, 1.8, 1.45),
        ("std", True, True, 2.1, 2.8, 2.45),
        ("mq", False, False, 1.3, 2.3, 1.80),
        ("mq", True, False, 2.3, 3.3, 2.80),
        ("mq", False, True, 1.8, 2.8, 2.30),
        ("mq", True, True, 2.8, 3.8, 3.30),
    ]
    for cls, fan, led, lo, hi, mid in rows:
        sid = 2 if cls == "std" else 1
        env = ref_cfg.envelope(sid, fan, led)
        assert math.isclose(env[0], lo), (cls, fan, led, env)
        assert math.isclose(env[1], hi)
        assert math.isclose((env[0] + env[1]) / 2, mid)
        u_est = ref_cfg.u_est(sid)
        assert math.isclose(u_est, 0.35 if cls == "std" else 0.50)


def test_u_tot_reference_values(ref_cfg):
    assert math.isclose(ref_cfg.u_tot(2), 0.65)    # nodes 1-2 class
    assert math.isclose(ref_cfg.u_tot(1), 0.80)    # MQ node class


def test_owner_config_u_acs_consequence(own_cfg):
    """ACS712-20A consequence (2026-10-22 hardware correction, resolves C-02):
    U_ACS = V_BUS * v_noise_pp / kappa = 5.0 * 0.0125 / 0.100 = 0.625 W."""
    expected = 5.0 * (0.0125 / 0.100)
    assert math.isclose(own_cfg.u_acs(), expected, rel_tol=1e-9)
    assert math.isclose(own_cfg.u_acs(), 0.625, rel_tol=1e-9)
    assert own_cfg.u_tot(2) > 0.9     # std class: 0.35 + 0.625 = 0.975 W
    assert own_cfg.u_tot(1) > 1.0     # MQ class: 0.50 + 0.625 = 1.125 W


def test_pdf_reference_profile_is_documentation_only():
    """The 185 mV/A usl_reference() profile reproduces PDF numbers in tests and
    must NEVER be the active hardware default (installed sensor is ACS712-20A)."""
    ref = SmartLogicConfig.usl_reference()
    active = SmartLogicConfig.integrated_default()
    assert math.isclose(ref.acs712_sensitivity_v_per_a, 0.185)
    assert math.isclose(active.acs712_sensitivity_v_per_a, 0.100)


def test_dt_conversions(own_cfg):
    """n = ceil(T/dt) conversions for dt=20 s (conflict C-03)."""
    d = own_cfg.derived
    assert d["n_env"] == 1          # ceil(15/20)
    assert d["n_sust"] == 2         # ceil(30/20)
    assert d["mask_ticks"] == 1     # ceil(15/20)
    assert d["dwell_ticks"] == 3    # ceil(60/20)


def test_dt_conversions_at_5s(ref_cfg):
    d = ref_cfg.derived
    assert d["n_env"] == 3 and d["n_sust"] == 6 and d["mask_ticks"] == 3 \
        and d["dwell_ticks"] == 12


def test_mq_shop_mapping_owner_decision(own_cfg):
    assert own_cfg.mq_shop_id == 1                       # owner §6.1
    assert own_cfg.node_band(1) == (1.3, 2.3)            # MQ node case -> Shop 1
    assert own_cfg.node_band(2) == (0.6, 1.3)
    assert own_cfg.node_band(3) == (0.6, 1.3)
