from unittest.mock import AsyncMock

import pytest

from app.nats import is_multi_worker, require_nats_if_multiworker
from role import Role


def test_is_multi_worker_true_for_all_in_one_with_many_workers(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("app.nats.runtime_settings.role", Role.ALL_IN_ONE)
    monkeypatch.setattr("app.nats.server_settings.workers", 2)
    monkeypatch.setattr("app.nats.nats_settings.enabled", False)
    assert is_multi_worker() is True


def test_require_nats_if_multiworker_fails_fast_without_nats(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("app.nats.nats_settings.enabled", False)
    with pytest.raises(RuntimeError, match="NATS is required"):
        require_nats_if_multiworker(True)


def test_needs_shared_bridge_memory_only_for_multi_uvicorn(monkeypatch: pytest.MonkeyPatch):
    from app.nats import needs_shared_bridge_memory

    monkeypatch.setattr("app.nats.nats_settings.enabled", True)
    monkeypatch.setattr("app.nats.server_settings.workers", 1)
    monkeypatch.setattr("app.nats.runtime_settings.role", Role.NODE)
    assert needs_shared_bridge_memory() is False

    monkeypatch.setattr("app.nats.server_settings.workers", 2)
    monkeypatch.setattr("app.nats.runtime_settings.role", Role.ALL_IN_ONE)
    assert needs_shared_bridge_memory() is True

    monkeypatch.setattr("app.nats.nats_settings.enabled", False)
    assert needs_shared_bridge_memory() is False


@pytest.mark.asyncio
async def test_ensure_bridge_memory_skips_nats_kv_for_single_worker(monkeypatch: pytest.MonkeyPatch):
    from app.node import nats_memory

    monkeypatch.setattr("app.nats.nats_settings.enabled", True)
    monkeypatch.setattr("app.nats.server_settings.workers", 1)
    called = {"value": False}

    async def _should_not_connect():
        called["value"] = True
        raise AssertionError("should not open NATS for single-worker bridge memory")

    monkeypatch.setattr(nats_memory, "create_nats_client", _should_not_connect)
    store, coordinator = await nats_memory.ensure_bridge_memory()
    assert store is None and coordinator is None
    assert called["value"] is False


def test_warn_deprecated_role_uses_is_deprecated(monkeypatch: pytest.MonkeyPatch):
    from app import app_factory

    warned: list[str] = []

    def _warn(message, category, stacklevel=1):
        warned.append(message)

    monkeypatch.setattr("app.app_factory.runtime_settings.role", Role.BACKEND)
    monkeypatch.setattr("app.app_factory.warnings.warn", _warn)
    monkeypatch.setattr(app_factory.logger, "warning", lambda *_a, **_k: None)

    app_factory._warn_deprecated_role()
    assert warned
    assert "deprecated" in warned[0]

    warned.clear()
    monkeypatch.setattr("app.app_factory.runtime_settings.role", Role.ALL_IN_ONE)
    app_factory._warn_deprecated_role()
    assert warned == []


def test_on_startup_first_runs_before_existing_hooks(monkeypatch: pytest.MonkeyPatch):
    from app import lifecycle

    monkeypatch.setattr(lifecycle, "startup_functions", [])

    def _later():
        pass

    def _guard():
        pass

    lifecycle.on_startup(_later)
    lifecycle.on_startup(_guard, first=True)
    lifecycle.on_startup(_guard, first=True)

    assert lifecycle.startup_functions == [_guard, _later]


@pytest.mark.asyncio
async def test_last_shutdown_hook_runs_after_hooks_added_during_startup(monkeypatch: pytest.MonkeyPatch):
    from app import lifecycle

    for name in ("startup_functions", "shutdown_functions", "last_shutdown_functions"):
        monkeypatch.setattr(lifecycle, name, [])
    ran = []
    lifecycle.on_shutdown(lambda: ran.append("guard"), last=True)
    lifecycle.on_startup(lambda: lifecycle.on_shutdown(lambda: ran.append("nodes")))
    lifecycle.on_shutdown(lambda: ran.append("scheduler"))

    async with lifecycle.lifespan(None):
        assert ran == []

    assert ran == ["scheduler", "nodes", "guard"]

    def _fails():
        raise ValueError("hook failed")

    lifecycle.on_shutdown(_fails)
    with pytest.raises(ValueError, match="hook failed"):
        async with lifecycle.lifespan(None):
            ran.clear()
    assert ran[-1] == "guard"

    ran.clear()
    lifecycle.on_startup(_fails)
    with pytest.raises(ValueError, match="hook failed"):
        async with lifecycle.lifespan(None):
            raise AssertionError("must not start")
    assert ran == ["guard"]


@pytest.mark.asyncio
async def test_process_guard_is_noop_without_nats(monkeypatch: pytest.MonkeyPatch):
    from app.nats import process_registry

    monkeypatch.setattr("app.nats.nats_settings.enabled", False)

    connect = AsyncMock()
    monkeypatch.setattr(process_registry, "create_nats_client", connect)
    await process_registry.start_process_guard()
    await process_registry.stop_process_guard()
    connect.assert_not_called()
