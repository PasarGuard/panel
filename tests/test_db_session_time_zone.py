"""Times are stored in UTC, so the database clock has to be read in UTC too, whatever time zone the server uses."""

from datetime import UTC, datetime as dt, timedelta as td
from uuid import uuid4

import pytest
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.db import base
from app.db.crud.node import get_nodes_to_reset_usage
from app.db.crud.user import (
    _cleanup_target_user_conditions,
    get_active_to_expire_users,
    get_on_hold_to_active_users,
    get_users_to_reset_data_usage,
)
from app.db.models import DataLimitResetStrategy, Node, NodeStatus, User, UserStatus
from config import database_settings

# The tests commit nothing: closing the session drops their rows
pytestmark = pytest.mark.skipif(not database_settings.is_mysql, reason="NOW() is UTC or time zone aware on the others")


@pytest.fixture(params=["+00:00", "+03:30", "-05:00"])
async def engine(request):
    """Connections to a server with the given time zone, set up the way the app sets up its own."""
    engine = create_async_engine(database_settings.url, poolclass=NullPool)

    def set_server_time_zone(dbapi_conn, _connection_record):
        cursor = dbapi_conn.cursor()
        cursor.execute(f"SET SESSION time_zone = '{request.param}'")
        cursor.close()

    event.listen(engine.sync_engine, "connect", set_server_time_zone)
    event.listen(engine.sync_engine, "connect", base._set_mysql_session)
    yield engine
    await engine.dispose()


async def test_users_expire_at_their_own_time(engine):
    async with AsyncSession(engine) as db:
        now = dt.now(UTC)
        past, future = User(username=f"past_{uuid4().hex[:8]}"), User(username=f"future_{uuid4().hex[:8]}")
        past.expire, future.expire = now - td(hours=1), now + td(hours=1)
        db.add_all([past, future])
        await db.flush()
        names = {past.username, future.username}

        assert names & {user.username for user in await get_active_to_expire_users(db)} == {past.username}
        # The cleanup deletes what this selects
        expired = await db.scalars(select(User.username).where(*_cleanup_target_user_conditions()))
        assert names & set(expired) == {past.username}


async def test_on_hold_users_start_at_their_timeout(engine):
    async with AsyncSession(engine) as db:
        now = dt.now(UTC)
        past, future = (
            User(username=f"hold_{uuid4().hex[:8]}", status=UserStatus.on_hold, on_hold_timeout=now + td(hours=hours))
            for hours in (-1, 1)
        )
        db.add_all([past, future])
        await db.flush()

        names = {past.username, future.username}
        assert names & {user.username for user in await get_on_hold_to_active_users(db)} == {past.username}


async def test_daily_usage_is_reset_after_a_whole_day(engine):
    async with AsyncSession(engine) as db:
        now = dt.now(UTC)
        users, nodes = [], []
        for hours in (25, 23):
            name = f"day_{uuid4().hex[:8]}"
            user = User(username=name, data_limit_reset_strategy=DataLimitResetStrategy.day)
            node = Node(
                name=name,
                address="203.0.113.10",
                port=62050,
                api_port=62051,
                server_ca="",
                api_key=None,
                core_config_id=None,
                status=NodeStatus.connected,
                data_limit_reset_strategy=DataLimitResetStrategy.day,
            )
            user.created_at = node.created_at = now - td(hours=hours)
            users.append(user)
            nodes.append(node)
        db.add_all([*users, *nodes])
        await db.flush()

        names = {user.username for user in users}
        assert names & {user.username for user in await get_users_to_reset_data_usage(db)} == {users[0].username}
        assert names & {node.name for node in await get_nodes_to_reset_usage(db)} == {nodes[0].name}
