"""Outbound HTTP for knowledge/shared-sub sources with SSRF protection.

Everything the panel fetches on behalf of an admin or the agent goes through here: only http(s)
to public addresses, bounded size and time, bounded redirects, and every address the connector
actually connects to is checked, so a crafted hostname cannot reach the panel's own network.
"""

import asyncio
import ipaddress
import socket
from urllib.parse import urljoin, urlparse

import aiohttp
from aiohttp.abc import AbstractResolver, ResolveResult
from aiohttp.resolver import DefaultResolver

MAX_REDIRECTS = 3
DEFAULT_TIMEOUT = 15
DEFAULT_MAX_BYTES = 2_000_000
READ_CHUNK = 65_536
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
ALLOWED_CONTENT_TYPES = (
    "text/",
    "application/json",
    "application/x-yaml",
    "application/yaml",
    "application/octet-stream",
    "text/yaml",
)
_BLOCKED_HOSTNAMES = {"localhost", "localhost.localdomain", "ip6-localhost", "metadata.google.internal"}


class FetchError(RuntimeError):
    """Raised when a remote source cannot be fetched safely or at all."""


def _is_public_ip(value: str) -> bool:
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    return not (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
    )


def validate_public_url(url: str) -> str:
    """Reject anything that is not plain https/http to a public host."""
    if not url or len(url) > 1024:
        raise FetchError("URL is empty or too long")
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise FetchError("Only http and https sources are allowed")
    if parsed.username or parsed.password:
        raise FetchError("URLs with credentials are not allowed")
    host = (parsed.hostname or "").strip().lower()
    if not host or host in _BLOCKED_HOSTNAMES:
        raise FetchError("URL host is not allowed")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if "." not in host:
            raise FetchError("URL host is not a public domain") from None
    else:
        if not _is_public_ip(str(address)):
            raise FetchError("URL points to a private address")
    return url


class _PublicResolver(AbstractResolver):
    """Resolver that only ever hands public addresses to the connector.

    The default connector resolves the hostname again on its own, so a preflight lookup is not
    enough: a host that answers with a public address once and a private one afterwards (DNS
    rebinding) would still reach the panel's network. Because the connector connects exactly to
    the addresses returned here, resolving through this resolver closes that gap. Results are
    cached per fetch so every redirect hop is checked once and then pinned.
    """

    def __init__(self, *, allow_private: bool = False) -> None:
        self._allow_private = allow_private
        self._delegate = DefaultResolver()
        self._cache: dict[tuple[str, int], list[ResolveResult]] = {}

    async def resolve(
        self,
        host: str,
        port: int = 0,
        family: int = socket.AF_INET,
    ) -> list[ResolveResult]:
        key = (host, port)
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        try:
            results = await self._delegate.resolve(host, port, family)
        except OSError as exc:
            raise OSError(f"Cannot resolve {host}") from exc
        if not results:
            raise OSError(f"Cannot resolve {host}")
        if not self._allow_private and any(not _is_public_ip(item["host"]) for item in results):
            raise OSError(f"{host} resolves to a private address")
        self._cache[key] = results
        return results

    async def close(self) -> None:
        await self._delegate.close()


def _content_type_allowed(value: str | None) -> bool:
    if not value:
        return True
    content_type = value.split(";")[0].strip().lower()
    return any(content_type.startswith(allowed) for allowed in ALLOWED_CONTENT_TYPES)


def _redirect_target(current: str, location: str) -> str:
    """Resolve ``location`` against ``current`` (a relative ``Location`` is normal)."""
    return urljoin(current, location.strip())


async def _read_body(response: aiohttp.ClientResponse, max_bytes: int) -> bytes:
    """Read the body up to EOF; ``read(n)`` alone may return a partial body before EOF."""
    buffer = bytearray()
    while len(buffer) <= max_bytes:
        chunk = await response.content.read(min(READ_CHUNK, max_bytes + 1 - len(buffer)))
        if not chunk:
            break
        buffer.extend(chunk)
    if len(buffer) > max_bytes:
        raise FetchError("Source is larger than the allowed size")
    return bytes(buffer)


def _decode(body: bytes, charset: str | None) -> str:
    try:
        return body.decode(charset or "utf-8", errors="replace")
    except LookupError:
        return body.decode("utf-8", errors="replace")


async def fetch_text(
    url: str,
    *,
    max_bytes: int = DEFAULT_MAX_BYTES,
    timeout: int = DEFAULT_TIMEOUT,
    allow_private: bool = False,
) -> str:
    """Fetch a text body with redirect, size and time limits.

    The deadline covers name resolution, every redirect hop and the body read; transport failures
    surface as :class:`FetchError` so callers can record them instead of crashing.
    """
    current = validate_public_url(url)
    resolver = _PublicResolver(allow_private=allow_private)
    connector = aiohttp.TCPConnector(resolver=resolver)
    client_timeout = aiohttp.ClientTimeout(total=timeout, connect=min(timeout, 10))
    try:
        async with asyncio.timeout(timeout):
            async with aiohttp.ClientSession(timeout=client_timeout, connector=connector) as session:
                for _ in range(MAX_REDIRECTS + 1):
                    async with session.get(current, allow_redirects=False) as response:
                        if response.status in REDIRECT_STATUSES:
                            location = response.headers.get("Location")
                            if not location:
                                raise FetchError("Redirect without a location")
                            current = validate_public_url(_redirect_target(current, location))
                            continue
                        if response.status >= 400:
                            raise FetchError(f"Source answered with HTTP {response.status}")
                        if not _content_type_allowed(response.headers.get("Content-Type")):
                            raise FetchError("Source content type is not text")
                        body = await _read_body(response, max_bytes)
                        return _decode(body, response.charset)
    except TimeoutError as exc:
        raise FetchError("Source took too long to answer") from exc
    except aiohttp.ClientError as exc:
        raise FetchError(f"Cannot fetch source: {exc}") from exc
    finally:
        await connector.close()
        await resolver.close()
    raise FetchError("Too many redirects")
