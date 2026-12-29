"""records.py — decision-record schema (USL Listing P11) + alert record schema.

Structured, stable, human-explainable. Every record separates: observation,
fault, anomaly candidate, confirmed event, fused alert, recommendation,
blocked recommendation, command eligibility, command lifecycle, actuator
evidence (the ten concepts of MASTER §7.7).
"""

from __future__ import annotations

from dataclasses import dataclass, field

SCHEMA_VERSION = "USL-1.0"

# severities
SEV_NONE = "none"
SEV_INFO = "INFO"
SEV_WARN = "WARN"
SEV_CRITICAL = "CRITICAL"
SEV_DATA_QUALITY = "DATA_QUALITY"


@dataclass
class Alert:
    rule_id: str                     # D1..D19 family id (USL Table 10-2)
    severity: str                    # INFO / WARN / CRITICAL / DATA_QUALITY
    message: str                     # fixed wording — never a diagnosis
    condition_key: str               # dedup key for continuing conditions
    ts: float
    blocks: list = field(default_factory=list)
    evidence: dict = field(default_factory=dict)

    def to_dict(self):
        return {
            "rule_id": self.rule_id, "severity": self.severity,
            "message": self.message, "condition_key": self.condition_key,
            "ts": self.ts, "blocks": list(self.blocks),
            "evidence": dict(self.evidence),
        }


@dataclass
class DecisionRecord:
    """P11-shaped decision record (fields self-describing; structure normative)."""
    shop_id: int
    tick_ts: float
    schema_version: str = SCHEMA_VERSION
    algorithm_version: str = "smart_logic-1.0.0"
    activity_state: str | None = None
    sensor_health: dict = field(default_factory=dict)
    expected_power_w: dict = field(default_factory=dict)   # interval/mid/state/provenance
    measured_power_w: dict = field(default_factory=dict)   # value + v_bus_assumed
    residual_w: float | None = None
    consistency: str | None = None
    ewma: dict = field(default_factory=dict)
    anomaly_flags: dict = field(default_factory=dict)
    z1_shadow: dict = field(default_factory=dict)
    environment: dict = field(default_factory=dict)
    air: dict = field(default_factory=dict)
    traffic: dict = field(default_factory=dict)
    alerts: list = field(default_factory=list)
    alert_top: dict = field(default_factory=dict)
    desired_action: dict = field(default_factory=dict)
    feasible_command: dict = field(default_factory=dict)
    command_verification: dict = field(default_factory=dict)
    energy: dict = field(default_factory=dict)
    # Module 3 (2026-12-04): hardware-aware power & energy section (no AI).
    # Additive: shop hardware profile, calibration status, expected-current
    # range, electrical verdict, provenance-labelled power/energy view.
    hw_power: dict = field(default_factory=dict)
    constraints: list = field(default_factory=list)
    mode: str = "recommendation"
    supervisor_state: str = "NORMAL"
    config_snapshot: dict = field(default_factory=dict)
    trace: list = field(default_factory=list)

    def to_dict(self):
        d = self.__dict__.copy()
        d["alerts"] = [a if isinstance(a, dict) else a.to_dict() for a in self.alerts]
        return d
