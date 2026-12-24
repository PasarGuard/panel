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


async def test_broad_ranked_pages_and_deep_sorts_match_unpaged_results(search_db):
    db = search_db
    owner = Admin(username="scope", hashed_password="test")
    db.add(owner)
    await db.flush()
    await db.execute(
        text("""
            WITH RECURSIVE seq(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM seq WHERE i<1100)
            INSERT INTO users (username, admin_id, created_at, status, used_traffic, data_limit_reset_strategy, note)
            SELECT printf('term_%04d', i), :owner, datetime('2026-01-01'), 'active', i%3, 'no_reset', NULL FROM seq
        """),
        {"owner": owner.id},
    )
    db.add_all(
        [
            User(username="tErM", admin_id=owner.id),
            User(username="TERM", admin_id=owner.id),
            User(username="term", admin_id=owner.id),
            User(username="other", note="Term", admin_id=owner.id),
            User(username="Term"),
        ]
    )
    await db.flush()
    await _install(db)
    await db.execute(text("CREATE INDEX ix_users_lower_username ON users (lower(username))"))
    for search, sort in [
        ("Term", []),
        ("Term", ["-created_at"]),
        ("term", ["username"]),
        ("Term", ["-hwid_count", "online_at", "used_traffic"]),
        ("", ["created_at"]),
        ("", ["-used_traffic"]),
    ]:
        query = UserListQuery(search=search, admin=[owner.username], sort=sort)
        expected = await get_users(db, query, load_usage_logs=False)
        assert len(expected) == 1104
        if search == "term":
            assert expected[0].username == "term"
        for offset in (0, 1, 2, 3, 1000, 1103, 1104, 1500):
            page = query.model_copy(update={"offset": offset, "limit": 2})
            users, total = await get_users(
                db,
                page,
                return_with_count=True,
                load_usage_logs=False,
                load_hwid_count=True,
                load_lifetime_used_traffic=True,
            )
            assert total == len(expected)
            assert [u.id for u in users] == [u.id for u in expected[offset : offset + 2]]
            assert all(u.hwid_count == u.reseted_usage == 0 for u in users)

    simple = UserSimpleListQuery(search="term", sort=["-id"])
    all_rows, count = await get_users_simple(db, simple, admin=owner)
    assert count == 1103
    for offset in (0, 1, 3, 1000, 1102, 1103):
        page, total = await get_users_simple(db, simple.model_copy(update={"offset": offset, "limit": 2}), admin=owner)
        assert total == count
        assert page == all_rows[offset : offset + 2]


@pytest.mark.parametrize("case_sensitive", [False, True])
async def test_sqlite_search_preserves_literal_matching_and_case(search_db, case_sensitive):
    db = search_db
    db.add_all([User(username="Ab_C"), User(username="AbXC"), User(username="other", note="ab_c/100%")])
    await db.flush()
    if case_sensitive:
        await db.execute(text("PRAGMA case_sensitive_like=ON"))
    assert (await _results(db, "aB_c"))[1::2] == (2, 1)
    assert (await _results(db, "/100%"))[1::2] == (1, 0)


async def test_search_does_not_trust_fts_with_missing_sync_trigger(search_db):
    db = search_db
    await _install(db)
    await db.execute(text("DROP TRIGGER users_search_ai"))
    db.add(User(username="not_indexed"))
    await db.flush()
    assert (await _results(db, "not_indexed"))[1::2] == (1, 1)


@pytest.mark.parametrize("search", ["", "broad"])
async def test_deep_compound_pages_match_independent_nulls_last_order(search_db, search):
    db = search_db
    await db.execute(
        text("""
            WITH RECURSIVE seq(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM seq WHERE i<2400)
            INSERT INTO users (id, username, created_at, status, used_traffic, data_limit_reset_strategy,
                               online_at, edit_at)
            SELECT i, printf('broad_%04d', i), datetime('2026-01-01'), 'active', i%3, 'no_reset',
                CASE WHEN i%2 THEN datetime('2026-01-01','+'||(i%5)||' days') END,
                CASE WHEN i%4 THEN datetime('2026-01-01','+'||(i%7)||' days') END
            FROM seq
        """)
    )

    # online_at DESC NULLS LAST, edit_at ASC NULLS LAST, traffic DESC,
    # then the deterministic id tie-breaker in the last sort direction.
    def key(i):
        return (-(i % 5) if i % 2 else 1, i % 7 if i % 4 else 7, -(i % 3), -i)

    expected = sorted(range(1, 2401), key=key)
    for offset in (999, 1000, 1175, 1200, 1800, 2375, 2400):
        query = UserListQuery(search=search, sort=["-online_at", "edit_at", "-used_traffic"], offset=offset, limit=50)
        users, total = await get_users(db, query, return_with_count=True, load_usage_logs=False)
        assert total == len(expected)
        assert [user.id for user in users] == expected[offset : offset + 50]
