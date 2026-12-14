import os
from importlib import import_module
from io import StringIO
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations

fts = import_module("app.db.migrations.versions.8d64ef21b90a_index_user_search")
rank = import_module("app.db.migrations.versions.47b25ecf931d_index_user_search_rank")


def test_sqlite_batch_rebuild_restores_triggers_and_reindexes_intervening_writes(tmp_path):
    # Run a synthetic future revision through the real env.py, including its
    # on_version_apply hook, without editing the project's revision history.
    (tmp_path / "batch.py").write_text(
        """
from alembic import op
import sqlalchemy as sa

revision = "future_batch"
down_revision = "47b25ecf931d"

def upgrade():
    with op.batch_alter_table("users", recreate="always") as batch:
        batch.add_column(sa.Column("extra", sa.Text()))
    op.execute("UPDATE users SET note='during' WHERE id=1")

def downgrade():
    with op.batch_alter_table("users", recreate="always") as batch:
        batch.drop_column("extra")
""",
        encoding="utf-8",
    )
    cfg = Config()
    migrations = Path("app/db/migrations").resolve()
    cfg.set_main_option("script_location", str(migrations))
    cfg.set_main_option("path_separator", "os")
    cfg.set_main_option("version_locations", os.pathsep.join([str(migrations / "versions"), str(tmp_path)]))
    engine = sa.create_engine("sqlite://")
    with engine.connect() as conn:
        cfg.attributes["connection"] = conn
        conn.exec_driver_sql("CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT, note TEXT)")
        conn.exec_driver_sql("INSERT INTO users VALUES (1, 'initial', 'before')")
        fts._sqlite_index(conn)
        if not conn.exec_driver_sql("SELECT 1 FROM sqlite_master WHERE name='users_search_fts'").scalar():
            pytest.skip("SQLite trigram tokenizer unavailable")
        conn.exec_driver_sql("CREATE INDEX ix_users_lower_username ON users (lower(username))")
        conn.commit()
        command.stamp(cfg, rank.revision)
        command.upgrade(cfg, "future_batch")

        def matches(term):
            return (
                conn.exec_driver_sql("SELECT rowid FROM users_search_fts WHERE users_search_fts MATCH ?", (term,))
                .scalars()
                .all()
            )

        assert matches("during") == [1]
        assert not matches("before")
        for direction in ("upgrade", "downgrade"):
            if direction == "downgrade":
                conn.commit()
                command.downgrade(cfg, rank.revision)
            assert conn.exec_driver_sql("SELECT 1 FROM sqlite_master WHERE name='ix_users_lower_username'").scalar()
            conn.exec_driver_sql("INSERT INTO users (id, username) VALUES (2, 'added')")
            assert matches("added") == [2]
            conn.exec_driver_sql("UPDATE users SET username='changed', note='updated' WHERE id=2")
            assert not matches("added")
            assert matches("changed") == matches("updated") == [2]
            conn.exec_driver_sql("DELETE FROM users WHERE id=2")
            assert not matches("updated")
            conn.exec_driver_sql("INSERT INTO users_search_fts(users_search_fts,rank) VALUES('integrity-check',1)")


@pytest.mark.parametrize("migration", [fts, rank])
@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
def test_postgres_search_indexes_use_concurrent_ddl_outside_transactions(migration, direction):
    output = StringIO()
    ctx = MigrationContext.configure(dialect_name="postgresql", opts={"as_sql": True, "output_buffer": output})
    with Operations.context(ctx), ctx.begin_transaction():
        getattr(migration, direction)()

    sql = output.getvalue()
    ddl = "CREATE INDEX" if direction == "upgrade" else "DROP INDEX"
    expected = 2 if migration is fts else 1
    assert sql.count(ddl) == expected
    outside = sql.split("COMMIT;", 1)[1].split("BEGIN;", 1)[0]
    assert outside.count(f"{ddl} CONCURRENTLY IF ") == expected


def test_offline_postgres_trigrams_are_conditional_at_apply_time():
    output = StringIO()
    ctx = MigrationContext.configure(dialect_name="postgresql", opts={"as_sql": True, "output_buffer": output})
    with Operations.context(ctx), ctx.begin_transaction():
        fts.upgrade()

    # Each SELECT must be sent by \gexec, without a terminating semicolon.
    # An unavailable operator class must yield zero commands for psql to run.
    outside = output.getvalue().split("COMMIT;", 1)[1].split("BEGIN;", 1)[0]
    queries = [q.strip() for q in outside.split(r"\gexec") if q.strip()]
    assert len(queries) == 2
    for name, query in zip(fts.TRIGRAM_INDEXES, queries, strict=True):
        assert query.startswith(f"SELECT 'CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} ")
        assert "WHERE EXISTS" in query
        assert "opcname = 'gin_trgm_ops'" in query
        assert "pg_opclass_is_visible(oid)" in query
        assert ";" not in query
