"""Panel assistant, knowledge base, smart connection and shared sub pool endpoints."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, Response
from pydantic import ValidationError
from sqlalchemy import func, select

from app.agent import instructions, knowledge, landing, shared_subs
from app.agent.access import AgentActor
from app.agent.runtime import AgentError, agent_runtime
from app.agent.shop import ShopError
from app.agent.smart_connection import SmartConnectionError, list_profiles, submit_test
from app.agent.tools import ToolError, available_tools
from app.db import AsyncSession, get_db
from app.db.agent_models import (
    AgentActionLog,
    AgentConversation,
    AgentKnowledgeDocument,
    AgentKnowledgeSource,
    AgentMessage,
)
from app.models.admin import AdminDetails
from app.models.agent import (
    AgentActionResponse,
    AgentChatRequest,
    AgentChatResponse,
    AgentConversationResponse,
    AgentConversationsResponse,
    AgentInstructionsResponse,
    AgentInstructionsUpdate,
    AgentMessageResponse,
    AgentSettingsUpdate,
    AgentStatusResponse,
    KnowledgeDocumentResponse,
    KnowledgeSearchResult,
    KnowledgeSourceCreate,
    KnowledgeSourceModify,
    KnowledgeSourceResponse,
    KnowledgeSyncResponse,
    LandingPageConfig,
    SharedSubSourceCreate,
    SharedSubSourceModify,
    SharedSubSourceResponse,
    SharedSubStatsResponse,
    SharedSubSyncResponse,
    SmartProfileResponse,
    SmartProfilesResponse,
    SmartTestPayload,
    SmartTestResponse,
)
from app.models.settings import AgentSettings, SettingsSchema
from app.operation import OperatorType
from app.operation.settings import SettingsOperation
from app.settings import agent_settings
from app.utils import responses

from .authentication import require_owner, require_permission
from .dependencies.actor import optional_admin, require_actor

router = APIRouter(tags=["Agent"], prefix="/api/agent", responses={401: responses._401, 403: responses._403})
page_router = APIRouter(tags=["Agent"], include_in_schema=False)


def _http_error(exc: Exception) -> HTTPException:
    return HTTPException(
        status_code=getattr(exc, "status_code", 400),
        detail=getattr(exc, "message", str(exc)),
    )


async def _actor_from(
    landing_token: str | None,
    admin: AdminDetails | None,
    db: AsyncSession,
) -> AgentActor:
    return await require_actor(landing_token, admin, db)


# ---------------------------------------------------------------------------
# Status & tools
# ---------------------------------------------------------------------------


@router.get("/status", response_model=AgentStatusResponse)
async def agent_status(
    db: AsyncSession = Depends(get_db),
    _: AdminDetails = Depends(require_permission("agent", "read")),
):
    settings = await agent_settings()
    kb = await knowledge.stats(db)
    pool = await shared_subs.stats(db)
    principles, principles_custom = instructions.resolve(await _stored_agent_settings(db))
    return AgentStatusResponse(
        enabled=settings.enable,
        provider=settings.provider.value,
        model=settings.model,
        documents=kb["documents"],
        sources=kb["sources"],
        last_sync_at=kb["last_sync_at"],
        last_sync_error=kb["last_sync_error"],
        stale=await knowledge.is_stale(db, settings),
        telegram_enabled=settings.telegram_enable,
        smart_connection_enabled=settings.smart_connection.enabled,
        shared_sub_configs=pool.configs,
        shared_sub_healthy=pool.healthy,
        landing_slug=settings.landing.slug,
        instructions_custom=principles_custom,
        instructions_chars=len(principles),
    )


@router.get("/tools", response_model=list[dict])
async def agent_tools(
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("agent", "read")),
):
    settings = await agent_settings()
    actor = AgentActor.from_admin(admin)
    return [
        {
            "name": tool.name,
            "description": tool.description,
            "write": tool.write,
            "min_tier": tool.min_tier.value,
        }
        for tool in available_tools(actor, settings)
    ]


# ---------------------------------------------------------------------------
# Settings and operating principles
# ---------------------------------------------------------------------------

settings_operator = SettingsOperation(OperatorType.API)


async def _stored_agent_settings(db: AsyncSession) -> AgentSettings:
    """The current ``settings.agent`` section, with the provider key masked as the API returns it."""
    schema = await settings_operator.get_settings(db)
    return schema.agent or AgentSettings()


async def _save_agent_settings(db: AsyncSession, agent: AgentSettings) -> AgentSettings:
    result = await settings_operator.modify_settings(db, SettingsSchema(agent=agent))
    return result.agent or AgentSettings()


def _invalid_settings(exc: ValidationError) -> HTTPException:
    first = exc.errors()[0] if exc.errors() else {}
    return HTTPException(status_code=422, detail=f"Invalid agent settings: {first.get('msg', 'validation error')}")


@router.get("/settings", response_model=AgentSettings)
async def get_agent_configuration(
    db: AsyncSession = Depends(get_db),
    _: AdminDetails = Depends(require_permission("agent", "configure")),
):
    """Read the agent section of the panel settings (the provider key is always masked)."""
    return await _stored_agent_settings(db)


@router.put("/settings", response_model=AgentSettings)
async def update_agent_configuration(
    payload: AgentSettingsUpdate,
    db: AsyncSession = Depends(get_db),
    _: AdminDetails = Depends(require_permission("agent", "configure")),
):
    """Partially update the agent settings over the API.

    Fields that are left out keep their stored value, ``api_key="***"`` keeps the stored key, and
    the merged section is validated before it is persisted so the panel can never boot with an
    agent configuration it cannot parse.
    """
    current = await _stored_agent_settings(db)
    merged = {**current.model_dump(), **payload.model_dump(exclude_unset=True)}
    try:
        candidate = AgentSettings.model_validate(merged)
    except ValidationError as exc:
        raise _invalid_settings(exc) from exc
    return await _save_agent_settings(db, candidate)


@router.get("/instructions", response_model=AgentInstructionsResponse)
async def get_agent_instructions(
    db: AsyncSession = Depends(get_db),
    _: AdminDetails = Depends(require_permission("agent", "read")),
):
    """The operating principles every agent channel follows, plus the bundled defaults."""
    return AgentInstructionsResponse(**instructions.summary(await _stored_agent_settings(db)))


@router.put("/instructions", response_model=AgentInstructionsResponse)
async def update_agent_instructions(
    payload: AgentInstructionsUpdate,
    db: AsyncSession = Depends(get_db),
    _: AdminDetails = Depends(require_permission("agent", "configure")),
):
    """Replace the operating principles (Markdown) used by every agent channel."""
    try:
        content = instructions.validate(payload.content)
    except instructions.InstructionsError as exc:
        raise _http_error(exc) from exc
    current = await _stored_agent_settings(db)
    try:
        candidate = AgentSettings.model_validate({**current.model_dump(), "instructions": content})
    except ValidationError as exc:
        raise _invalid_settings(exc) from exc
    await _save_agent_settings(db, candidate)
    return AgentInstructionsResponse(**instructions.summary(candidate))


@router.post("/instructions/reset", response_model=AgentInstructionsResponse)
async def reset_agent_instructions(
    db: AsyncSession = Depends(get_db),
    _: AdminDetails = Depends(require_permission("agent", "configure")),
):
    """Drop the custom principles and fall back to the Markdown file shipped with the panel."""
    current = await _stored_agent_settings(db)
    candidate = AgentSettings.model_validate({**current.model_dump(), "instructions": ""})
    await _save_agent_settings(db, candidate)
    return AgentInstructionsResponse(**instructions.summary(candidate))


# ---------------------------------------------------------------------------
# Chat
# ---------------------------------------------------------------------------


@router.post("/chat", response_model=AgentChatResponse)
async def agent_chat(
    payload: AgentChatRequest,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails | None = Depends(optional_admin),
):
    settings = await agent_settings()
    actor = await _actor_from(payload.landing_token, admin, db)
    if admin is not None and not actor.can("agent", "chat"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Permission denied: agent.chat")

    try:
        return await agent_runtime.chat(
            db,
            text=payload.text,
            actor=actor,
            session_key=payload.session_key,
            channel="api" if admin is not None else "landing",
            locale=payload.locale or settings.language,
            confirm_action_id=payload.confirm_action_id,
        )
    except (AgentError, ToolError, ShopError, SmartConnectionError) as exc:
        raise _http_error(exc) from exc


@router.get("/conversations", response_model=AgentConversationsResponse)
async def list_conversations(
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("agent", "read")),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
):
    query = select(AgentConversation).order_by(AgentConversation.id.desc())
    if not admin.is_owner:
        query = query.where(AgentConversation.admin_id == admin.id)
    total = (await db.execute(select(func.count()).select_from(query.subquery()))).scalar() or 0
    rows = (await db.execute(query.limit(limit).offset(offset))).scalars().all()
    return AgentConversationsResponse(
        conversations=[AgentConversationResponse.model_validate(row) for row in rows],
        total=int(total),
    )


@router.get("/conversations/{session_key}/messages", response_model=list[AgentMessageResponse])
async def conversation_messages(
    session_key: str,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("agent", "read")),
    limit: int = Query(default=50, ge=1, le=200),
):
    conversation = (
        await db.execute(select(AgentConversation).where(AgentConversation.session_key == session_key))
    ).scalar_one_or_none()
    if conversation is None or (not admin.is_owner and conversation.admin_id != admin.id):
        raise HTTPException(status_code=404, detail="Conversation not found")
    rows = (
        (
            await db.execute(
                select(AgentMessage)
                .where(AgentMessage.conversation_id == conversation.id)
                .order_by(AgentMessage.id.desc())
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    return [AgentMessageResponse.model_validate(row) for row in reversed(rows)]


@router.get("/actions", response_model=list[AgentActionResponse])
async def list_actions(
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("agent", "read")),
    limit: int = Query(default=50, ge=1, le=200),
):
    query = select(AgentActionLog).order_by(AgentActionLog.id.desc()).limit(limit)
    if not admin.is_owner:
        query = query.where(AgentActionLog.admin_id == admin.id)
    rows = (await db.execute(query)).scalars().all()
    return [AgentActionResponse.model_validate(row) for row in rows]


# ---------------------------------------------------------------------------
# Knowledge base
# ---------------------------------------------------------------------------


@router.post("/knowledge/sync", response_model=KnowledgeSyncResponse)
async def sync_knowledge(
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("agent", "configure")),
):
    settings = await agent_settings()
    try:
        return await knowledge.sync_knowledge(db, triggered_by=f"api:{admin.username}", settings=settings)
    except (knowledge.net.FetchError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/knowledge/search", response_model=KnowledgeSearchResult)
async def search_knowledge(
    q: str = Query(min_length=2, max_length=400),
    db: AsyncSession = Depends(get_db),
    _: AdminDetails = Depends(require_permission("agent", "read")),
):
    settings = await agent_settings()
    return await knowledge.search(db, q, settings=settings)


@router.get("/knowledge/documents", response_model=list[KnowledgeDocumentResponse])
async def list_documents(
    db: AsyncSession = Depends(get_db),
    _: AdminDetails = Depends(require_permission("agent", "read")),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
):
    rows = (
        (
            await db.execute(
                select(AgentKnowledgeDocument).order_by(AgentKnowledgeDocument.id).limit(limit).offset(offset)
            )
        )
        .scalars()
        .all()
    )
    return [KnowledgeDocumentResponse.model_validate(row) for row in rows]


@router.get("/knowledge/sources", response_model=list[KnowledgeSourceResponse])
async def list_sources(
    db: AsyncSession = Depends(get_db),
    _: AdminDetails = Depends(require_permission("agent", "read")),
):
    rows = (await db.execute(select(AgentKnowledgeSource).order_by(AgentKnowledgeSource.priority))).scalars().all()
    counts = dict(
        (
            await db.execute(
                select(AgentKnowledgeDocument.source_id, func.count(AgentKnowledgeDocument.id)).group_by(
                    AgentKnowledgeDocument.source_id
                )
            )
        ).all()
    )
    result = []
    for row in rows:
        item = KnowledgeSourceResponse.model_validate(row)
        item.documents = int(counts.get(row.id, 0))
        result.append(item)
    return result


@router.post("/knowledge/sources", response_model=KnowledgeSourceResponse, status_code=status.HTTP_201_CREATED)
async def create_source(
    payload: KnowledgeSourceCreate,
    db: AsyncSession = Depends(get_db),
    _: AdminDetails = Depends(require_permission("agent", "configure")),
):
    if payload.kind == "remote_url" and not payload.url:
        raise HTTPException(status_code=400, detail="remote_url sources need a url")
    exists = (
        await db.execute(select(AgentKnowledgeSource).where(AgentKnowledgeSource.name == payload.name))
    ).scalar_one_or_none()
    if exists is not None:
        raise HTTPException(status_code=409, detail="A source with this name already exists")
    row = AgentKnowledgeSource(
        name=payload.name,
        kind=payload.kind.value,
        url=payload.url,
        language=payload.language,
        enabled=payload.enabled,
        priority=payload.priority,
        builtin=False,
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    knowledge.invalidate_cache()
    return KnowledgeSourceResponse.model_validate(row)


@router.patch("/knowledge/sources/{source_id}", response_model=KnowledgeSourceResponse)
async def modify_source(
    source_id: int,
    payload: KnowledgeSourceModify,
    db: AsyncSession = Depends(get_db),
    _: AdminDetails = Depends(require_permission("agent", "configure")),
):
    row = (
        await db.execute(select(AgentKnowledgeSource).where(AgentKnowledgeSource.id == source_id))
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Source not found")
    for key, value in payload.model_dump(exclude_unset=True).items():
        setattr(row, key, value)
    await db.commit()
    await db.refresh(row)
    knowledge.invalidate_cache()
    return KnowledgeSourceResponse.model_validate(row)


@router.delete("/knowledge/sources/{source_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_source(
    source_id: int,
    db: AsyncSession = Depends(get_db),
    _: AdminDetails = Depends(require_permission("agent", "configure")),
):
    row = (
        await db.execute(select(AgentKnowledgeSource).where(AgentKnowledgeSource.id == source_id))
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Source not found")
    if row.builtin:
        raise HTTPException(status_code=409, detail="Built-in sources can be disabled but not deleted")
    await db.delete(row)
    await db.commit()
    knowledge.invalidate_cache()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------------------------------
# Smart connection
# ---------------------------------------------------------------------------


@router.post("/smart-connection/tests", response_model=SmartTestResponse)
async def create_smart_test(
    payload: SmartTestPayload,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails | None = Depends(optional_admin),
):
    settings = await agent_settings()
    actor: AgentActor | None = None
    if admin is not None:
        actor = AgentActor.from_admin(admin)
    channel = "api" if admin is not None else ("landing" if payload.token else "web")
    if settings.smart_connection.require_token and actor is None and not payload.token:
        raise HTTPException(status_code=401, detail="A subscription token is required")
    try:
        result = await submit_test(db, payload, actor=actor, channel=channel, settings=settings.smart_connection)
    except SmartConnectionError as exc:
        raise _http_error(exc) from exc
    return result


@router.get("/smart-connection/profiles", response_model=SmartProfilesResponse)
async def list_smart_profiles(
    db: AsyncSession = Depends(get_db),
    _: AdminDetails = Depends(require_permission("agent", "read")),
    limit: int = Query(default=50, ge=1, le=200),
):
    rows = await list_profiles(db, limit=limit)
    return SmartProfilesResponse(
        profiles=[SmartProfileResponse.model_validate(row) for row in rows],
        total=len(rows),
    )


# ---------------------------------------------------------------------------
# Shared subscription pool
# ---------------------------------------------------------------------------


@router.get("/shared-subs/sources", response_model=list[SharedSubSourceResponse])
async def shared_sub_sources(
    db: AsyncSession = Depends(get_db),
    _: AdminDetails = Depends(require_permission("agent", "read")),
):
    return await shared_subs.list_sources(db)


@router.post("/shared-subs/sources", response_model=SharedSubSourceResponse, status_code=status.HTTP_201_CREATED)
async def create_shared_sub_source(
    payload: SharedSubSourceCreate,
    db: AsyncSession = Depends(get_db),
    _: AdminDetails = Depends(require_permission("agent", "configure")),
):
    try:
        return await shared_subs.create_source(db, payload)
    except shared_subs.SharedSubError as exc:
        raise _http_error(exc) from exc


@router.patch("/shared-subs/sources/{source_id}", response_model=SharedSubSourceResponse)
async def modify_shared_sub_source(
    source_id: int,
    payload: SharedSubSourceModify,
    db: AsyncSession = Depends(get_db),
    _: AdminDetails = Depends(require_permission("agent", "configure")),
):
    try:
        return await shared_subs.modify_source(db, source_id, payload)
    except shared_subs.SharedSubError as exc:
        raise _http_error(exc) from exc


@router.delete("/shared-subs/sources/{source_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_shared_sub_source(
    source_id: int,
    db: AsyncSession = Depends(get_db),
    _: AdminDetails = Depends(require_permission("agent", "configure")),
):
    try:
        await shared_subs.delete_source(db, source_id)
    except shared_subs.SharedSubError as exc:
        raise _http_error(exc) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/shared-subs/sync", response_model=SharedSubSyncResponse)
async def sync_shared_subs(
    db: AsyncSession = Depends(get_db),
    _: AdminDetails = Depends(require_permission("agent", "configure")),
    force: bool = Query(default=True),
):
    settings = await agent_settings()
    return await shared_subs.sync_all(db, force=force, settings=settings)


@router.get("/shared-subs/stats", response_model=SharedSubStatsResponse)
async def shared_sub_stats(
    db: AsyncSession = Depends(get_db),
    _: AdminDetails = Depends(require_permission("agent", "read")),
):
    return await shared_subs.stats(db)


@router.get("/shared-subs/pool", response_model=list[dict])
async def shared_sub_pool(
    db: AsyncSession = Depends(get_db),
    _: AdminDetails = Depends(require_permission("agent", "read")),
    limit: int = Query(default=50, ge=1, le=200),
    protocol: Annotated[list[str] | None, Query()] = None,
):
    rows = await shared_subs.pool(db, limit=limit, protocols=protocol)
    return [
        {
            "fingerprint": row.fingerprint,
            "protocol": row.protocol,
            "host": row.host,
            "port": row.port,
            "remark": row.remark,
            "healthy": row.healthy,
            "seen_count": row.seen_count,
        }
        for row in rows
    ]


# ---------------------------------------------------------------------------
# Landing page settings
# ---------------------------------------------------------------------------


@router.get("/landing", response_model=LandingPageConfig)
async def get_landing(
    db: AsyncSession = Depends(get_db),
    _: AdminDetails = Depends(require_permission("agent", "read")),
):
    settings = await agent_settings()
    return await landing.landing_config(db, settings=settings)


@router.get("/landing/url", response_model=dict)
async def landing_url(
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_owner),
):
    settings = await agent_settings()
    base = str(request.base_url).rstrip("/")
    return {
        "url": f"{base}/{settings.landing.slug}/{admin.username}",
        "slug": settings.landing.slug,
    }


# ---------------------------------------------------------------------------
# Public landing page
# ---------------------------------------------------------------------------


@page_router.get("/share/{admin_username}", response_class=HTMLResponse)
async def landing_page(
    admin_username: str,
    t: str | None = Query(default=None, max_length=512),
    db: AsyncSession = Depends(get_db),
):
    settings = await agent_settings()
    if not settings.landing.enabled:
        raise HTTPException(status_code=404, detail="Not found")
    if not admin_username.replace("_", "").replace("-", "").replace(".", "").isalnum():
        raise HTTPException(status_code=404, detail="Not found")
    context = await landing.build_context(db, username=admin_username, subscription_token=t, settings=settings)
    html = landing.render_landing(context)
    return HTMLResponse(
        content=html,
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )


__all__ = ["page_router", "router"]
