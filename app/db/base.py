from typing import Any

from sqlalchemy import MetaData, event, make_url, text
from sqlalchemy.ext.asyncio import AsyncAttrs, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, MappedAsDataclass

from config import DatabaseSettings, database_settings


def build_engine_options(settings: DatabaseSettings) -> dict[str, Any]:
    """Build dialect-aware SQLAlchemy engine options."""
    connect_args: dict[str, Any] = {}
    if settings.is_sqlite:
        connect_args["check_same_thread"] = False
    elif settings.is_mysql:
        connect_args["connect_timeout"] = settings.connect_timeout
    elif settings.url.startswith("postgresql+asyncpg"):
        # asyncpg waits 60s by default. A timeout in the URL still wins, but it reaches asyncpg as a string,
        # which asyncpg cannot use, so pass it on as a number.
        url_timeout = make_url(settings.url).query.get("timeout")
        connect_args["timeout"] = float(url_timeout) if isinstance(url_timeout, str) else settings.connect_timeout

    options: dict[str, Any] = {
        "connect_args": connect_args,
        "echo": settings.echo_queries,
        # Keep values such as passwords out of logged errors, unless the admin asked to see the queries
        "hide_parameters": not settings.echo_queries,
    }
    if not settings.is_sqlite:
        options.update(
            pool_size=settings.pool_size,
            max_overflow=settings.max_overflow,
            pool_recycle=settings.pool_recycle,
            pool_timeout=settings.pool_timeout,
            pool_pre_ping=True,
        )
    return options


def database_pool_summary(settings: DatabaseSettings, process_count: int = 1) -> str:
    """Describe the effective connection budget without exposing the database URL."""
    if settings.is_sqlite:
        return "Database pool: SQLite driver-managed connections in WAL mode (QueuePool settings do not apply)."

    per_process = settings.connection_ceiling()
    service_ceiling = settings.connection_ceiling(process_count)
    return (
        "Database pool: "
        f"size={settings.pool_size}, max_overflow={settings.max_overflow}, timeout={settings.pool_timeout}s; "
        f"ceiling={per_process} connections/process, {service_ceiling} across {process_count} configured process(es). "
        "Independently replicated services add their own pools."
    )


engine = create_async_engine(database_settings.url, **build_engine_options(database_settings))

if database_settings.is_sqlite:
    # WAL mode lets readers proceed concurrently with the single writer, preventing
    # "database is locked" errors under async workloads. busy_timeout makes SQLite
    # retry for up to 5 s on a locked write instead of failing immediately.
    @event.listens_for(engine.sync_engine, "connect")
    def _set_sqlite_pragmas(dbapi_conn, _connection_record):
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.close()

elif database_settings.is_mysql:
    # GROUP_CONCAT output is cut at group_concat_max_len (1024 bytes by default on
    # MySQL); node payloads join every inbound tag of a user with it. 16 MiB is
    # far more than any user's tag list and valid on MySQL and MariaDB.
    # Times are stored in UTC, while NOW() and CURRENT_TIMESTAMP follow the session
    # time zone, which is the one of the server by default. An offset, unlike a
    # name such as "UTC", does not need the time zone tables of the server.
    @event.listens_for(engine.sync_engine, "connect")
    def _set_mysql_session(dbapi_conn, _connection_record):
        cursor = dbapi_conn.cursor()
        cursor.execute("SET SESSION group_concat_max_len = 16777216")
        cursor.execute("SET SESSION time_zone = '+00:00'")
        cursor.close()


SessionLocal = async_sessionmaker(autocommit=False, autoflush=False, expire_on_commit=False, bind=engine)


async def begin_immediate_if_sqlite(db: AsyncSession) -> None:
    """Serialize a SQLite read-then-write transaction before its first read."""
    if db.bind is None or db.bind.dialect.name != "sqlite":
        return

    # Authentication and validation can leave a read-only implicit transaction
    # open on the request-scoped session. End it before acquiring SQLite's single
    # writer slot; otherwise BEGIN IMMEDIATE would be nested and fail.
    if db.in_transaction():
        await db.rollback()
    await db.execute(text("BEGIN IMMEDIATE"))


naming_convention = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

metadata = MetaData(naming_convention=naming_convention)


class Base(DeclarativeBase, MappedAsDataclass, AsyncAttrs):
    metadata = metadata


class GetDB:  # Context Manager
    def __init__(self):
        self.db = SessionLocal()

    async def __aenter__(self):
        return self.db

    async def __aexit__(self, exc_type, exc_value, traceback):
        try:
            if exc_type is not None:
                # Rollback on any exception
                await self.db.rollback()
        except Exception:
            pass
        finally:
            # Always close the session to return connection to pool
            try:
                await self.db.close()
            except Exception:
                pass


async def get_db():  # Dependency
    async with GetDB() as db:
        yield db
