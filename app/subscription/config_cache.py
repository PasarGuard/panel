"""Short in-process TTL cache for generated subscription payloads.

Client apps poll /sub far more often than hosts or user settings change.
A few seconds of reuse avoids rebuilding JSON/YAML on every pull. Each
Uvicorn worker has its own cache (same model as the sub-update buffer).
"""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from typing import Any

SUB_CONFIG_CACHE_TTL_S = 15
SUB_CONFIG_CACHE_MAX = 4096

_cache: OrderedDict[tuple, tuple[float, str | bytes]] = OrderedDict()
_generation = 0
_inflight: dict[tuple, asyncio.Task[str | bytes]] = {}


def make_sub_config_key(
    user: Any,
    config_format: str,
    as_base64: bool,
    randomize_order: bool,
    *,
    as_bytes: bool = False,
) -> tuple:
    expire = getattr(user, "expire", None)
    expire_key = expire.timestamp() if hasattr(expire, "timestamp") else expire
    status = getattr(user, "status", None)
    status_key = status.value if hasattr(status, "value") else status
    inbounds = getattr(user, "inbounds", None) or ()
    proxy_settings = getattr(user, "proxy_settings", None)
    # Every protocol builder reads per-user proxy settings. In particular, a
    # cached links subscription otherwise keeps old Shadowsocks credentials
    # after the user is updated (WireGuard was the only format keyed on these).
    if proxy_settings is not None and hasattr(proxy_settings, "model_dump_json"):
        proxy_key = proxy_settings.model_dump_json()
    else:
        proxy_key = ""
    return (
        _generation if config_format == "wireguard" else 0,
        getattr(user, "id", None),
        config_format,
        bool(as_base64),
        bool(randomize_order),
        status_key,
        getattr(user, "data_limit", None),
        getattr(user, "used_traffic", None) if config_format == "wireguard" else None,
        expire_key,
        tuple(inbounds),
        proxy_key,
        as_bytes,
    )


def get_sub_config(key: tuple) -> str | bytes | None:
    item = _cache.get(key)
    if item is None:
        return None
    expires_at, value = item
    if expires_at <= time.monotonic():
        _cache.pop(key, None)
        return None
    _cache.move_to_end(key)
    return value


def put_sub_config(key: tuple, value: str | bytes) -> None:
    _cache[key] = (time.monotonic() + SUB_CONFIG_CACHE_TTL_S, value)
    _cache.move_to_end(key)
    while len(_cache) > SUB_CONFIG_CACHE_MAX:
        _cache.popitem(last=False)


async def get_or_create_sub_config(key: tuple, factory: Callable[[], Awaitable[str | bytes]]) -> str | bytes:
    """Return a cached config and coalesce concurrent renders for the same key."""
    cached = get_sub_config(key)
    if cached is not None:
        return cached

    # No await between lookup and registration. The task owns the cache write and the cleanup, so both happen
    # even when the last HTTP client disconnects before the render finishes.
    task = _inflight.get(key)
    if task is None:
        generation = _generation

        async def render() -> str | bytes:
            value = await factory()
            # A clear during the render means the value was built from old hosts or settings.
            if generation == _generation:
                put_sub_config(key, value)
            return value

        task = asyncio.create_task(render(), name="subscription-config-render")
        _inflight[key] = task

        def forget(done: asyncio.Task[str | bytes]) -> None:
            if _inflight.get(key) is done:
                _inflight.pop(key)
            if not done.cancelled():
                done.exception()

        task.add_done_callback(forget)

    return await asyncio.shield(task)


def clear_sub_config_cache() -> None:
    global _generation
    _generation += 1
    _cache.clear()
    _inflight.clear()
