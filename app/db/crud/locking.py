from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession


async def lock_rows_in_id_order(db: AsyncSession, model, *conditions) -> None:
    """Lock the rows a multi-row write is about to change, in primary key order, on PostgreSQL.

    PostgreSQL locks the rows of a multi-row UPDATE in plan order (hash or heap order), while the usage
    job and the usage reset lock users in id order. Two such writers can each hold a row the other one
    needs and deadlock. Taking the locks in id order first makes every writer queue the same way.

    The lock is FOR NO KEY UPDATE, the one the UPDATE itself takes: FOR UPDATE would also wait for the FOR KEY
    SHARE locks that inserts into referencing tables (usage history, reset logs) take on the users.

    MySQL already updates in clustered primary key order, and a locking read ordered by id could lock more
    rows there than the UPDATE itself under REPEATABLE READ. SQLite has no row locks.
    """
    if db.bind.dialect.name != "postgresql":
        return
    await db.execute(select(model.id).where(*conditions).order_by(model.id).with_for_update(key_share=True))
