"""Accelerate substring searches without changing the user or note columns."""

import logging

import sqlalchemy as sa
from alembic import op

revision = "8d64ef21b90a"
down_revision = "d6e8a12c9b45"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration")


def _sqlite_index(conn):
    try:
        conn.exec_driver_sql(
            "CREATE VIRTUAL TABLE users_search_fts USING fts5("
            "username, note, content='users', content_rowid='id', tokenize='trigram')"
        )
    except sa.exc.OperationalError as exc:
        if not any(msg in str(exc.orig).lower() for msg in ("no such module: fts5", "no such tokenizer: trigram")):
            raise
        logger.warning("SQLite trigram indexing unavailable, using ordinary user search")
        return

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


def upgrade():
    conn = op.get_bind()
    if conn.dialect.name == "sqlite":
        _sqlite_index(conn)
    elif conn.dialect.name == "postgresql":
        # A managed database may forbid installing extensions. Leave the existing
        # ILIKE queries usable when the administrator has not enabled pg_trgm.
        op.execute("""
            DO $$
            BEGIN
                IF NOT EXISTS (SELECT FROM pg_extension WHERE extname = 'pg_trgm') THEN
                    BEGIN
                        CREATE EXTENSION IF NOT EXISTS pg_trgm;
                    EXCEPTION WHEN insufficient_privilege OR undefined_file OR feature_not_supported THEN
                        RAISE WARNING 'pg_trgm unavailable, using ordinary user search';
                        RETURN;
                    END;
                END IF;
                IF to_regclass('users') IS NOT NULL AND EXISTS (
                    SELECT FROM pg_opclass WHERE opcname = 'gin_trgm_ops' AND pg_opclass_is_visible(oid)
                ) THEN
                    CREATE INDEX ix_users_username_trgm ON users USING gin (username gin_trgm_ops);
                    CREATE INDEX ix_users_note_trgm ON users USING gin (note gin_trgm_ops);
                END IF;
            END $$;
        """)


def downgrade():
    conn = op.get_bind()
    if conn.dialect.name == "sqlite":
        for suffix in ("ai", "ad", "au"):
            op.execute(f"DROP TRIGGER IF EXISTS users_search_{suffix}")
        op.execute("DROP TABLE IF EXISTS users_search_fts")
    elif conn.dialect.name == "postgresql":
        op.execute("DROP INDEX IF EXISTS ix_users_note_trgm")
        op.execute("DROP INDEX IF EXISTS ix_users_username_trgm")
