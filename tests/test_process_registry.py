import json

import pytest

from app.nats.kv_cas import MemoryCasKv
from app.nats.process_registry import (
    KEY_PREFIX,
    LEASE_SECONDS,
    ProcessInfo,
    ProcessRegistry,
    RoleConflictError,
    find_conflicts,
)

NOW = 1_000.0


def _info(
    instance_id: str,
    role: str = "all-in-one",
    version: str = "5.6.0",
    expires_at: float = NOW + 10,
    group: str = "box",
    workers: int = 1,
    started_at: float = NOW - 100,
):
    return ProcessInfo(
        instance_id=instance_id,
        role=role,
        version=version,
        host=f"host-{instance_id}",
        expires_at=expires_at,
        group=group,
        workers=workers,
        started_at=started_at,
    )


@pytest.mark.parametrize(
    ("me_role", "other_role", "self_loses"),
    [
        ("node", "all-in-one", True),
        ("all-in-one", "node", False),
        ("scheduler", "all-in-one", True),
        ("all-in-one", "scheduler", False),
    ],
)
def test_overlapping_roles_deprecated_role_loses(me_role, other_role, self_loses):
    conflicts = find_conflicts(_info("me", me_role), [_info("other", other_role)], NOW)
    assert len(conflicts) == 1
    assert conflicts[0].reason == "role"
    assert conflicts[0].self_loses is self_loses


@pytest.mark.parametrize(
    ("me_role", "other_role"),
    [
        ("all-in-one", "all-in-one"),
        ("node", "node"),
        ("backend", "all-in-one"),
        ("backend", "node"),
        ("node", "scheduler"),
    ],
)
def test_non_overlapping_roles_are_fine(me_role, other_role):
    assert find_conflicts(_info("me", me_role), [_info("other", other_role)], NOW) == []


def test_older_version_loses():
    conflicts = find_conflicts(_info("me", version="5.5.0"), [_info("other", version="5.6.0")], NOW)
    assert [(c.reason, c.self_loses) for c in conflicts] == [("version", True)]

    conflicts = find_conflicts(_info("me", version="5.10.0"), [_info("other", version="5.9.1")], NOW)
    assert [(c.reason, c.self_loses) for c in conflicts] == [("version", False)]


@pytest.mark.parametrize(("mine", "other"), [("dev-abc", "5.6.0"), ("5.6.0", "dev-abc"), ("5.6", "5.6.0")])
def test_unknown_or_equal_version_order_stops_nobody(mine, other):
    assert find_conflicts(_info("me", version=mine), [_info("other", version=other)], NOW) == []


def test_expired_self_and_unknown_role_entries_are_ignored():
    others = [
        _info("me", "node"),
        _info("dead", "all-in-one", expires_at=NOW - 1),
        _info("odd", "something-else"),
    ]
    assert find_conflicts(_info("me", "node"), others, NOW) == []


class FakeTime:
    def __init__(self, kv: MemoryCasKv, on_sleep=None):
        self.now = NOW
        self.kv = kv
        self.on_sleep = on_sleep
        self.sleeps = 0

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps += 1
        self.now += seconds
        if self.on_sleep:
            await self.on_sleep(self)


async def _put(kv: MemoryCasKv, info: ProcessInfo) -> None:
    await kv.create(f"{KEY_PREFIX}{info.instance_id}", json.dumps(info.to_dict()).encode())


def _registry(
    kv,
    fake: FakeTime,
    role: str = "all-in-one",
    version: str = "5.6.0",
    on_lose=None,
    group: str = "box",
    workers: int = 1,
    started_at: float = NOW - 100,
):
    async def _default_on_lose(message: str) -> None:
        raise AssertionError(f"unexpected runtime loss: {message}")

    return ProcessRegistry(
        kv,
        role=role,
        version=version,
        host="me-host",
        instance_id="me",
        group=group,
        workers=workers,
        started_at=started_at,
        clock=fake.clock,
        sleep=fake.sleep,
        on_lose=on_lose or _default_on_lose,
    )


@pytest.mark.asyncio
async def test_startup_without_conflicts_registers_and_does_not_wait():
    kv = MemoryCasKv()
    fake = FakeTime(kv)
    await _put(kv, _info("sibling"))
    registry = _registry(kv, fake)

    await registry.check_startup()

    assert fake.sleeps == 0
    assert f"{KEY_PREFIX}me" in await kv.keys()


@pytest.mark.asyncio
async def test_startup_loser_raises_and_removes_its_entry():
    kv = MemoryCasKv()
    fake = FakeTime(kv)
    await _put(kv, _info("panel", "all-in-one"))
    registry = _registry(kv, fake, role="node")

    with pytest.raises(RoleConflictError, match="ROLE=backend"):
        await registry.check_startup()

    assert await kv.keys() == [f"{KEY_PREFIX}panel"]


@pytest.mark.asyncio
async def test_startup_winner_waits_until_loser_entry_is_gone():
    kv = MemoryCasKv()

    async def _loser_leaves_on_second_poll(fake: FakeTime):
        if fake.sleeps == 2:
            await kv.delete(f"{KEY_PREFIX}worker")

    fake = FakeTime(kv, on_sleep=_loser_leaves_on_second_poll)
    await _put(kv, _info("worker", "node", expires_at=NOW + LEASE_SECONDS))
    registry = _registry(kv, fake)

    await registry.check_startup()

    assert fake.sleeps == 2


@pytest.mark.asyncio
async def test_startup_winner_waits_out_old_version_during_rolling_update():
    kv = MemoryCasKv()
    fake = FakeTime(kv)
    await _put(kv, _info("old", "all-in-one", version="5.5.0", expires_at=NOW + 3))
    registry = _registry(kv, fake)

    await registry.check_startup()

    assert NOW + 3 <= fake.now < NOW + 2 * LEASE_SECONDS


@pytest.mark.asyncio
async def test_startup_winner_gives_up_waiting_on_a_stuck_loser():
    kv = MemoryCasKv()

    async def _stuck_loser_keeps_renewing(fake: FakeTime):
        info = _info("worker", "node", expires_at=fake.now + LEASE_SECONDS)
        await kv.update(f"{KEY_PREFIX}worker", json.dumps(info.to_dict()).encode())

    fake = FakeTime(kv, on_sleep=_stuck_loser_keeps_renewing)
    await _put(kv, _info("worker", "node"))
    registry = _registry(kv, fake)

    await registry.check_startup()

    assert fake.now >= NOW + 2 * LEASE_SECONDS


@pytest.mark.asyncio
async def test_heartbeat_loser_at_runtime_keeps_its_entry_until_shutdown_ends():
    kv = MemoryCasKv()
    fake = FakeTime(kv)
    lost: list[str] = []

    async def _on_lose(message: str) -> None:
        lost.append(message)

    registry = _registry(kv, fake, role="node", on_lose=_on_lose)
    await registry.check_startup()
    await _put(kv, _info("panel", "all-in-one"))

    assert await registry.heartbeat_once() is False
    # A slow shutdown must not let the entry expire while work is still running.
    fake.now += LEASE_SECONDS - 1
    assert await registry.heartbeat_once() is False
    fake.now += LEASE_SECONDS - 1

    assert len(lost) == 1 and "all-in-one" in lost[0]
    assert "me" in {info.instance_id for info in await registry.list_live()}
    await registry.deregister()
    assert await kv.keys() == [f"{KEY_PREFIX}panel"]


@pytest.mark.asyncio
async def test_deregister_removes_entry():
    kv = MemoryCasKv()
    fake = FakeTime(kv)
    registry = _registry(kv, fake)
    await registry.check_startup()

    await registry.deregister()

    assert await registry.list_live() == []


@pytest.mark.parametrize(
    ("me_started", "other_started", "self_loses"),
    [(NOW - 10, NOW - 50, True), (NOW - 50, NOW - 10, False)],
)
def test_second_single_worker_all_in_one_container_loses_to_the_older_one(me_started, other_started, self_loses):
    me = _info("me", group="box-a", started_at=me_started)
    other = _info("other", group="box-b", started_at=other_started, workers=4)
    conflicts = find_conflicts(me, [other], NOW)
    assert [(c.reason, c.self_loses) for c in conflicts] == [("duplicate", self_loses)]


def test_all_in_one_containers_that_both_elect_a_leader_are_fine():
    me = _info("me", group="box-a", workers=2)
    other = _info("other", group="box-b", workers=4)
    assert find_conflicts(me, [other], NOW) == []


def test_workers_of_one_container_are_siblings_not_duplicates():
    me = _info("me", group="box-a", workers=1)
    other = _info("other", group="box-a", workers=1)
    assert find_conflicts(me, [other], NOW) == []


@pytest.mark.asyncio
async def test_startup_after_crash_waits_out_own_stale_entry():
    kv = MemoryCasKv()
    fake = FakeTime(kv)
    # Entry from this container's previous life: older start, no longer renewed.
    await _put(kv, _info("previous", group="old-life", started_at=NOW - 500, expires_at=NOW + 4))
    registry = _registry(kv, fake, group="new-life", started_at=NOW)

    await registry.check_startup()

    assert NOW + 4 <= fake.now <= NOW + LEASE_SECONDS + 5
    assert f"{KEY_PREFIX}me" in await kv.keys()


@pytest.mark.asyncio
async def test_startup_second_all_in_one_container_raises_while_first_is_alive():
    kv = MemoryCasKv()

    async def _first_keeps_renewing(fake: FakeTime):
        info = _info("first", group="box-a", started_at=NOW - 500, expires_at=fake.now + LEASE_SECONDS)
        await kv.update(f"{KEY_PREFIX}first", json.dumps(info.to_dict()).encode())

    fake = FakeTime(kv, on_sleep=_first_keeps_renewing)
    await _put(kv, _info("first", group="box-a", started_at=NOW - 500))
    registry = _registry(kv, fake, group="box-b", started_at=NOW)

    with pytest.raises(RoleConflictError, match="UVICORN_WORKERS"):
        await registry.check_startup()

    assert await kv.keys() == [f"{KEY_PREFIX}first"]


@pytest.mark.parametrize("workers", [1, 2])
@pytest.mark.parametrize("other_role", ["all-in-one", "node", "scheduler", "backend"])
@pytest.mark.parametrize("other_version", ["5.5.0", "5.6.0", "5.7.0"])
@pytest.mark.parametrize("other_started", [NOW - 500, NOW - 5])
def test_two_processes_never_both_stop(workers, other_role, other_version, other_started):
    me = _info("me", group="box-a", workers=workers)
    other = _info("other", other_role, other_version, group="box-b", workers=workers, started_at=other_started)
    mine, theirs = find_conflicts(me, [other], NOW), find_conflicts(other, [me], NOW)
    assert len(mine) == len(theirs) <= 1
    if mine:
        assert mine[0].self_loses is not theirs[0].self_loses


@pytest.mark.asyncio
async def test_startup_rechecks_processes_that_registered_during_the_wait():
    kv = MemoryCasKv()

    async def _worker_leaves_and_newer_backend_joins(fake: FakeTime):
        if fake.sleeps == 1:
            await _put(kv, _info("newer", "backend", version="5.7.0", expires_at=NOW + 60))
            await kv.delete(f"{KEY_PREFIX}worker")

    fake = FakeTime(kv, on_sleep=_worker_leaves_and_newer_backend_joins)
    await _put(kv, _info("worker", "node"))

    with pytest.raises(RoleConflictError, match="v5.7.0"):
        await _registry(kv, fake).check_startup()


@pytest.mark.asyncio
async def test_hanging_kv_is_an_error_not_a_conflict(monkeypatch):
    import asyncio

    monkeypatch.setattr("app.nats.process_registry.KV_POLL_TIMEOUT", 0.05)
    kv = MemoryCasKv()
    fake = FakeTime(kv)
    # Even a conflict this process would lose must not be confirmed by a timeout.
    await _put(kv, _info("previous", group="old-life", started_at=NOW - 500))
    registry = _registry(kv, fake, started_at=NOW)

    async def _hang(_seconds):
        monkeypatch.setattr(registry, "register", lambda: asyncio.sleep(3600))

    registry._sleep = _hang
    # start_process_guard treats this like any unavailable KV: it warns and starts.
    async with asyncio.timeout(5):
        with pytest.raises(TimeoutError):
            await registry.check_startup()
