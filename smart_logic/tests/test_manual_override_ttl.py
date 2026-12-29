"""Manual dashboard commands hold S3 priority for one minute by default."""

from smart_logic.engine import SmartLogicEngine
from smart_logic.spec_config import SmartLogicConfig
from smart_logic.store import InMemoryStore


def test_manual_override_default_is_60_seconds(monkeypatch):
    monkeypatch.delenv("WSN_SM_MANUAL_OVERRIDE_TTL_S", raising=False)
    cfg = SmartLogicConfig.integrated_default()
    assert cfg.manual_override_ttl_s == 60.0


def test_manual_override_ttl_can_be_configured(monkeypatch):
    monkeypatch.setenv("WSN_SM_MANUAL_OVERRIDE_TTL_S", "75")
    cfg = SmartLogicConfig.integrated_default()
    assert cfg.manual_override_ttl_s == 75.0


def test_new_manual_command_expires_after_one_minute():
    cfg = SmartLogicConfig(manual_override_ttl_s=60.0)
    engine = SmartLogicEngine(cfg=cfg, store=InMemoryStore())

    engine.notify_manual_command(2, fan_level=2, now=100.0)
    supervisor = engine.shops[2].sup

    assert supervisor.manual_override_started_at == 100.0
    assert supervisor.manual_override_until == 160.0


def test_legacy_30_minute_saved_override_is_migrated_to_one_minute():
    """An old command issued at t=30 must expire at t=90, not t=1830."""
    store = InMemoryStore()
    # Legacy snapshots had manual_override_until but no started_at field.
    store._data[1] = {
        "algorithm_version": "smart_logic-1.0.0",
        "state": {
            "supervisor": {"manual_override_until": 1830.0},
        },
    }

    cfg = SmartLogicConfig(manual_override_ttl_s=60.0)
    engine = SmartLogicEngine(cfg=cfg, store=store)
    supervisor = engine.shops[1].sup

    assert supervisor.manual_override_started_at == 30.0
    assert supervisor.manual_override_until == 90.0

    # The converted value is saved with the new marker, preventing repeat migration.
    saved = store.load_state(1)["state"]["supervisor"]
    assert saved["manual_override_started_at"] == 30.0
    assert saved["manual_override_until"] == 90.0
