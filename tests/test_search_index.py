"""Check the optional search index against the original escaped SQL predicate."""

from datetime import UTC, datetime, timedelta
from importlib import import_module

import pytest
from sqlalchemy import delete, text, update
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.db.base import Base
from app.db.crud.user import get_users, get_users_count_metrics, get_users_simple
from app.db.models import Admin, User, UserStatus
from app.models.user import UserListQuery, UserSimpleListQuery

migration = import_module("app.db.migrations.versions.8d64ef21b90a_index_user_search")


@pytest.fixture
async def search_db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with AsyncSession(engine, expire_on_commit=False) as db:
            yield db
    finally:
        await engine.dispose()


async def _install(db):
    connection = await db.connection()
    await connection.run_sync(migration._sqlite_index)
    if not await db.scalar(text("SELECT 1 FROM sqlite_master WHERE name='users_search_fts'")):
        pytest.skip("SQLite trigram tokenizer unavailable")


async def _results(db, term):
    users, total = await get_users(
        db,
        UserListQuery(search=term, sort=["-created_at"], limit=5),
        return_with_count=True,
        load_usage_logs=False,
    )
    simple, count = await get_users_simple(db, UserSimpleListQuery(search=term, limit=5))
    return ([u.id for u in users], total, [row[0] for row in simple], count)


async def test_exact_results_and_fallback_for_broad_search(search_db):
    db = search_db
    db.add_all([User(username=f"Test_{i:04d}") for i in range(510)])
    db.add_all(
        [
            User(username="unique", note='hello "quote" %_! 123/456 یاور نمونه'),
            User(username="other", note="TEST_0004"),
            User(username="ABC", note="UPPER"),
            User(username="abc", note="lower"),
        ]
    )
    await db.flush()
    terms = ["Test", "Te", "TEST_0004", "abc", "ABC", "123/456", '"quote"', "%_!", "یاور", "UPPER", "missing"]
    expected = [await _results(db, term) for term in terms]
    await _install(db)
    assert [await _results(db, term) for term in terms] == expected
    assert expected[0][1] == 511


async def test_index_tracks_edits_deletes_and_rollback(search_db):
    db = search_db
    await _install(db)
    admin = Admin(username="owner", hashed_password="test")
    db.add(admin)
    await db.flush()
    user = User(username="original", note="previous", admin_id=admin.id)
    db.add_all([user, User(username="foreign", note="previous", admin_id=42)])
    await db.commit()
    assert (await _results(db, "previous"))[1] == 2
    assert (await _results(db, "previous"))[3] == 0
    scoped = await get_users(db, UserListQuery(search="previous", admin_ids=[admin.id]), load_usage_logs=False)
    assert [row.id for row in scoped] == [user.id]
    await db.execute(update(User).where(User.id == user.id).values(username="renamed", note="replacement"))
    await db.execute(update(User).values(used_traffic=9))
    assert (await _results(db, "original"))[1] == 0
    assert (await _results(db, "renamed"))[1] == 1
    assert (await _results(db, "replacement"))[1] == 1
    await db.execute(delete(User).where(User.id == user.id))
    assert (await _results(db, "replacement"))[1] == 0
    await db.rollback()
    assert (await _results(db, "original"))[1] == 1
    assert (await _results(db, "previous"))[1] == 2


async def test_global_status_subset_includes_unowned_and_online_outside_subset(search_db):
    db = search_db
    statuses = [UserStatus.active]
    window = timedelta(minutes=2)
    assert await get_users_count_metrics(db, statuses, window) == ({"active": 0, "total": 0}, 0)
    db.add_all(
        [User(username="unowned"), User(username="off", status=UserStatus.disabled, online_at=datetime.now(UTC))]
    )
    await db.flush()
    assert await get_users_count_metrics(db, statuses, window) == ({"active": 1, "total": 1}, 1)
