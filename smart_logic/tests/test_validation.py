"""L0 reading validation — schema, ranges, additive counter validation."""

from sm_helpers import base_payload

from smart_logic.reading import parse_payload, validate_physical
from smart_logic.spec_config import SmartLogicConfig


def cfg():
    return SmartLogicConfig.integrated_default()


def test_valid_payload_parses():
    r, why = parse_payload(base_payload(shop_id=1, mq135_raw_adc=200))
    assert r is not None and why == ""
    assert r.shop_id == 1


def test_structural_rejections():
    for mutation, why_part in [
        ({"shop_id": 4}, "shop_id"),
        ({"sequence_number": 0}, "sequence_number"),
        ({"timestamp": -1}, "timestamp"),
        ({"current_a": "x"}, None),        # becomes None (invalid type -> None)
    ]:
        p = base_payload()
        p.update(mutation)
        r, why = parse_payload(p)
        if why_part:
            assert r is None and why_part in why
        else:
            assert r is not None and r.current_a is None


def test_missing_counters_mark_legacy():
    r, _ = parse_payload(base_payload())
    assert r.legacy_contract is True
    r2, _ = parse_payload(base_payload(people_in_total=3, people_out_total=1))
    assert r2.legacy_contract is False
    assert r2.people_in_total == 3 and r2.people_out_total == 1


def test_invalid_counter_type_not_zero_converted():
    p = base_payload(people_in_total="many", people_out_total=0)
    r, _ = parse_payload(p)
    assert r.people_in_total is None and r.legacy_contract is True
    assert "people_*_total" in r.schema_errors[0]
    assert r.people_out_total is None            # pair rejected together


def test_physical_range_gates():
    c = cfg()
    r, _ = parse_payload(base_payload(temperature_c=60.0))
    assert "TEMP_OUT_OF_RANGE" in validate_physical(r, c)
    r, _ = parse_payload(base_payload(humidity_pct=10.0))
    assert "RH_OUT_OF_RANGE" in validate_physical(r, c)
    r, _ = parse_payload(base_payload(current_a=2.0))
    assert "CURRENT_OUT_OF_RANGE" in validate_physical(r, c)   # > 0.76 A
    r, _ = parse_payload(base_payload(current_a=-0.1))
    assert "CURRENT_OUT_OF_RANGE" in validate_physical(r, c)   # negative sign


def test_mq135_presence_rule():
    c = cfg()
    r, _ = parse_payload(base_payload(shop_id=1, mq135_raw_adc=None))
    assert "MQ135_MISSING_SHOP_MQ" in validate_physical(r, c)
    r, _ = parse_payload(base_payload(shop_id=2, mq135_raw_adc=100))
    assert "MQ135_PRESENT_NON_MQ_SHOP" in validate_physical(r, c)
    r, _ = parse_payload(base_payload(shop_id=2, mq135_raw_adc=None))
    assert validate_physical(r, c) == []
