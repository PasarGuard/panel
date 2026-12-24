"""Shared subscription pool.

A small set of free, public subscription sources (the kind Hiddify and similar clients ship with,
updated continuously by their maintainers) is normalised into one deduplicated, health-tracked
pool. The pool is a shared reference the panel can learn from and use to fill gaps in a
customer's subscription; it never replaces the operator's own hosts.

Built-in sources start **disabled** so a fresh install makes no third-party request until an
admin turns a source on.
"""

import base64
import binascii
import hashlib
import ipaddress
from datetime import UTC, datetime as dt, timedelta as td
from urllib.parse import parse_qs, unquote, urlparse

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent import net
from app.db.agent_models import SharedSubConfig, SharedSubSnapshot, SharedSubSource
from app.models.agent import (
    SharedSubSourceCreate,
    SharedSubSourceModify,
    SharedSubSourceResponse,
    SharedSubStatsResponse,
    SharedSubSyncItem,
    SharedSubSyncResponse,
)
from app.models.settings import AgentSettings
from app.settings import agent_settings
from app.utils.logger import get_logger

logger = get_logger("agent-shared-subs")

SUPPORTED_SCHEMES = ("vless", "vmess", "trojan", "ss", "hysteria2", "hy2", "tuic")
MAX_CONFIGS_PER_SOURCE = 500
MAX_LINK_LENGTH = 2048

# Free public sources that are commonly used to bootstrap a subscription. Disabled by default.
DEFAULT_SOURCES: tuple[dict[str, str], ...] = (
    {
        "name": "barry-far/v2ray-configs",
        "url": "https://raw.githubusercontent.com/barry-far/V2ray-Configs/main/All_Configs_Sub.txt",
    },
    {
        "name": "Epodonios/v2ray-configs",
        "url": "https://raw.githubusercontent.com/Epodonios/v2ray-configs/main/All_Configs_Sub.txt",
    },
    {
        "name": "ALIILAPRO/v2rayNG-Config",
        "url": "https://raw.githubusercontent.com/ALIILAPRO/v2rayNG-Config/main/sub.txt",
    },
    {
        "name": "mahdibland/ShadowsocksAggregator",
        "url": "https://raw.githubusercontent.com/mahdibland/ShadowsocksAggregator/master/Eternity",
    },
    {
        "name": "mfuu/v2ray",
        "url": "https://raw.githubusercontent.com/mfuu/v2ray/master/v2ray",
    },
)


class SharedSubError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _utcnow() -> dt:
    return dt.now(UTC)


async def ensure_default_sources(db: AsyncSession) -> None:
    existing = {row.url for row in (await db.execute(select(SharedSubSource))).scalars().all()}
    added = False
    for item in DEFAULT_SOURCES:
        if item["url"] in existing:
            continue
        db.add(
            SharedSubSource(
                name=item["name"],
                url=item["url"],
                provider="public",
                enabled=False,
                builtin=True,
            )
        )
        added = True
    if added:
        await db.commit()


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def _decode_body(body: str) -> str:
    """Accept a plain URI list or a base64 blob (the usual subscription formats)."""
    text = (body or "").strip()
    if "://" in text[:2000]:
        return text
    compact = "".join(text.split())
    if not compact:
        return ""
    padding = "=" * (-len(compact) % 4)
    try:
        decoded = base64.b64decode(compact + padding, validate=False)
    except binascii.Error, ValueError:
        return text
    try:
        candidate = decoded.decode("utf-8")
    except UnicodeDecodeError:
        return text
    if "://" not in candidate:
        return text
    return candidate


def extract_links(body: str) -> list[str]:
    text = _decode_body(body)
    links: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        for token in line.split():
            lowered = token.lower()
            if not lowered.startswith(tuple(f"{scheme}://" for scheme in SUPPORTED_SCHEMES)):
                continue
            if len(token) > MAX_LINK_LENGTH:
                continue
            links.append(token)
            if len(links) >= MAX_CONFIGS_PER_SOURCE:
                return links
    return links


def _link_target(link: str) -> tuple[str, str, int | None, str]:
    """Return ``(scheme, host, port, identity)`` without trusting the link."""
    parsed = urlparse(link)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").strip().lower()
    port = parsed.port
    identity = ""
    try:
        query = parse_qs(parsed.query)
        identity = (query.get("id") or query.get("uuid") or query.get("password") or [""])[0]
    except ValueError:
        identity = ""
    if not identity and parsed.username:
        identity = unquote(parsed.username)
    return scheme, host, port, identity[:64]


def _is_public_host(host: str) -> bool:
    if not host or host == "localhost" or host.endswith((".local", ".internal")):
        return False
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return "." in host or ":" in host
    return not (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_reserved
        or address.is_multicast
    )


def fingerprint(link: str) -> tuple[str, str, str, int | None]:
    scheme, host, port, identity = _link_target(link)
    material = f"{scheme}|{host}|{port or ''}|{identity}".encode()
    return hashlib.sha256(material).hexdigest(), host, scheme, port


def normalize_links(raw_links: list[str]) -> dict[str, dict]:
    """Deduplicate and keep only links that point at a public host."""
    normalized: dict[str, dict] = {}
    for link in raw_links:
        digest, host, scheme, port = fingerprint(link)
        if not _is_public_host(host):
            continue
        if digest in normalized:
            continue
        normalized[digest] = {
            "fingerprint": digest,
            "protocol": scheme,
            "host": host[:256],
            "port": port,
            "link": link,
            "remark": f"{scheme}-{host[:40]}",
        }
    return normalized


# ---------------------------------------------------------------------------
# Sync
# ---------------------------------------------------------------------------


async def sync_source(
    db: AsyncSession, source: SharedSubSource, *, settings: AgentSettings | None = None
) -> SharedSubSyncItem:
    settings = settings or await agent_settings()
    try:
        body = await net.fetch_text(source.url, max_bytes=settings.knowledge.max_source_bytes)
    except (net.FetchError, ValueError, OSError) as exc:
        source.last_fetch_at = _utcnow()
        source.last_status = "error"
        source.last_error = str(exc)[:480]
        source.failure_count += 1
        source.health_score = _health(source)
        await db.commit()
        return SharedSubSyncItem(source=source.name, status="error", error=str(exc))

    incoming = normalize_links(extract_links(body))
    existing_rows = (
        (await db.execute(select(SharedSubConfig).where(SharedSubConfig.fingerprint.in_(list(incoming)))))
        .scalars()
        .all()
    )
    existing = {row.fingerprint: row for row in existing_rows}

    added = refreshed = 0
    now = _utcnow()
    for digest, item in incoming.items():
        row = existing.get(digest)
        if row is None:
            row = SharedSubConfig(
                fingerprint=item["fingerprint"],
                protocol=item["protocol"],
                host=item["host"],
                port=item["port"],
                remark=item["remark"],
                link=item["link"],
                healthy=True,
                seen_count=1,
                last_seen_at=now,
            )
            db.add(row)
            await db.flush()
            existing[digest] = row
            added += 1
        else:
            row.seen_count += 1
            row.last_seen_at = now
            row.healthy = True
            refreshed += 1

    snapshot_keys = {
        (row.config_id)
        for row in (await db.execute(select(SharedSubSnapshot).where(SharedSubSnapshot.source_id == source.id)))
        .scalars()
        .all()
    }
    for digest in incoming:
        config_id = existing[digest].id
        if config_id in snapshot_keys:
            continue
        db.add(SharedSubSnapshot(source_id=source.id, config_id=config_id))

    stale_config_ids = snapshot_keys - {existing[digest].id for digest in incoming}
    if stale_config_ids:
        await db.execute(
            delete(SharedSubSnapshot).where(
                SharedSubSnapshot.source_id == source.id,
                SharedSubSnapshot.config_id.in_(list(stale_config_ids)),
            )
        )

    source.last_fetch_at = now
    source.last_status = "ok"
    source.last_error = None
    source.last_fetched = len(incoming)
    source.success_count += 1
    source.health_score = _health(source)
    await db.commit()

    # A config that no source carries any more becomes unhealthy.
    await _prune_unhealthy(db)
    return SharedSubSyncItem(
        source=source.name,
        status="ok",
        fetched=len(incoming),
        added=added,
        refreshed=refreshed,
        pruned=len(stale_config_ids),
    )


def _health(source: SharedSubSource) -> float:
    total = source.success_count + source.failure_count
    if total == 0:
        return 0.0
    ratio = source.success_count / total
    freshness = 1.0
    if source.last_fetch_at is not None:
        last = source.last_fetch_at
        if last.tzinfo is None:
            last = last.replace(tzinfo=UTC)
        age_hours = (_utcnow() - last).total_seconds() / 3600
        interval = max(source.interval_minutes, 1)
        freshness = max(0.0, min(1.0, 1.0 - (age_hours / (interval * 2))))
    return round(ratio * 60 + freshness * 40, 2)


async def _prune_unhealthy(db: AsyncSession) -> None:
    cutoff = _utcnow() - td(days=7)
    await db.execute(
        SharedSubConfig.__table__.update()
        .where(SharedSubConfig.last_seen_at.is_not(None), SharedSubConfig.last_seen_at < cutoff)
        .values(healthy=False)
    )
    await db.commit()


async def sync_all(
    db: AsyncSession,
    *,
    names: list[str] | None = None,
    force: bool = True,
    settings: AgentSettings | None = None,
) -> SharedSubSyncResponse:
    settings = settings or await agent_settings()
    await ensure_default_sources(db)

    query = select(SharedSubSource).order_by(SharedSubSource.id)
    sources = (await db.execute(query)).scalars().all()
    if names:
        wanted = set(names)
        sources = [source for source in sources if source.name in wanted]

    items: list[SharedSubSyncItem] = []
    now = _utcnow()
    for source in sources:
        if not source.enabled:
            items.append(SharedSubSyncItem(source=source.name, status="disabled"))
            continue
        if not force and source.last_fetch_at is not None:
            last = source.last_fetch_at
            if last.tzinfo is None:
                last = last.replace(tzinfo=UTC)
            if (now - last) < td(minutes=source.interval_minutes):
                items.append(SharedSubSyncItem(source=source.name, status="fresh"))
                continue
        items.append(await sync_source(db, source, settings=settings))

    healthy = (
        await db.execute(select(func.count(SharedSubConfig.id)).where(SharedSubConfig.healthy.is_(True)))
    ).scalar() or 0
    total = (await db.execute(select(func.count(SharedSubConfig.id)))).scalar() or 0
    return SharedSubSyncResponse(sources=items, configs=int(total), healthy=int(healthy))


# ---------------------------------------------------------------------------
# Queries
# ---------------------------------------------------------------------------


async def list_sources(db: AsyncSession) -> list[SharedSubSourceResponse]:
    rows = (await db.execute(select(SharedSubSource).order_by(SharedSubSource.id))).scalars().all()
    counts = dict(
        (
            await db.execute(
                select(SharedSubSnapshot.source_id, func.count(SharedSubSnapshot.id)).group_by(
                    SharedSubSnapshot.source_id
                )
            )
        ).all()
    )
    return [
        SharedSubSourceResponse(
            id=row.id,
            name=row.name,
            url=row.url,
            provider=row.provider,
            enabled=row.enabled,
            builtin=row.builtin,
            interval_minutes=row.interval_minutes,
            last_fetch_at=row.last_fetch_at,
            last_status=row.last_status,
            last_error=row.last_error,
            last_fetched=row.last_fetched,
            success_count=row.success_count,
            failure_count=row.failure_count,
            health_score=row.health_score,
            configs=int(counts.get(row.id, 0)),
        )
        for row in rows
    ]


async def create_source(db: AsyncSession, payload: SharedSubSourceCreate) -> SharedSubSourceResponse:
    net.validate_public_url(payload.url)
    exists = (await db.execute(select(SharedSubSource).where(SharedSubSource.url == payload.url))).scalar_one_or_none()
    if exists is not None:
        raise SharedSubError("This source URL already exists", status_code=409)
    row = SharedSubSource(
        name=payload.name,
        url=payload.url,
        provider=payload.provider,
        enabled=payload.enabled,
        interval_minutes=payload.interval_minutes,
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return SharedSubSourceResponse.model_validate(row)


async def modify_source(db: AsyncSession, source_id: int, payload: SharedSubSourceModify) -> SharedSubSourceResponse:
    row = (await db.execute(select(SharedSubSource).where(SharedSubSource.id == source_id))).scalar_one_or_none()
    if row is None:
        raise SharedSubError("Source not found", status_code=404)
    data = payload.model_dump(exclude_unset=True)
    if data.get("url"):
        net.validate_public_url(data["url"])
    for key, value in data.items():
        setattr(row, key, value)
    await db.commit()
    await db.refresh(row)
    return SharedSubSourceResponse.model_validate(row)


async def delete_source(db: AsyncSession, source_id: int) -> None:
    row = (await db.execute(select(SharedSubSource).where(SharedSubSource.id == source_id))).scalar_one_or_none()
    if row is None:
        raise SharedSubError("Source not found", status_code=404)
    if row.builtin:
        raise SharedSubError("Built-in sources can be disabled but not deleted", status_code=409)
    await db.delete(row)
    await db.commit()


async def pool(db: AsyncSession, *, limit: int = 50, protocols: list[str] | None = None) -> list[SharedSubConfig]:
    query = (
        select(SharedSubConfig)
        .where(SharedSubConfig.healthy.is_(True))
        .order_by(SharedSubConfig.seen_count.desc(), SharedSubConfig.id)
        .limit(min(limit, 500))
    )
    if protocols:
        query = query.where(SharedSubConfig.protocol.in_(protocols))
    return list((await db.execute(query)).scalars().all())


async def stats(db: AsyncSession) -> SharedSubStatsResponse:
    sources = (await db.execute(select(SharedSubSource))).scalars().all()
    total = (await db.execute(select(func.count(SharedSubConfig.id)))).scalar() or 0
    healthy = (
        await db.execute(select(func.count(SharedSubConfig.id)).where(SharedSubConfig.healthy.is_(True)))
    ).scalar() or 0
    protocol_rows = (
        await db.execute(
            select(SharedSubConfig.protocol, func.count(SharedSubConfig.id))
            .where(SharedSubConfig.healthy.is_(True))
            .group_by(SharedSubConfig.protocol)
        )
    ).all()
    last_sync = max((source.last_fetch_at for source in sources if source.last_fetch_at), default=None)
    return SharedSubStatsResponse(
        sources=len(sources),
        enabled_sources=sum(1 for source in sources if source.enabled),
        configs=int(total),
        healthy=int(healthy),
        by_protocol={protocol: int(count) for protocol, count in protocol_rows},
        last_sync_at=last_sync,
    )
