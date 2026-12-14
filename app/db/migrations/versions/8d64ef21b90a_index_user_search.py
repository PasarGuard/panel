"""Accelerate substring searches without changing the user or note columns."""

import logging

import sqlalchemy as sa
from alembic import op

from app.db.migrations.user_search import install_sqlite_sync, postgres_indexes

TRIGRAM_INDEXES = {
    "ix_users_username_trgm": "USING gin (username gin_trgm_ops)",
    "ix_users_note_trgm": "USING gin (note gin_trgm_ops)",
}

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

    install_sqlite_sync(conn)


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
            END $$;
        """)
        if op.get_context().as_sql or conn.scalar(
            sa.text(
                "SELECT EXISTS (SELECT FROM pg_opclass WHERE opcname = 'gin_trgm_ops' "
                "AND pg_opclass_is_visible(oid))"
            )
        ):
            postgres_indexes(TRIGRAM_INDEXES)


def downgrade():
    conn = op.get_bind()
    if conn.dialect.name == "sqlite":
        for suffix in ("ai", "ad", "au"):
            op.execute(f"DROP TRIGGER IF EXISTS users_search_{suffix}")
        op.execute("DROP TABLE IF EXISTS users_search_fts")
    elif conn.dialect.name == "postgresql":
        postgres_indexes(TRIGRAM_INDEXES, drop=True)
