"""Which database errors are worth another attempt."""

DEADLOCK_MAX_RETRIES = 5


def mysql_errno(err) -> int | None:
    orig = getattr(err, "orig", err)
    args = getattr(orig, "args", None)
    if args and isinstance(args[0], int):
        return args[0]
    return None


def is_retriable_db_error(err) -> bool:
    """A deadlock or lock wait timeout: the transaction was rolled back and may work when repeated."""
    if mysql_errno(err) in (1213, 1205):
        return True
    orig = getattr(err, "orig", err)
    # The asyncpg and psycopg adapters expose the SQLSTATE as `sqlstate`, psycopg2 as `pgcode`
    if "40P01" in (getattr(orig, "sqlstate", None), getattr(orig, "pgcode", None)):
        return True
    message = str(err).lower()
    return "deadlock" in message or "lock wait timeout" in message or "database is locked" in message
