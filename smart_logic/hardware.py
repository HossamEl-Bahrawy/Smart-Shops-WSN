"""hardware.py — node inventory, gateway state model, capability map (USL §16.3
hardware.py; Table 3-1; E17). Declares what the hardware can and cannot do;
absences (no tachometer, no pack sensing, no per-gateway current) are declared
limitations, never hidden assumptions.
"""

from __future__ import annotations

NODES = {
    1: {"class": "mq_equipped", "sensors": ["dht11", "acs712", "mq135", "ir_pair"],
        "loads": ["fan", "led"]},
    2: {"class": "standard", "sensors": ["dht11", "acs712", "ir_pair"],
        "loads": ["fan", "led"]},
    3: {"class": "standard", "sensors": ["dht11", "acs712", "ir_pair"],
        "loads": ["fan", "led"]},
}

GATEWAYS = {
    "primary": {"power_band_w": (0.5, 1.25), "measured": False},
    "backup": {"power_band_w": (0.5, 1.25), "measured": False},
}

# Declared hardware absences (USL §3.1) — the logic must not claim these
DECLARED_ABSENCES = [
    "no tachometer (fan rotation unmeasurable)",
    "no pack-voltage sensing (SoC unknowable)",
    "no fuel gauge / coulomb meter",
    "no per-gateway current measurement (gateway power is a state-model estimate)",
    "ACS712 variant marking on module not yet photo-verified (owner binds ACS712-20A, 100 mV/A, 2026-10-22 hardware correction; confirm part marking on hardware)",
    "fan actuation hardware unverified (prototype documentation says not wired)",
]


def node_inventory() -> dict:
    import copy
    return copy.deepcopy(NODES)


def installed_sensors(shop_id: int, cfg) -> list:
    sensors = list(NODES.get(shop_id, {}).get("sensors", []))
    if shop_id != cfg.mq_shop_id and "mq135" in sensors:
        sensors.remove("mq135")
    return sensors


def pwm_capability_table() -> dict:
    """E17 PWM profile (authoritative): the command-only Node firmware
    executes fan levels 0..2 as LEDC PWM duties:
    OFF 0 %, MEDIUM ~66 %, HIGH 100 %. ControlContract.h rejects anything
    outside 0..2 with INVALID_LEVEL."""
    return {0: "OFF", 1: "MEDIUM", 2: "HIGH"}


def imax_for_shop(shop_id: int, cfg) -> float:
    """C5 upper bound from the node-class envelope upper edge (3.8 W / 5 V worst)."""
    lo, hi = cfg.node_band(shop_id)
    return (hi + cfg.p_fan_w + cfg.p_led_w) / cfg.v_bus_v
