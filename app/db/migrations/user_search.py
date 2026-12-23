"""Maintain the dialect-specific user search indexes across Alembic revisions."""

import sqlalchemy as sa
from alembic import op


def install_sqlite_sync(conn):
    """Replace the complete trigger set and include writes made during a table rebuild."""
    for suffix in ("ai", "ad", "au"):
        conn.exec_driver_sql(f"DROP TRIGGER IF EXISTS users_search_{suffix}")
    add = "INSERT INTO users_search_fts(rowid, username, note) VALUES (new.id, new.username, new.note);"
    remove = (
        "INSERT INTO users_search_fts(users_search_fts, rowid, username, note) "
        "VALUES ('delete', old.id, old.username, old.note);"
    )
    conn.exec_driver_sql(f"CREATE TRIGGER users_search_ai AFTER INSERT ON users BEGIN {add} END")
    conn.exec_driver_sql(f"CREATE TRIGGER users_search_ad AFTER DELETE ON users BEGIN {remove} END")
    # Traffic accounting updates users constantly. Only maintain indexed columns.
    conn.exec_driver_sql(
        "CREATE TRIGGER users_search_au AFTER UPDATE OF id, username, note ON users "
        "WHEN old.id IS NOT new.id OR old.username IS NOT new.username OR old.note IS NOT new.note "
        f"BEGIN {remove} {add} END"
    )
    conn.exec_driver_sql("INSERT INTO users_search_fts(users_search_fts) VALUES ('rebuild')")


def restore_sqlite_search(*, ctx, heads, **_):
    """Alembic batch recreation drops triggers and expression indexes with the old users table."""
    conn = ctx.connection
    if conn.dialect.name != "sqlite":
        return
    objects = set(
        conn.exec_driver_sql(
            "SELECT name FROM sqlite_master WHERE (type='table' AND name='users_search_fts') "
            "OR (type='trigger' AND tbl_name='users' AND name IN "
            "('users_search_ai','users_search_ad','users_search_au'))"
        ).scalars()
    )
    if "users_search_fts" in objects and len(objects) != 4:
        install_sqlite_sync(conn)
        if "8d64ef21b90a" not in heads:
            conn.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_users_lower_username ON users (lower(username))")


def postgres_indexes(definitions, *, drop=False, requires: str | None = None):
    """CONCURRENTLY cannot run in a transaction or inside the extension DO block."""
    ctx = op.get_context()
    if requires and not ctx.as_sql and not op.get_bind().scalar(sa.text(f"SELECT {requires}")):
        return
    with ctx.autocommit_block():
        for name, definition in definitions.items():
            # A cancelled concurrent build can leave an invalid index. A plain
            # IF NOT EXISTS would silently keep it on the next upgrade attempt.
            if drop or (
                not ctx.as_sql
                and op.get_bind().scalar(
                    sa.text(
                        "SELECT NOT indisvalid FROM pg_catalog.pg_index "
                        "WHERE indrelid = 'users'::regclass AND indexrelid = to_regclass(:name)"
                    ),
                    {"name": name},
                )
            ):
                op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
            if not drop:
                ddl = f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} ON users {definition}"
                if requires and ctx.as_sql:
                    # psql runs only returned commands, outside the extension DO block.
                    # static_output avoids terminating the SELECT before \gexec.
                    quoted = ddl.replace("'", "''")
                    ctx.impl.static_output(f"SELECT '{quoted}' WHERE {requires}\n\\gexec")
                else:
                    op.execute(ddl)
