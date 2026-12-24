from sqlalchemy import and_, select, true
from sqlalchemy.ext.asyncio import AsyncSession


def locked_in_id_order(db: AsyncSession, model, *conditions):
    """WHERE clause for a multi-row UPDATE of `model` rows that locks them in primary key order on PostgreSQL.

    PostgreSQL locks the rows of a multi-row UPDATE in plan order (hash or heap order), while the usage job and
    the usage reset lock users in id order. Two such writers can each hold a row the other one needs and
    deadlock. On PostgreSQL this returns `id IN (SELECT id ... ORDER BY id FOR NO KEY UPDATE)`: one statement,
    so the UPDATE only touches rows it locked in id order. A separate locking SELECT would leave a gap in which
    a row that starts matching the conditions is updated without that lock.

    FOR NO KEY UPDATE is the lock the UPDATE itself takes. FOR UPDATE would also wait for the FOR KEY SHARE locks
    that inserts into referencing tables (usage history, reset logs) take on the rows.

    MySQL already updates in clustered primary key order, and a locking read ordered by id could lock more rows
    there than the UPDATE itself under REPEATABLE READ. SQLite has no row locks. Both get the conditions as is.
    """
    if db.bind.dialect.name != "postgresql":
        return and_(true(), *conditions)
    # correlate(None): inside an UPDATE of the same table the subquery must keep its own FROM
    locked = select(model.id).where(*conditions).order_by(model.id).with_for_update(key_share=True).correlate(None)
    return model.id.in_(locked)
