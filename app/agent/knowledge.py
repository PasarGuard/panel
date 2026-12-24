"""Knowledge base: build it from the panel itself, then retrieve from it.

Sources
-------
``curated``        hand written Persian guides shipped in ``app/agent/kb``
``builtin_docs``   the repository documents (README, .env.example, ...)
``openapi``        one document per API tag, generated from the live router
``panel_snapshot`` live counts/entities of this installation (secrets redacted)
``remote_url``     admin configured documentation URLs

Every document is chunked, checksummed and stored, so repeated syncs only touch what changed.
Retrieval is BM25 over the stored chunks: no external embedding service is required, and the
same index works offline.
"""

import math
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime as dt
from pathlib import Path
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent import net
from app.agent.text import checksum, normalize, redact, redact_mapping, tokenize, truncate
from app.db.agent_models import AgentKnowledgeDocument, AgentKnowledgeSource
from app.db.models import (
    Admin,
    CoreConfig,
    Group,
    Node,
    ProxyHost,
    Settings,
    User,
    UserTemplate,
    inbounds_groups_association,
    template_group_association,
)
from app.models.agent import (
    KnowledgeSearchHit,
    KnowledgeSearchResult,
    KnowledgeSourceKind,
    KnowledgeSyncItem,
    KnowledgeSyncResponse,
)
from app.models.settings import AgentSettings
from app.settings import agent_settings
from app.utils.logger import get_logger

logger = get_logger("agent-knowledge")

REPO_ROOT = Path(__file__).resolve().parents[2]
CURATED_DIRECTORY = Path(__file__).resolve().parent / "kb"
BUILTIN_DOC_FILES = ("README.md", "README-fa.md", "CONTRIBUTING.md", ".env.example")
_CACHE_TTL_SECONDS = 60
_cache: dict[str, tuple[float, list[_IndexedDocument]]] = {}


@dataclass
class _IndexedDocument:
    doc_key: str
    title: str
    source: str
    content: str
    language: str
    term_frequency: dict[str, int] = field(default_factory=dict)
    length: int = 0


# ---------------------------------------------------------------------------
# Chunking
# ---------------------------------------------------------------------------


def chunk_markdown(text: str, *, max_chars: int = 1200) -> list[tuple[str, str]]:
    """Split markdown into ``(title, chunk)`` pairs, preferring heading boundaries."""
    text = (text or "").replace("\r\n", "\n").strip()
    if not text:
        return []

    sections: list[tuple[str, str]] = []
    title = "Introduction"
    buffer: list[str] = []

    def flush() -> None:
        body = "\n".join(buffer).strip()
        if body:
            sections.extend(_split_long_section(title, body, max_chars))
        buffer.clear()

    for line in text.split("\n"):
        if line.startswith("#"):
            flush()
            title = line.lstrip("#").strip() or title
            continue
        buffer.append(line)
    flush()
    return sections


def _split_long_section(title: str, body: str, max_chars: int) -> list[tuple[str, str]]:
    if len(body) <= max_chars:
        return [(title, body)]

    chunks: list[tuple[str, str]] = []
    current: list[str] = []
    size = 0
    for paragraph in body.split("\n\n"):
        paragraph = paragraph.strip()
        if not paragraph:
            continue
        if size + len(paragraph) + 2 > max_chars and current:
            chunks.append((title, "\n\n".join(current)))
            current, size = [], 0
        while len(paragraph) > max_chars:
            chunks.append((title, paragraph[:max_chars]))
            paragraph = paragraph[max_chars:]
        current.append(paragraph)
        size += len(paragraph) + 2
    if current:
        chunks.append((title, "\n\n".join(current)))
    return chunks


# ---------------------------------------------------------------------------
# Document builders
# ---------------------------------------------------------------------------


def _curated_documents(max_chars: int, language: str) -> list[dict[str, Any]]:
    documents: list[dict[str, Any]] = []
    if not CURATED_DIRECTORY.is_dir():
        return documents
    for path in sorted(CURATED_DIRECTORY.glob("*.md")):
        file_language = language if not path.stem.endswith("-fa") else "fa"
        try:
            content = path.read_text(encoding="utf-8")
        except OSError as exc:  # pragma: no cover - unreadable file on disk
            logger.warning(f"Skipping curated file {path.name}: {exc}")
            continue
        for index, (title, chunk) in enumerate(chunk_markdown(content, max_chars=max_chars)):
            documents.append(
                {
                    "doc_key": f"kb:{path.name}:{index}",
                    "title": title,
                    "kind": "guide",
                    "language": file_language,
                    "content": chunk,
                }
            )
    return documents


def _builtin_documents(max_chars: int, language: str) -> list[dict[str, Any]]:
    documents: list[dict[str, Any]] = []
    for name in BUILTIN_DOC_FILES:
        path = REPO_ROOT / name
        if not path.is_file():
            continue
        try:
            content = path.read_text(encoding="utf-8", errors="replace")
        except OSError:  # pragma: no cover - unreadable file on disk
            continue
        file_language = "fa" if "fa" in name else language
        if name == ".env.example":
            # Only the variable names leave the repo file; values may be secrets
            content = (
                "\n".join(line for line in content.splitlines() if not line.strip() or line.lstrip().startswith("#"))
                or "See .env.example for the list of environment variables."
            )
        for index, (title, chunk) in enumerate(chunk_markdown(content, max_chars=max_chars)):
            documents.append(
                {
                    "doc_key": f"repo:{name}:{index}",
                    "title": f"{name} — {title}" if title else name,
                    "kind": "doc",
                    "language": file_language,
                    "content": chunk,
                }
            )
    return documents


def _openapi_spec() -> dict[str, Any]:
    """Build an OpenAPI document for the panel API without starting the app."""
    from fastapi import FastAPI

    from app.routers import api_router
    from app.version import __version__

    probe = FastAPI(title="PasarGuard panel API", version=__version__)
    probe.include_router(api_router, prefix="/api")
    return probe.openapi()


def _route_documents(max_chars: int) -> list[dict[str, Any]]:
    try:
        spec = _openapi_spec()
    except Exception:
        logger.exception("knowledge: unable to build the panel OpenAPI document")
        return []

    grouped: dict[str, list[str]] = defaultdict(list)
    for path, operations in (spec.get("paths") or {}).items():
        if not isinstance(operations, dict):
            continue
        for method, operation in operations.items():
            if method.lower() not in {"get", "post", "put", "patch", "delete", "head", "options"}:
                continue
            if not isinstance(operation, dict):
                continue
            tags = operation.get("tags") or ["general"]
            summary = operation.get("summary") or operation.get("operationId") or ""
            for tag in tags:
                grouped[str(tag)].append(f"- {method.upper()} {path} — {summary}".strip())

    documents: list[dict[str, Any]] = []
    for tag, lines in sorted(grouped.items()):
        body = f"## API endpoints for {tag}\n\n" + "\n".join(sorted(lines))
        for index, (title, chunk) in enumerate(chunk_markdown(body, max_chars=max_chars)):
            documents.append(
                {
                    "doc_key": f"openapi:{tag}:{index}",
                    "title": f"API {tag} — {title}",
                    "kind": "api",
                    "language": "en",
                    "content": chunk,
                }
            )
    return documents


async def _panel_snapshot_documents(db: AsyncSession, max_chars: int) -> list[dict[str, Any]]:
    documents: list[dict[str, Any]] = []

    hosts = (await db.execute(select(ProxyHost).order_by(ProxyHost.id).limit(300))).scalars().all()
    host_lines = [
        f"- {host.remark}: port={host.port} security={getattr(host.security, 'value', host.security)} "
        f"alpn={host.alpn} disabled={host.is_disabled}"
        for host in hosts
    ]
    documents.append(
        {
            "doc_key": "snapshot:hosts",
            "title": "Live hosts of this panel",
            "kind": "snapshot",
            "language": "fa",
            "content": "## Hosts\n\n" + ("\n".join(host_lines) or "No hosts are defined yet."),
        }
    )

    groups = (
        await db.execute(
            select(Group, func.count(inbounds_groups_association.c.inbound_id))
            .outerjoin(inbounds_groups_association, Group.id == inbounds_groups_association.c.group_id)
            .group_by(Group.id)
            .order_by(Group.id)
            .limit(200)
        )
    ).all()
    group_lines = [
        f"- {group.name}: disabled={group.is_disabled} inbounds={inbound_count}" for group, inbound_count in groups
    ]
    documents.append(
        {
            "doc_key": "snapshot:groups",
            "title": "Live groups of this panel",
            "kind": "snapshot",
            "language": "fa",
            "content": "## Groups\n\n" + ("\n".join(group_lines) or "No groups are defined yet."),
        }
    )

    templates = (
        await db.execute(
            select(UserTemplate, func.count(template_group_association.c.group_id))
            .outerjoin(template_group_association, UserTemplate.id == template_group_association.c.user_template_id)
            .group_by(UserTemplate.id)
            .order_by(UserTemplate.id)
            .limit(200)
        )
    ).all()
    template_lines = [
        f"- {template.name}: data_limit={template.data_limit} expire_duration={template.expire_duration} "
        f"hwid_limit={template.hwid_limit} groups={group_count}"
        for template, group_count in templates
    ]
    documents.append(
        {
            "doc_key": "snapshot:user_templates",
            "title": "Live user templates",
            "kind": "snapshot",
            "language": "fa",
            "content": "## User templates\n\n" + ("\n".join(template_lines) or "No user templates yet."),
        }
    )

    nodes = (await db.execute(select(Node).order_by(Node.id).limit(200))).scalars().all()
    node_lines = [
        f"- {node.name}: status={getattr(node.status, 'value', node.status)} port={node.port} "
        f"coefficient={node.usage_coefficient}"
        for node in nodes
    ]
    documents.append(
        {
            "doc_key": "snapshot:nodes",
            "title": "Live nodes",
            "kind": "snapshot",
            "language": "fa",
            "content": "## Nodes\n\n" + ("\n".join(node_lines) or "No nodes are connected yet."),
        }
    )

    cores = (await db.execute(select(CoreConfig).order_by(CoreConfig.id).limit(50))).scalars().all()
    core_lines = [
        f"- {core.name}: type={getattr(core.type, 'value', core.type)} "
        f"inbounds_excluded={len(core.exclude_inbound_tags or [])}"
        for core in cores
    ]
    documents.append(
        {
            "doc_key": "snapshot:cores",
            "title": "Live cores",
            "kind": "snapshot",
            "language": "fa",
            "content": "## Cores\n\n" + ("\n".join(core_lines) or "No core is configured yet."),
        }
    )

    user_rows = (await db.execute(select(User.status, func.count(User.id)).group_by(User.status))).all()
    total_traffic = (await db.execute(select(func.coalesce(func.sum(User.used_traffic), 0)))).scalar() or 0
    admin_count = (await db.execute(select(func.count(Admin.id)))).scalar() or 0
    user_lines = [f"- {getattr(status, 'value', status)}: {count}" for status, count in user_rows]
    documents.append(
        {
            "doc_key": "snapshot:users",
            "title": "Live user statistics",
            "kind": "snapshot",
            "language": "fa",
            "content": (
                "## Users\n\n"
                f"total={sum(count for _, count in user_rows)} admins={admin_count} "
                f"used_traffic_bytes={int(total_traffic)}\n" + "\n".join(user_lines)
            ),
        }
    )

    db_settings = (await db.execute(select(Settings))).scalar_one_or_none()
    if db_settings is not None:
        summary = {
            "telegram": {
                key: db_settings.telegram.get(key)
                for key in ("enable", "method", "for_admins_only")
                if isinstance(db_settings.telegram, dict)
            },
            "subscription": {
                key: db_settings.subscription.get(key)
                for key in ("update_interval", "profile_title", "allow_browser_config")
                if isinstance(db_settings.subscription, dict)
            },
            "hwid": (db_settings.hwid or {}) if isinstance(db_settings.hwid, dict) else {},
            "agent": {
                key: (db_settings.agent or {}).get(key) for key in ("enable", "provider", "model", "telegram_enable")
            }
            if isinstance(db_settings.agent, dict)
            else {},
            "shop": {"enable": (db_settings.shop or {}).get("enable")} if isinstance(db_settings.shop, dict) else {},
        }
        safe_summary = redact_mapping(summary)
        documents.append(
            {
                "doc_key": "snapshot:settings",
                "title": "Current panel settings (secrets removed)",
                "kind": "snapshot",
                "language": "fa",
                "content": "## Settings\n\n" + "\n".join(f"- {key}: {value}" for key, value in safe_summary.items()),
            }
        )

    return documents


async def _remote_documents(
    source: AgentKnowledgeSource, settings: AgentSettings, max_chars: int
) -> list[dict[str, Any]]:
    if not source.url:
        return []
    body = await net.fetch_text(source.url, max_bytes=settings.knowledge.max_source_bytes)
    body = _strip_html(body)
    documents: list[dict[str, Any]] = []
    for index, (title, chunk) in enumerate(chunk_markdown(body, max_chars=max_chars)):
        documents.append(
            {
                "doc_key": f"url:{source.id}:{index}",
                "title": title,
                "kind": "remote",
                "language": source.language or settings.language,
                "content": chunk,
            }
        )
    return documents


def _strip_html(value: str) -> str:
    text = (value or "").strip()
    if not text.startswith("<"):
        return text
    import re

    text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", text)
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)</(p|div|li|h[1-6])>", "\n", text)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = text.replace("&nbsp;", " ").replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
    return "\n".join(line.strip() for line in text.splitlines() if line.strip())


# ---------------------------------------------------------------------------
# Sync
# ---------------------------------------------------------------------------


async def ensure_default_sources(db: AsyncSession, settings: AgentSettings) -> None:
    """Create the built-in sources once, and keep configured remote sources in sync."""
    rows = (await db.execute(select(AgentKnowledgeSource))).scalars().all()
    existing = {row.name: row for row in rows}

    builtin_sources = []
    if settings.knowledge.include_curated:
        builtin_sources.append(("curated-guides", KnowledgeSourceKind.CURATED, 10, settings.language, None))
    if settings.knowledge.include_builtin_docs:
        builtin_sources.append(("repository-docs", KnowledgeSourceKind.BUILTIN_DOCS, 20, settings.language, None))
    if settings.knowledge.include_openapi:
        builtin_sources.append(("panel-api", KnowledgeSourceKind.OPENAPI, 30, "en", None))
    if settings.knowledge.include_panel_snapshot:
        builtin_sources.append(("panel-snapshot", KnowledgeSourceKind.PANEL_SNAPSHOT, 40, settings.language, None))

    for name, kind, priority, language, url in builtin_sources:
        if name in existing:
            continue
        db.add(
            AgentKnowledgeSource(
                name=name,
                kind=kind.value,
                priority=priority,
                language=language,
                url=url,
                builtin=True,
                enabled=True,
            )
        )

    for remote in settings.knowledge.remote_sources:
        name = f"remote:{remote.name}"[:128]
        source = existing.get(name)
        if source is None:
            db.add(
                AgentKnowledgeSource(
                    name=name,
                    kind=KnowledgeSourceKind.REMOTE_URL.value,
                    url=remote.url,
                    language=remote.language,
                    enabled=remote.enabled,
                    builtin=False,
                )
            )
            continue
        if source.url != remote.url or source.enabled != remote.enabled or source.language != remote.language:
            source.url = remote.url
            source.enabled = remote.enabled
            source.language = remote.language

    await db.commit()


async def sync_knowledge(
    db: AsyncSession,
    *,
    triggered_by: str = "system",
    names: list[str] | None = None,
    settings: AgentSettings | None = None,
) -> KnowledgeSyncResponse:
    settings = settings or await agent_settings()
    await ensure_default_sources(db, settings)

    query = select(AgentKnowledgeSource).order_by(AgentKnowledgeSource.priority, AgentKnowledgeSource.id)
    sources = (await db.execute(query)).scalars().all()
    if names:
        wanted = set(names)
        sources = [source for source in sources if source.name in wanted]

    max_chars = settings.knowledge.chunk_chars
    items: list[KnowledgeSyncItem] = []
    total_documents = 0

    for source in sources:
        if not source.enabled:
            items.append(KnowledgeSyncItem(source=source.name, status="skipped"))
            continue
        try:
            documents = await _collect_source(db, source, settings, max_chars)
        except (net.FetchError, ValueError, OSError) as exc:
            source.last_sync_at = dt.now(UTC)
            source.last_sync_status = "error"
            source.last_sync_error = truncate(str(exc), 480)
            items.append(KnowledgeSyncItem(source=source.name, status="error", error=str(exc)))
            logger.warning(f"Knowledge source {source.name} failed: {exc}")
            continue

        added, updated, removed = await _store_documents(db, source, documents)
        total_documents += added + updated
        source.last_sync_at = dt.now(UTC)
        source.last_sync_status = "ok"
        source.last_sync_error = None
        source.last_sync_documents = added + updated
        items.append(
            KnowledgeSyncItem(
                source=source.name,
                status="ok",
                documents=added + updated,
                removed=removed,
                error=None,
            )
        )
        _ = updated  # kept for readability of the counters above

    await db.commit()
    invalidate_cache()
    logger.info(f"Knowledge sync by {triggered_by}: {total_documents} documents")
    return KnowledgeSyncResponse(triggered_by=triggered_by, documents=total_documents, sources=items)


async def _collect_source(
    db: AsyncSession, source: AgentKnowledgeSource, settings: AgentSettings, max_chars: int
) -> list[dict[str, Any]]:
    kind = source.kind
    if kind == KnowledgeSourceKind.CURATED.value:
        return _curated_documents(max_chars, source.language)
    if kind == KnowledgeSourceKind.BUILTIN_DOCS.value:
        return _builtin_documents(max_chars, source.language)
    if kind == KnowledgeSourceKind.OPENAPI.value:
        return _route_documents(max_chars)
    if kind == KnowledgeSourceKind.PANEL_SNAPSHOT.value:
        return await _panel_snapshot_documents(db, max_chars)
    if kind == KnowledgeSourceKind.REMOTE_URL.value:
        return await _remote_documents(source, settings, max_chars)
    return []


async def _store_documents(
    db: AsyncSession, source: AgentKnowledgeSource, documents: list[dict[str, Any]]
) -> tuple[int, int, int]:
    existing_rows = (
        (await db.execute(select(AgentKnowledgeDocument).where(AgentKnowledgeDocument.source_id == source.id)))
        .scalars()
        .all()
    )
    existing = {row.doc_key: row for row in existing_rows}

    added = updated = 0
    seen: set[str] = set()
    for document in documents:
        doc_key = document["doc_key"][:256]
        if doc_key in seen:
            continue
        seen.add(doc_key)
        content = redact(document.get("content") or "")
        digest = checksum(content)
        row = existing.get(doc_key)
        if row is None:
            db.add(
                AgentKnowledgeDocument(
                    source_id=source.id,
                    doc_key=doc_key,
                    title=(document.get("title") or "")[:256],
                    kind=document.get("kind") or "doc",
                    language=(document.get("language") or source.language)[:8],
                    content=content,
                    checksum=digest,
                    tokens=len(tokenize(content)),
                )
            )
            added += 1
            continue
        if row.checksum != digest or row.title != (document.get("title") or "")[:256]:
            row.content = content
            row.checksum = digest
            row.title = (document.get("title") or "")[:256]
            row.tokens = len(tokenize(content))
            updated += 1

    stale_keys = set(existing) - seen
    if stale_keys:
        await db.execute(
            delete(AgentKnowledgeDocument).where(
                AgentKnowledgeDocument.source_id == source.id,
                AgentKnowledgeDocument.doc_key.in_(stale_keys),
            )
        )
    await db.flush()
    return added, updated, len(stale_keys)


def invalidate_cache() -> None:
    _cache.clear()


# ---------------------------------------------------------------------------
# Retrieval
# ---------------------------------------------------------------------------


async def _load_index(db: AsyncSession, settings: AgentSettings) -> list[_IndexedDocument]:
    now = time.monotonic()
    cached = _cache.get("kb")
    if cached and cached[0] > now:
        return cached[1]

    rows = (
        await db.execute(
            select(AgentKnowledgeDocument, AgentKnowledgeSource.name)
            .join(AgentKnowledgeSource, AgentKnowledgeDocument.source_id == AgentKnowledgeSource.id)
            .where(AgentKnowledgeSource.enabled.is_(True))
            .order_by(AgentKnowledgeSource.priority, AgentKnowledgeDocument.id)
            .limit(settings.knowledge.max_documents)
        )
    ).all()

    index: list[_IndexedDocument] = []
    for document, source_name in rows:
        terms = tokenize(f"{document.title} {document.content}")
        frequency: dict[str, int] = defaultdict(int)
        for term in terms:
            frequency[term] += 1
        index.append(
            _IndexedDocument(
                doc_key=document.doc_key,
                title=document.title,
                source=source_name,
                content=document.content,
                language=document.language,
                term_frequency=dict(frequency),
                length=len(terms),
            )
        )
    _cache["kb"] = (now + _CACHE_TTL_SECONDS, index)
    return index


def _snippet(content: str, query_terms: set[str], *, size: int = 280) -> str:
    if not content:
        return ""
    normalized = normalize(content)
    lower = normalized.lower()
    best_position = 0
    for term in query_terms:
        position = lower.find(term)
        if position >= 0:
            best_position = max(0, position - size // 3)
            break
    snippet = normalized[best_position : best_position + size]
    return ("…" if best_position else "") + snippet.strip()


async def search(
    db: AsyncSession,
    query: str,
    *,
    limit: int | None = None,
    settings: AgentSettings | None = None,
) -> KnowledgeSearchResult:
    started = time.perf_counter()
    settings = settings or await agent_settings()
    limit = max(1, min(limit or settings.knowledge.top_k, 20))
    terms = tokenize(query)
    if not terms:
        return KnowledgeSearchResult(query=query, hits=[], took_ms=0.0)

    index = await _load_index(db, settings)
    if not index:
        return KnowledgeSearchResult(query=query, hits=[], took_ms=(time.perf_counter() - started) * 1000)

    document_frequency: dict[str, int] = defaultdict(int)
    for document in index:
        for term in set(document.term_frequency) & set(terms):
            document_frequency[term] += 1

    average_length = sum(document.length for document in index) / max(len(index), 1)
    k1, b = 1.4, 0.72
    query_set = set(terms)
    scored: list[tuple[float, _IndexedDocument, set[str]]] = []

    for document in index:
        score = 0.0
        matched: set[str] = set()
        for term in query_set:
            frequency = document.term_frequency.get(term, 0)
            if not frequency:
                continue
            matched.add(term)
            df = max(document_frequency.get(term, 1), 1)
            idf = math.log(1 + (len(index) - df + 0.5) / (df + 0.5))
            denominator = frequency + k1 * (1 - b + b * (document.length / max(average_length, 1)))
            score += idf * (frequency * (k1 + 1)) / max(denominator, 1e-9)
        if not matched:
            continue
        title_terms = set(tokenize(document.title))
        title_hits = len(title_terms & query_set)
        score += 0.8 * title_hits
        coverage = len(matched) / max(len(query_set), 1)
        score *= 0.5 + coverage
        scored.append((score, document, matched))

    scored.sort(key=lambda item: item[0], reverse=True)
    hits = [
        KnowledgeSearchHit(
            doc_key=document.doc_key,
            title=document.title or document.doc_key,
            source=document.source,
            score=round(score, 4),
            snippet=_snippet(document.content, matched),
        )
        for score, document, matched in scored[:limit]
    ]
    return KnowledgeSearchResult(query=query, hits=hits, took_ms=round((time.perf_counter() - started) * 1000, 2))


async def stats(db: AsyncSession) -> dict[str, Any]:
    documents = (await db.execute(select(func.count(AgentKnowledgeDocument.id)))).scalar() or 0
    sources = (await db.execute(select(func.count(AgentKnowledgeSource.id)))).scalar() or 0
    last_sync = (await db.execute(select(func.max(AgentKnowledgeSource.last_sync_at)))).scalar()
    last_error = (
        await db.execute(
            select(AgentKnowledgeSource.last_sync_error)
            .where(AgentKnowledgeSource.last_sync_error.is_not(None))
            .order_by(AgentKnowledgeSource.last_sync_at.desc())
            .limit(1)
        )
    ).scalar()
    return {
        "documents": int(documents),
        "sources": int(sources),
        "last_sync_at": last_sync,
        "last_sync_error": last_error,
    }


async def is_stale(db: AsyncSession, settings: AgentSettings) -> bool:
    if settings.knowledge.auto_sync_minutes <= 0:
        return False
    last_sync = (await db.execute(select(func.max(AgentKnowledgeSource.last_sync_at)))).scalar()
    if last_sync is None:
        return True
    if last_sync.tzinfo is None:
        last_sync = last_sync.replace(tzinfo=UTC)
    age_minutes = (dt.now(UTC) - last_sync).total_seconds() / 60
    return age_minutes > settings.knowledge.auto_sync_minutes


async def ensure_fresh(db: AsyncSession, settings: AgentSettings) -> None:
    """Sync opportunistically when the index is empty or older than the configured interval."""
    if await is_stale(db, settings):
        try:
            await sync_knowledge(db, triggered_by="auto", settings=settings)
        except Exception as exc:  # a failed background sync must not break the chat
            logger.warning(f"Automatic knowledge sync failed: {exc}")
