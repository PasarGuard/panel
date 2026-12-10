"""What a user reaches through groups made of hosts, inbounds, or both.

Runs on in-memory SQLite locally; with TEST_FROM set (CI's PostgreSQL, MySQL and MariaDB jobs) it runs on the
application engine against the migrated test database.
"""

import os
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest_asyncio
from sqlalchemy import delete, insert, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import selectinload
from sqlalchemy.pool import StaticPool

from app.db import base
from app.db.crud.user import get_users
from app.db.crud.wireguard import tags_from_groups
from app.db.models import (
    Group,
    ProxyHost,
    ProxyInbound,
    User,
    UserAccess,
    UserStatus,
    fetch_user_access,
    hosts_groups_association,
    inbounds_groups_association,
    users_groups_association,
)
from app.models.user import UserListQuery
from app.node.user import core_users
from app.subscription.share import user_can_use_host


# On the test's loop, so the teardown can still close the connections it opened.
@pytest_asyncio.fixture(loop_scope="function")
async def session_factory():
    if os.getenv("TEST_FROM", "local").lower() == "local":
        engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
        async with engine.begin() as conn:
            await conn.run_sync(base.Base.metadata.create_all)
        yield async_sessionmaker(engine, expire_on_commit=False)
        await engine.dispose()
    else:
        await base.engine.dispose(close=False)
        yield base.SessionLocal
        await base.engine.dispose()


class Seeded(SimpleNamespace):
    """Ids of the rows a test created, so the shared test database can be cleaned afterwards."""


async def _seed(session_factory, *, inbound_tags=(), hosts=(), disabled=False, orphan_host=False) -> Seeded:
    """One user in one group. ``inbound_tags`` are listed by the group itself; ``hosts`` are (remark, inbound_tag)."""
    suffix = uuid4().hex[:8]
    seeded = Seeded(suffix=suffix, inbounds={}, host_ids=[], orphan_host_id=None)
    async with session_factory() as db:
        group_id = (
            await db.execute(insert(Group).values(name=f"g-{suffix}", is_disabled=disabled))
        ).inserted_primary_key[0]
        for tag in {*inbound_tags, *(tag for _, tag in hosts)}:
            seeded.inbounds[tag] = (await db.execute(insert(ProxyInbound).values(tag=tag))).inserted_primary_key[0]
        if inbound_tags:
            await db.execute(
                insert(inbounds_groups_association),
                [{"inbound_id": seeded.inbounds[tag], "group_id": group_id} for tag in inbound_tags],
            )
        await db.commit()

        # hosts through the ORM: the dataclass defaults fill in the many columns that have them
        for remark, tag in hosts:
            host = ProxyHost(
                remark=f"{remark}-{suffix}", priority=1, port=None, path=None, allowinsecure=None, alpn=[], status=[]
            )
            host.inbound = await db.get(ProxyInbound, seeded.inbounds[tag])
            db.add(host)
            await db.flush()
            seeded.host_ids.append(host.id)
        if orphan_host:
            host = ProxyHost(
                remark=f"orphan-{suffix}", priority=1, port=None, path=None, allowinsecure=None, alpn=[], status=[]
            )
            db.add(host)
            await db.flush()
            seeded.orphan_host_id = host.id
        await db.commit()

        member_hosts = [*seeded.host_ids, *([seeded.orphan_host_id] if orphan_host else [])]
        if member_hosts:
            await db.execute(
                insert(hosts_groups_association),
                [{"host_id": host_id, "group_id": group_id} for host_id in member_hosts],
            )
        seeded.user_id = (
            await db.execute(
                insert(User).values(
                    username=f"u-{suffix}",
                    status=UserStatus.active,
                    created_at=datetime.now(UTC),
                    proxy_settings={"vless": {"id": str(uuid4())}},
                )
            )
        ).inserted_primary_key[0]
        await db.execute(insert(users_groups_association).values(user_id=seeded.user_id, groups_id=group_id))
        await db.commit()
    seeded.group_id = group_id
    return seeded


async def _cleanup(session_factory, seeded: Seeded) -> None:
    async with session_factory() as db:
        await db.execute(delete(users_groups_association).where(users_groups_association.c.user_id == seeded.user_id))
        await db.execute(delete(hosts_groups_association).where(hosts_groups_association.c.group_id == seeded.group_id))
        await db.execute(
            delete(inbounds_groups_association).where(inbounds_groups_association.c.group_id == seeded.group_id)
        )
        await db.execute(delete(User).where(User.id == seeded.user_id))
        await db.execute(delete(Group).where(Group.id == seeded.group_id))
        host_ids = [*seeded.host_ids, *([seeded.orphan_host_id] if seeded.orphan_host_id else [])]
        if host_ids:
            await db.execute(delete(ProxyHost).where(ProxyHost.id.in_(host_ids)))
        await db.execute(delete(ProxyInbound).where(ProxyInbound.id.in_(list(seeded.inbounds.values()))))
        await db.commit()


async def test_group_of_hosts_provisions_the_inbounds_of_its_hosts(session_factory):
    tag_a, tag_b = (f"inbound-{uuid4().hex[:6]}" for _ in range(2))
    seeded = await _seed(session_factory, hosts=[("one", tag_a), ("two", tag_a), ("three", tag_b)])
    try:
        async with session_factory() as db:
            [payload] = await core_users(db, user_ids=[seeded.user_id])
            access = await fetch_user_access(db, seeded.user_id)
        assert sorted(payload.inbounds) == sorted([tag_a, tag_b])
        assert access.inbounds == tuple(sorted([tag_a, tag_b]))
        # nothing is granted as a whole inbound; each host is granted on its own
        assert access.full_inbounds == ()
        assert access.host_ids == tuple(sorted(seeded.host_ids))
    finally:
        await _cleanup(session_factory, seeded)


async def test_node_start_only_gets_the_tags_of_its_core(session_factory):
    tag_a, tag_b = (f"inbound-{uuid4().hex[:6]}" for _ in range(2))
    seeded = await _seed(session_factory, hosts=[("one", tag_a), ("two", tag_b)])
    try:
        async with session_factory() as db:
            [payload] = await core_users(db, inbound_tags=[tag_b])
        assert list(payload.inbounds) == [tag_b]
    finally:
        await _cleanup(session_factory, seeded)


async def test_group_of_inbounds_and_hosts_reaches_both(session_factory):
    whole, partial = (f"inbound-{uuid4().hex[:6]}" for _ in range(2))
    seeded = await _seed(session_factory, inbound_tags=[whole], hosts=[("one", partial)])
    try:
        async with session_factory() as db:
            [payload] = await core_users(db, user_ids=[seeded.user_id])
            access = await fetch_user_access(db, seeded.user_id)
        assert sorted(payload.inbounds) == sorted([whole, partial])
        assert access.full_inbounds == (whole,)
        assert access.host_ids == tuple(seeded.host_ids)
    finally:
        await _cleanup(session_factory, seeded)


async def test_group_of_inbounds_alone_is_unchanged(session_factory):
    tag = f"inbound-{uuid4().hex[:6]}"
    seeded = await _seed(session_factory, inbound_tags=[tag])
    try:
        async with session_factory() as db:
            access = await fetch_user_access(db, seeded.user_id)
        assert access == UserAccess(inbounds=(tag,), full_inbounds=(tag,), host_ids=())
    finally:
        await _cleanup(session_factory, seeded)


async def test_disabled_group_and_hosts_without_an_inbound_reach_nothing(session_factory):
    tag = f"inbound-{uuid4().hex[:6]}"
    disabled = await _seed(session_factory, hosts=[("one", tag)], disabled=True)
    orphan = await _seed(session_factory, orphan_host=True)
    try:
        async with session_factory() as db:
            assert await core_users(db, user_ids=[disabled.user_id, orphan.user_id]) == []
            assert await fetch_user_access(db, disabled.user_id) == UserAccess()
            assert await fetch_user_access(db, orphan.user_id) == UserAccess()
    finally:
        await _cleanup(session_factory, disabled)
        await _cleanup(session_factory, orphan)


async def test_loaded_groups_give_the_same_access_as_the_database(session_factory):
    whole, partial = (f"inbound-{uuid4().hex[:6]}" for _ in range(2))
    seeded = await _seed(session_factory, inbound_tags=[whole], hosts=[("one", partial), ("two", partial)])
    try:
        async with session_factory() as db:
            [user] = await get_users(db, UserListQuery(ids=[seeded.user_id]), load_group_inbounds=True)
            from_loaded_groups = await user.access()
            from_database = await fetch_user_access(db, seeded.user_id)
        assert from_loaded_groups == from_database
        assert await user.inbounds() == list(from_database.inbounds)
    finally:
        await _cleanup(session_factory, seeded)


async def test_wireguard_tags_of_a_new_users_groups_include_the_hosts_of_the_group(session_factory):
    """Users created in a group of hosts must be allocated on the WireGuard inbounds of those hosts too."""
    whole, partial = (f"inbound-{uuid4().hex[:6]}" for _ in range(2))
    seeded = await _seed(session_factory, inbound_tags=[whole], hosts=[("one", partial)])
    try:
        async with session_factory() as db:
            # inbounds only: hosts are not loaded, so tags_from_groups has to fetch them itself
            lazy = (
                (
                    await db.execute(
                        select(Group).where(Group.id == seeded.group_id).options(selectinload(Group.inbounds))
                    )
                )
                .scalars()
                .all()
            )
            assert await tags_from_groups(lazy) == {whole, partial}

        async with session_factory() as db:
            eager = (
                (
                    await db.execute(
                        select(Group)
                        .where(Group.id == seeded.group_id)
                        .options(selectinload(Group.inbounds), selectinload(Group.hosts))
                    )
                )
                .scalars()
                .all()
            )
            assert await tags_from_groups(eager) == {whole, partial}
    finally:
        await _cleanup(session_factory, seeded)


async def test_wireguard_tags_skip_disabled_groups_and_hosts_without_an_inbound(session_factory):
    disabled = await _seed(session_factory, hosts=[("one", f"inbound-{uuid4().hex[:6]}")], disabled=True)
    orphan = await _seed(session_factory, orphan_host=True)
    try:
        async with session_factory() as db:
            groups = (
                (await db.execute(select(Group).where(Group.id.in_([disabled.group_id, orphan.group_id]))))
                .scalars()
                .all()
            )
            assert await tags_from_groups(groups) == set()
    finally:
        await _cleanup(session_factory, disabled)
        await _cleanup(session_factory, orphan)


def _user(**access):
    return SimpleNamespace(
        inbounds=access.get("inbounds"), full_inbounds=access.get("full"), host_ids=access.get("hosts")
    )


def _host(host_id, tag):
    return SimpleNamespace(host_id=host_id, inbound_tag=tag)


def test_a_host_is_served_through_its_inbound_or_through_itself():
    user = _user(inbounds=["a", "b"], full=["a"], hosts=[7])
    assert user_can_use_host(user, _host(1, "a"))  # whole inbound
    assert user_can_use_host(user, _host(7, "b"))  # listed host of an inbound that is not granted whole
    assert not user_can_use_host(user, _host(8, "b"))  # another host of that inbound
    assert not user_can_use_host(user, _host(None, "b"))
    assert not user_can_use_host(user, _host(9, "c"))


def test_callers_that_only_know_the_inbounds_get_every_host_of_them():
    user = _user(inbounds=["a"])
    assert user_can_use_host(user, _host(1, "a"))
    assert not user_can_use_host(user, _host(2, "b"))
