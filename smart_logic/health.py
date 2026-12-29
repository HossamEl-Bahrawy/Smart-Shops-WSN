"""health.py — per-sensor health state machine (USL §8.1 P2; MASTER §7.1).

States: ok, warmup, degraded, invalid, missing, not_installed, offline.
A missing sensor is NOT a faulty sensor and NOT a warming sensor; states propagate
into fusion (DATA_QUALITY family), gates (S1) and APIs. Never imputed.
"""

from __future__ import annotations

from dataclasses import dataclass, field

SENSORS = ("dht11", "acs712", "mq135", "ir_pair")

OK = "ok"
WARMUP = "warmup"
DEGRADED = "degraded"
INVALID = "invalid"
MISSING = "missing"
NOT_INSTALLED = "not_installed"
OFFLINE = "offline"


@dataclass
class SensorHealth:
    state: str = WARMUP
    last_ts: float | None = None
    last_value: object = None
    equal_run: int = 0                 # consecutive identical values (freeze gate)
    invalid_count: int = 0
    missing_count: int = 0
    transitions: list = field(default_factory=list)

    def observe(self, state: str, ts: float, value: object = None):
        if state != self.state:
            self.transitions.append({"from": self.state, "to": state, "ts": ts})
            if len(self.transitions) > 64:      # bounded audit trail
                self.transitions.pop(0)
        self.state = state
        self.last_ts = ts
        if value is not None:
            self.last_value = value


@dataclass
class HealthVector:
    sensors: dict = field(default_factory=lambda: {s: SensorHealth() for s in SENSORS})
    node_online: bool = True
    last_packet_ts: float | None = None

    def snapshot(self) -> dict:
        return {name: h.state for name, h in self.sensors.items()}

    def degraded_any(self) -> bool:
        """True when any *installed* sensor is not ok/healthy (fail-safe view)."""
        bad = {DEGRADED, INVALID, MISSING, OFFLINE}
        return any(h.state in bad for h in self.sensors.values()
                   if h.state != NOT_INSTALLED)

    def blocking(self) -> list[str]:
        """Sensors whose state must block dependent commands (gate S1)."""
        bad = {DEGRADED, INVALID, MISSING, OFFLINE}
        return [name for name, h in self.sensors.items()
                if h.state in bad]


def mq_sensor_for_shop(shop_id: int, cfg) -> str:
    return "mq135" if shop_id == cfg.mq_shop_id else "not_installed"


def update_health(health: HealthVector, reading, now: float, cfg,
                  first_sample_seen: dict) -> dict:
    """Update per-sensor health from a validated reading. Returns snapshot."""
    from .reading import validate_physical

    problems = validate_physical(reading, cfg)
    problem_set = set(problems)
    gap_s = cfg.derived["fresh_gap_s"]

    def _step(sensor: str, value, ok_value: bool, freeze_gate: bool = True):
        h = health.sensors[sensor]
        if first_sample_seen.get((reading.shop_id, sensor)) is None:
            first_sample_seen[(reading.shop_id, sensor)] = True
            # first observation: sensors start in WARMUP until proven ok
        if not ok_value:
            h.invalid_count += 1
            h.observe(INVALID, now, value)
            return
        # freshness gate: gap > 3*DT since last sample -> missing
        if h.last_ts is not None and (now - h.last_ts) > gap_s:
            h.missing_count += 1
            h.observe(MISSING, now, value)
            h.last_ts = now
            return
        # freeze gate: N_FREEZE identical values. USL §8.1 limitation states the
        # frozen-vs-stable ambiguity is "resolved by the L1 stale rule, not here"
        # (DHT11) and a constant current is a legitimate steady load (fan OFF),
        # so the freeze counter is DIAGNOSTIC ONLY — it never degrades health.
        # Layered defenses for genuinely stuck sensors: DHT11 5-min zero-range
        # stale rule (L1) and the stateless consistency gate (L3).
        if freeze_gate and value is not None and value == h.last_value:
            h.equal_run += 1
        else:
            h.equal_run = 0
        h.last_value = value
        if h.state in (MISSING, INVALID, DEGRADED):
            h.observe(OK, now, value)          # recovery on first valid sample (Table 10-5)
        elif h.state == WARMUP:
            h.observe(OK, now, value)
        else:
            h.state = OK
        h.last_ts = now

    _step("dht11", reading.temperature_c,
          reading.temperature_c is not None
          and "TEMP_OUT_OF_RANGE" not in problem_set
          and "RH_OUT_OF_RANGE" not in problem_set)
    _step("acs712", reading.current_a,
          reading.current_a is not None
          and "CURRENT_OUT_OF_RANGE" not in problem_set)
    if reading.shop_id == cfg.mq_shop_id:
        _step("mq135", reading.mq135_raw_adc,
              reading.mq135_raw_adc is not None
              and "MQ135_MISSING_SHOP_MQ" not in problem_set)
    else:
        health.sensors["mq135"].observe(NOT_INSTALLED, now, None)
    _step("ir_pair", reading.customers, reading.customers is not None,
          freeze_gate=False)
    # legacy payload without cumulative counters: activity degrades to LIMITED
    # downstream (D16 INFO) — IR health itself is not 'faulty' (C-10 decision)
    health.last_packet_ts = now
    return health.snapshot()
