"""Buffer request_count increments for API keys without max_requests.

For an unlimited key the counter is only a statistic, yet an UPDATE per request
makes all requests of that key wait for one row lock. Such requests are counted
in memory and added to the row on a short interval and at shutdown. Keys with a
limit never use this buffer: they keep the atomic conditional UPDATE, so the
limit holds across processes.

Each process has its own buffer. The stored counter lags by up to
FLUSH_INTERVAL_SECONDS, and a crashed process loses its unflushed requests.
"""

from __future__ import annotations

import asyncio
import contextlib

from sqlalchemy import update

from app.db import GetDB
from app.db.models import APIKey
from app.lifecycle import on_shutdown, on_startup
from app.utils.logger import get_logger
from config import runtime_settings

logger = get_logger("api-key-usage-buffer")

FLUSH_INTERVAL_SECONDS = 5.0

# Keyed by (id, key_hash): a revoked key gets a new hash and its counter is reset,
# and SQLite may give a deleted key's id to a new key; neither must inherit old requests.
_pending: dict[tuple[int, str], int] = {}
_drain_lock = asyncio.Lock()
_flush_task: asyncio.Task | None = None


def record_api_key_usage(key_id: int, key_hash: str, count: int = 1) -> None:
    """Count requests of an unlimited key in memory."""
    _pending[(key_id, key_hash)] = _pending.get((key_id, key_hash), 0) + count


def buffered_api_key_usage(key_id: int, key_hash: str) -> int:
    """This process's requests that are not in the stored counter yet."""
    return _pending.get((key_id, key_hash), 0)


async def flush_api_key_usage() -> None:
    """Add the buffered requests to request_count.

    Requests of a key that was deleted or revoked in the meantime match no row and are dropped.
    What could not be written stays buffered.
    """
    async with _drain_lock:
        batch = dict(_pending)
        _pending.clear()
        try:
            async with GetDB() as db:
                # One short transaction per key: holding several row locks at once
                # could deadlock with a bulk delete of keys.
                for key_id, key_hash in sorted(batch):
                    await db.execute(
                        update(APIKey)
                        .where(APIKey.id == key_id, APIKey.key_hash == key_hash)
                        .values(request_count=APIKey.request_count + batch[(key_id, key_hash)])
                    )
                    await db.commit()
                    del batch[(key_id, key_hash)]
        except Exception:
            logger.exception("Failed to save the request count of %s API key(s), will retry", len(batch))
            raise
        finally:
            for (key_id, key_hash), count in batch.items():
                record_api_key_usage(key_id, key_hash, count)


async def _flush_loop() -> None:
    while True:
        await asyncio.sleep(FLUSH_INTERVAL_SECONDS)
        if _pending:
            with contextlib.suppress(Exception):  # logged above
                # Shielded: a shutdown during a flush waits for it in the final flush instead of cutting it off.
                await asyncio.shield(flush_api_key_usage())


@on_startup
async def start_api_key_usage_flusher() -> None:
    global _flush_task
    if runtime_settings.role.runs_panel and (_flush_task is None or _flush_task.done()):
        _flush_task = asyncio.create_task(_flush_loop(), name="api_key_usage_flush_loop")


@on_shutdown
async def stop_api_key_usage_flusher() -> None:
    global _flush_task
    task, _flush_task = _flush_task, None
    if task is not None:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    with contextlib.suppress(Exception):  # logged above
        await flush_api_key_usage()
