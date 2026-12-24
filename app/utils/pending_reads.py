import asyncio
from collections.abc import Awaitable, Callable, Hashable


class PendingReads[T]:
    """Share overlapping reads only. The caller that starts a read owns its resources."""

    def __init__(self):
        self._pending: dict[tuple[asyncio.AbstractEventLoop, Hashable], asyncio.Future[T]] = {}

    async def run(self, key: Hashable, read: Callable[[], Awaitable[T]]) -> T:
        loop = asyncio.get_running_loop()
        identity = (loop, key)
        while (pending := self._pending.get(identity)) is not None:
            try:
                return await asyncio.shield(pending)
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling() or not pending.cancelled():
                    raise
                # The owner disconnected. Re-elect a reader with its own DB session.

        pending = self._pending[identity] = loop.create_future()
        try:
            value = await read()
            pending.set_result(value)
            return value
        except asyncio.CancelledError:
            pending.cancel()
            raise
        except BaseException as exc:
            pending.set_exception(exc)
            pending.exception()  # No unobserved exception if there were no other readers.
            raise
        finally:
            del self._pending[identity]
