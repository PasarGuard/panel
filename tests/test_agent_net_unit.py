"""Unit tests for the SSRF-protected fetcher: resolver pinning, redirects and body reads."""

from __future__ import annotations

import socket
from types import SimpleNamespace

import pytest

from app.agent import net


def _answer(host: str, port: int = 443) -> dict[str, object]:
    return {"hostname": host, "host": host, "port": port, "family": socket.AF_INET, "proto": 0, "flags": 0}


class _StubReader:
    """A body reader that returns at most ``limit`` bytes, like aiohttp's ``StreamReader``."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = list(chunks)

    async def read(self, limit: int) -> bytes:
        if not self._chunks:
            return b""
        chunk = self._chunks[0]
        if len(chunk) <= limit:
            self._chunks.pop(0)
            return chunk
        self._chunks[0] = chunk[limit:]
        return chunk[:limit]


@pytest.mark.asyncio
async def test_resolver_rejects_a_private_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    resolver = net._PublicResolver()

    async def fake_resolve(host: str, port: int = 0, family: int = socket.AF_INET) -> list[dict[str, object]]:
        return [_answer("10.0.0.7", port)]

    monkeypatch.setattr(resolver._delegate, "resolve", fake_resolve)

    with pytest.raises(OSError):
        await resolver.resolve("rebind.example", 443)


@pytest.mark.asyncio
async def test_resolver_hands_the_validated_answer_to_the_connector(monkeypatch: pytest.MonkeyPatch) -> None:
    resolver = net._PublicResolver()
    lookups: list[str] = []

    async def fake_resolve(host: str, port: int = 0, family: int = socket.AF_INET) -> list[dict[str, object]]:
        lookups.append(host)
        return [_answer("93.184.216.34", port)]

    monkeypatch.setattr(resolver._delegate, "resolve", fake_resolve)

    first = await resolver.resolve("example.com", 443)
    second = await resolver.resolve("example.com", 443)

    assert first == second
    assert [item["host"] for item in first] == ["93.184.216.34"]
    # Resolved once per fetch: a second lookup could answer differently (DNS rebinding).
    assert lookups == ["example.com"]


@pytest.mark.asyncio
async def test_resolver_allows_private_answers_only_when_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    resolver = net._PublicResolver(allow_private=True)

    async def fake_resolve(host: str, port: int = 0, family: int = socket.AF_INET) -> list[dict[str, object]]:
        return [_answer("10.0.0.7", port)]

    monkeypatch.setattr(resolver._delegate, "resolve", fake_resolve)

    assert await resolver.resolve("internal.example", 443)


def test_relative_redirects_resolve_against_the_current_url() -> None:
    current = "https://example.com/a/b"

    assert net._redirect_target(current, "/next") == "https://example.com/next"
    assert net._redirect_target(current, "next") == "https://example.com/a/next"
    assert net._redirect_target(current, "https://cdn.example.org/x") == "https://cdn.example.org/x"


@pytest.mark.asyncio
async def test_partial_body_reads_are_joined_until_eof() -> None:
    response = SimpleNamespace(content=_StubReader([b"first\n", b"second\n"]))

    assert await net._read_body(response, 100) == b"first\nsecond\n"


@pytest.mark.asyncio
async def test_an_oversized_body_is_rejected_instead_of_truncated() -> None:
    response = SimpleNamespace(content=_StubReader([b"x" * 50]))

    with pytest.raises(net.FetchError):
        await net._read_body(response, 10)
