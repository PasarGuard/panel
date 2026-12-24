"""Outbound HTTP for knowledge/shared-sub sources with SSRF protection.

Everything the panel fetches on behalf of an admin or the agent goes through here: only http(s)
to public addresses, bounded size and time, bounded redirects, and every resolved address is
checked so a crafted hostname cannot reach the panel's own network.
"""

import asyncio
import ipaddress
import socket
from urllib.parse import urlparse

import aiohttp

MAX_REDIRECTS = 3
DEFAULT_TIMEOUT = 15
DEFAULT_MAX_BYTES = 2_000_000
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
    """Raised when a remote source cannot be fetched safely."""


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


async def _assert_public_resolution(host: str) -> None:
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.run_in_executor(None, socket.getaddrinfo, host, None)
    except OSError as exc:
        raise FetchError(f"Cannot resolve {host}") from exc
    addresses = {info[4][0] for info in infos if info[4]}
    if not addresses:
        raise FetchError(f"Cannot resolve {host}")
    if any(not _is_public_ip(address) for address in addresses):
        raise FetchError(f"{host} resolves to a private address")


def _content_type_allowed(value: str | None) -> bool:
    if not value:
        return True
    content_type = value.split(";")[0].strip().lower()
    return any(content_type.startswith(allowed) for allowed in ALLOWED_CONTENT_TYPES)


async def fetch_text(
    url: str,
    *,
    max_bytes: int = DEFAULT_MAX_BYTES,
    timeout: int = DEFAULT_TIMEOUT,
    allow_private: bool = False,
) -> str:
    """Fetch a text body with redirect and size limits."""
    current = validate_public_url(url)
    client_timeout = aiohttp.ClientTimeout(total=timeout, connect=min(timeout, 10))
    async with aiohttp.ClientSession(timeout=client_timeout) as session:
        for _ in range(MAX_REDIRECTS + 1):
            parsed = urlparse(current)
            if not allow_private:
                await _assert_public_resolution(parsed.hostname or "")
            async with session.get(current, allow_redirects=False) as response:
                if response.status in (301, 302, 303, 307, 308):
                    location = response.headers.get("Location")
                    if not location:
                        raise FetchError("Redirect without a location")
                    current = validate_public_url(str(aiohttp.helpers.URL(location).join(aiohttp.helpers.URL(current))))
                    continue
                if response.status >= 400:
                    raise FetchError(f"Source answered with HTTP {response.status}")
                if not _content_type_allowed(response.headers.get("Content-Type")):
                    raise FetchError("Source content type is not text")
                body = await response.content.read(max_bytes + 1)
                if len(body) > max_bytes:
                    raise FetchError("Source is larger than the allowed size")
                charset = response.charset or "utf-8"
                try:
                    return body.decode(charset, errors="replace")
                except LookupError:
                    return body.decode("utf-8", errors="replace")
    raise FetchError("Too many redirects")
