import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from nats.js.errors import KeyNotFoundError

from app.core import hosts as hosts_module
from app.core.hosts import HostManager
from app.models.host import BaseHost, CreateHost


async def test_persist_host_state_invalidates_snapshots_used_on_rollback():
    manager = HostManager()
    snapshots = {key: b'{"1": {}}' for key in ("state_v8", "state_v9", "state_v10")}
    manager._kv = SimpleNamespace(
        put=AsyncMock(side_effect=snapshots.__setitem__),
        delete=AsyncMock(side_effect=snapshots.pop),
    )

    await manager._persist_state()

    assert set(snapshots) == {manager.STATE_CACHE_KEY}
    assert json.loads(snapshots[manager.STATE_CACHE_KEY]) == {}


async def test_failed_host_snapshot_write_preserves_rollback_evidence():
    manager = HostManager()
    snapshots = {
        manager.STATE_CACHE_KEY: SimpleNamespace(value=b"{}", revision=2),
        "state_v10": SimpleNamespace(value=b"{}", revision=3),
    }

    def get_snapshot(key):
        if key not in snapshots:
            raise KeyNotFoundError
        return snapshots[key]

    manager._kv = SimpleNamespace(
        get=AsyncMock(side_effect=get_snapshot),
        put=AsyncMock(side_effect=TimeoutError),
        delete=AsyncMock(side_effect=lambda key: snapshots.pop(key, None)),
    )

    await manager._persist_state()

    assert not await manager._load_state_from_cache(check_legacy=True)


@pytest.mark.parametrize(
    ("legacy_key", "legacy_revision", "rebuild"),
    [
        ("state_v10", None, False),
        ("state_v10", 1, False),
        ("state_v10", 3, True),
        ("state_v9", 3, True),
        ("state_v8", 3, True),
    ],
)
async def test_setup_rebuilds_host_snapshot_after_rollback_write(monkeypatch, legacy_key, legacy_revision, rebuild):
    manager = HostManager()
    manager._nats_enabled = True
    snapshots = {manager.STATE_CACHE_KEY: SimpleNamespace(value=b"{}", revision=2)}
    if legacy_revision is not None:
        snapshots[legacy_key] = SimpleNamespace(value=b"{}", revision=legacy_revision)

    def get_snapshot(key):
        if key not in snapshots:
            raise KeyNotFoundError
        return snapshots[key]

    kv = SimpleNamespace(get=AsyncMock(side_effect=get_snapshot))
    manager.add_hosts = AsyncMock()
    manager.resync_from_db = AsyncMock()
    db = object()
    rollback_saved_hosts = [object()]
    get_hosts = AsyncMock(return_value=rollback_saved_hosts)
    monkeypatch.setattr(hosts_module, "get_hosts", get_hosts)
    monkeypatch.setattr(hosts_module, "setup_nats_kv", AsyncMock(return_value=(None, None, kv)))
    monkeypatch.setattr(hosts_module.router, "register_handler", lambda *_: None)

    await manager.setup(db)

    if rebuild:
        get_hosts.assert_awaited_once_with(db)
        manager.add_hosts.assert_awaited_once_with(db, rollback_saved_hosts)
        manager.resync_from_db.assert_not_awaited()
    else:
        # Read from the database without telling the other workers
        manager.resync_from_db.assert_awaited_once_with()
        manager.add_hosts.assert_not_awaited()


def test_host_schema_keeps_singbox_and_finalmask_without_legacy_xray_settings():
    for model in (BaseHost, CreateHost):
        schema = model.model_json_schema()
        assert "noise_settings" not in schema["properties"]
        assert "xray" not in schema["$defs"]["FragmentSettings"]["properties"]
        assert "sing_box" in schema["$defs"]["FragmentSettings"]["properties"]
        assert "final_mask_settings" in schema["properties"]


def test_migration_preserves_all_fragment_and_finalmask_settings(monkeypatch):
    path = Path("app/db/migrations/versions/d6e8a12c9b45_remove_legacy_host_noise.py")
    spec = importlib.util.spec_from_file_location("host_legacy_removal", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    engine = sa.create_engine("sqlite://")
    metadata = sa.MetaData()
    hosts = sa.Table(
        "hosts",
        metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("fragment_settings", sa.JSON(none_as_null=True)),
        sa.Column("noise_settings", sa.JSON(none_as_null=True)),
        sa.Column("final_mask_settings", sa.JSON(none_as_null=True)),
    )
    metadata.create_all(engine)
    singbox = {"fragment": True, "fragment_fallback_delay": "100ms", "record_fragment": True}
    xray = {"packets": "tlshello", "length": "10-20", "interval": "5-10"}
    finalmask = {"tcp": [{"type": "fragment", "settings": {"lengths": ["10-20"], "delays": ["5-10"]}}]}
    with engine.begin() as connection:
        connection.execute(
            hosts.insert(),
            [
                {
                    "id": index,
                    "fragment_settings": settings,
                    "noise_settings": {"xray": [{"type": "rand"}]},
                    "final_mask_settings": finalmask,
                }
                for index, settings in enumerate(
                    [
                        {"xray": xray},
                        {"xray": xray, "sing_box": singbox},
                        {"sing_box": singbox},
                        None,
                    ],
                    1,
                )
            ],
        )
        monkeypatch.setattr(module, "op", Operations(MigrationContext.configure(connection)))
        module.upgrade()
        upgraded = sa.Table("hosts", sa.MetaData(), autoload_with=connection)
        assert "noise_settings" not in upgraded.c
        rows = connection.execute(sa.select(upgraded).order_by(upgraded.c.id)).mappings().all()
        assert [row["fragment_settings"] for row in rows] == [
            {"xray": xray},
            {"xray": xray, "sing_box": singbox},
            {"sing_box": singbox},
            None,
        ]
        assert all(row["final_mask_settings"] == finalmask for row in rows)

        module.downgrade()
        restored = sa.Table("hosts", sa.MetaData(), autoload_with=connection)
        assert "noise_settings" in restored.c
        assert connection.execute(sa.select(restored.c.noise_settings)).scalars().all() == [None] * 4
