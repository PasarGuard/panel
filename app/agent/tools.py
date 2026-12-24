"""The agent's toolbelt.

Every capability is declared once with a JSON schema, the RBAC permission it needs, and whether
it writes. The runtime only offers a tool to an actor that is allowed to use it, and it validates
the arguments with the tool's pydantic model before the handler runs. Nothing here executes shell
commands, raw SQL, or arbitrary URLs.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent import access, knowledge, shop as shop_service
from app.agent.access import AgentActor
from app.agent.smart_connection import SmartConnectionError
from app.agent.text import redact_mapping, truncate
from app.db.agent_models import AgentConversation
from app.db.models import Node, User
from app.models.agent import AgentTier
from app.models.settings import AgentSettings
from app.models.user import UserCreate
from app.operation import OperatorType
from app.operation.user import UserOperation
from app.utils.logger import get_logger

logger = get_logger("agent-tools")

TIER_ORDER = {
    AgentTier.USER.value: 0,
    AgentTier.RESELLER.value: 1,
    AgentTier.ADMIN.value: 2,
    AgentTier.OWNER.value: 3,
}


class ToolError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class ToolDenied(ToolError):
    def __init__(self, message: str = "You are not allowed to use this tool"):
        super().__init__(message, status_code=403)


@dataclass
class ToolContext:
    db: AsyncSession
    actor: AgentActor
    settings: AgentSettings
    conversation: AgentConversation | None = None


# ---------------------------------------------------------------------------
# Argument models
# ---------------------------------------------------------------------------


class EmptyArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")


class KnowledgeSearchArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=2, max_length=400)


class PlanListArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    include_disabled: bool = Field(default=False)


class CreateOrderArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plan_id: int = Field(gt=0)
    discount_code: str | None = Field(default=None, max_length=64)
    username: str | None = Field(default=None, max_length=64)


class TopupArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    amount: int = Field(gt=0, le=1_000_000_000)
    reference: str = Field(min_length=3, max_length=128)
    method: str = Field(default="card", max_length=24)


class CreateUserArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=3, max_length=32, pattern=r"^[A-Za-z0-9_]+$")
    data_limit_gb: float | None = Field(default=None, ge=0, le=100_000)
    expire_days: int | None = Field(default=None, ge=0, le=3650)
    hwid_limit: int | None = Field(default=None, ge=0, le=1000)
    group_ids: list[int] = Field(default_factory=list, max_length=50)


class UserStatusArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=1, max_length=128)
    status: Literal["active", "disabled", "limited"]


class OrderArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    order_no: str = Field(min_length=3, max_length=32)
    reason: str | None = Field(default=None, max_length=300)


@dataclass
class Tool:
    name: str
    description: str
    args_model: type[BaseModel]
    handler: Callable[[ToolContext, BaseModel], Awaitable[dict[str, Any]]]
    permission: tuple[str, str] | None = None
    write: bool = False
    min_tier: AgentTier = AgentTier.USER
    summary_template: str = "{name}"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _gb_to_bytes(value: float | None) -> int | None:
    if value is None:
        return None
    return int(value * 1024**3)


def _actor_is_admin(ctx: ToolContext) -> bool:
    return ctx.actor.admin is not None


async def _own_user(ctx: ToolContext):
    if ctx.actor.user_id is None:
        return None
    from app.db.crud.user import get_user_by_id

    return await get_user_by_id(ctx.db, ctx.actor.user_id, load_admin=False, load_usage_logs=False)


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------


async def _knowledge_search(ctx: ToolContext, args: KnowledgeSearchArgs) -> dict[str, Any]:
    result = await knowledge.search(ctx.db, args.query, limit=ctx.settings.knowledge.top_k, settings=ctx.settings)
    return {
        "query": result.query,
        "hits": [hit.model_dump() for hit in result.hits],
    }


async def _panel_status(ctx: ToolContext, _: EmptyArgs) -> dict[str, Any]:
    from app.db.models import CoreConfig, Group, ProxyHost

    hosts = (await ctx.db.execute(select(func.count(ProxyHost.id)))).scalar() or 0
    groups = (await ctx.db.execute(select(func.count(Group.id)))).scalar() or 0
    cores = (await ctx.db.execute(select(func.count(CoreConfig.id)))).scalar() or 0
    nodes = (await ctx.db.execute(select(func.count(Node.id)))).scalar() or 0
    users = (await ctx.db.execute(select(User.status, func.count(User.id)).group_by(User.status))).all()
    return redact_mapping(
        {
            "hosts": int(hosts),
            "groups": int(groups),
            "cores": int(cores),
            "nodes": int(nodes),
            "users_by_status": {getattr(status, "value", str(status)): int(count) for status, count in users},
            "healthy": bool(hosts and groups and cores),
        }
    )


async def _setup_checklist(ctx: ToolContext, _: EmptyArgs) -> dict[str, Any]:
    status = await _panel_status(ctx, EmptyArgs())
    steps: list[dict[str, str]] = []
    if not status["cores"]:
        steps.append(
            {
                "step": "core",
                "title": "ساخت هسته Xray",
                "detail": "یک Core با کانفیگ JSON معتبر بسازید (POST /api/core).",
            }
        )
    if not status["nodes"]:
        steps.append(
            {
                "step": "node",
                "title": "افزودن نود",
                "detail": "سرور خود را به‌عنوان Node ثبت و متصل کنید (POST /api/node).",
            }
        )
    if not status["groups"]:
        steps.append(
            {
                "step": "group",
                "title": "ساخت گروه",
                "detail": "گروه، inboundهای قابل استفادهٔ کاربر را تعیین می‌کند (POST /api/group).",
            }
        )
    if not status["hosts"]:
        steps.append(
            {
                "step": "host",
                "title": "افزودن هاست",
                "detail": "هاست، شکل لینک اشتراک و ویژگی‌های دور زدن فیلترینگ را می‌سازد (POST /api/host).",
            }
        )
    if not steps:
        steps.append(
            {
                "step": "ready",
                "title": "پنل آماده است",
                "detail": "هسته، نود، گروه و هاست موجود است؛ می‌توانید کاربر بسازید و لینک اشتراک بدهید.",
            }
        )
    return {"status": status, "steps": steps}


async def _list_plans(ctx: ToolContext, args: PlanListArgs) -> dict[str, Any]:
    plans = await shop_service.list_plans(ctx.db, ctx.actor, include_disabled=args.include_disabled)
    return plans.model_dump()


async def _wallet_balance(ctx: ToolContext, _: EmptyArgs) -> dict[str, Any]:
    wallet = await access.load_wallet(ctx.db, ctx.actor)
    if wallet is None:
        return {"wallet": None, "message": "کیف پولی برای این حساب ثبت نشده است."}
    return {"wallet": shop_service.wallet_view(wallet).model_dump(mode="json")}


async def _create_order(ctx: ToolContext, args: CreateOrderArgs) -> dict[str, Any]:
    from app.models.shop import OrderCreate

    order, wallet = await shop_service.create_order(
        ctx.db,
        ctx.actor,
        OrderCreate(
            plan_id=args.plan_id,
            discount_code=args.discount_code,
            username=args.username,
            idempotency_key=f"agent:{ctx.conversation.id}:{args.plan_id}:{args.username or ''}"
            if ctx.conversation
            else None,
        ),
        settings=await shop_settings_cached(),
    )
    return {"order": order.model_dump(mode="json"), "wallet": wallet.model_dump(mode="json")}


async def shop_settings_cached():
    from app.settings import shop_settings

    return await shop_settings()


async def _submit_topup(ctx: ToolContext, args: TopupArgs) -> dict[str, Any]:
    from app.models.shop import TopupRequest

    payment = await shop_service.submit_topup(
        ctx.db,
        ctx.actor,
        TopupRequest(amount=args.amount, reference=args.reference, method=args.method),
        settings=await shop_settings_cached(),
    )
    return {"payment": payment.model_dump(mode="json")}


async def _my_subscription(ctx: ToolContext, _: EmptyArgs) -> dict[str, Any]:
    db_user = await _own_user(ctx)
    if db_user is None:
        return {"subscription_url": None, "message": "حساب اشتراکی به این گفتگو متصل نیست."}
    operation = UserOperation(OperatorType.SYSTEM)
    user = await operation.validate_user(db_user)
    return {
        "username": user.username,
        "status": getattr(user.status, "value", user.status),
        "subscription_url": user.subscription_url,
        "expire": user.expire,
        "data_limit": user.data_limit,
        "used_traffic": user.used_traffic,
    }


async def _smart_test_hint(ctx: ToolContext, _: EmptyArgs) -> dict[str, Any]:
    return {
        "endpoint": "/api/agent/smart-connection/tests",
        "requirements": "توکن اشتراک یا توکن پروفایل را در بدنه بفرستید.",
        "recommended_interval_hours": ctx.settings.smart_connection.recipe_ttl_hours,
        "enabled": ctx.settings.smart_connection.enabled,
    }


async def _create_user(ctx: ToolContext, args: CreateUserArgs) -> dict[str, Any]:
    admin = ctx.actor.admin
    if admin is None:
        raise ToolDenied("Only admins can create users")
    operation = UserOperation(OperatorType.SYSTEM)
    # ``expire`` is an absolute Unix timestamp, not a duration.
    expire = int(datetime.now(UTC).timestamp()) + args.expire_days * 86400 if args.expire_days is not None else None
    user = await operation.create_user(
        ctx.db,
        UserCreate(
            username=args.username,
            data_limit=_gb_to_bytes(args.data_limit_gb),
            expire=expire,
            hwid_limit=args.hwid_limit,
            group_ids=args.group_ids or [],
        ),
        admin,
    )
    return {
        "username": user.username,
        "status": getattr(user.status, "value", user.status),
        "subscription_url": user.subscription_url,
        "expire": user.expire,
        "data_limit": user.data_limit,
    }


async def _set_user_status(ctx: ToolContext, args: UserStatusArgs) -> dict[str, Any]:
    admin = ctx.actor.admin
    if admin is None:
        raise ToolDenied("Only admins can change user status")
    from app.models.user import UserModify

    operation = UserOperation(OperatorType.SYSTEM)
    user = await operation.modify_user(ctx.db, args.username, UserModify(status=args.status), admin)
    return {
        "username": user.username,
        "status": getattr(user.status, "value", user.status),
    }


async def _list_nodes(ctx: ToolContext, _: EmptyArgs) -> dict[str, Any]:
    rows = (await ctx.db.execute(select(Node).order_by(Node.id).limit(100))).scalars().all()
    return {
        "nodes": [
            {
                "id": node.id,
                "name": node.name,
                "status": getattr(node.status, "value", str(node.status)),
                "usage_coefficient": node.usage_coefficient,
                "data_limit": node.data_limit,
            }
            for node in rows
        ]
    }


async def _approve_order(ctx: ToolContext, args: OrderArgs) -> dict[str, Any]:
    reviewer = ctx.actor
    order = await shop_service.approve_order(ctx.db, reviewer, args.order_no, settings=await shop_settings_cached())
    return {"order": order.model_dump(mode="json")}


async def _sync_knowledge(ctx: ToolContext, _: EmptyArgs) -> dict[str, Any]:
    result = await knowledge.sync_knowledge(
        ctx.db, triggered_by=f"agent:{ctx.actor.username or 'customer'}", settings=ctx.settings
    )
    return result.model_dump(mode="json")


TOOLS: dict[str, Tool] = {
    "knowledge_search": Tool(
        name="knowledge_search",
        description="Search the panel knowledge base (setup, nodes, hosts, subscription, troubleshooting).",
        args_model=KnowledgeSearchArgs,
        handler=_knowledge_search,
        permission=("agent", "chat"),
        summary_template="knowledge search: {query}",
    ),
    "panel_status": Tool(
        name="panel_status",
        description="Counts of cores, nodes, groups, hosts and users of this panel.",
        args_model=EmptyArgs,
        handler=_panel_status,
        permission=("agent", "read"),
    ),
    "setup_checklist": Tool(
        name="setup_checklist",
        description="Ordered setup steps, based on what this panel is still missing.",
        args_model=EmptyArgs,
        handler=_setup_checklist,
        permission=("agent", "read"),
    ),
    "list_plans": Tool(
        name="list_plans",
        description="List the sellable plans with prices and limits.",
        args_model=PlanListArgs,
        handler=_list_plans,
    ),
    "wallet_balance": Tool(
        name="wallet_balance",
        description="Current wallet balance and reserved amount for this customer.",
        args_model=EmptyArgs,
        handler=_wallet_balance,
    ),
    "create_order": Tool(
        name="create_order",
        description="Buy a plan with the wallet balance. Reservations are refundable until fulfillment.",
        args_model=CreateOrderArgs,
        handler=_create_order,
        write=True,
    ),
    "submit_topup": Tool(
        name="submit_topup",
        description="Register a card/crypto payment receipt for a wallet topup awaiting admin approval.",
        args_model=TopupArgs,
        handler=_submit_topup,
        write=True,
    ),
    "my_subscription": Tool(
        name="my_subscription",
        description="Subscription link, expiry and traffic of the customer's own account.",
        args_model=EmptyArgs,
        handler=_my_subscription,
    ),
    "smart_test_hint": Tool(
        name="smart_test_hint",
        description="How to run the smart-connection test and where to post the result.",
        args_model=EmptyArgs,
        handler=_smart_test_hint,
    ),
    "admin_create_user": Tool(
        name="admin_create_user",
        description="Create a panel user (admin/owner only, honours the admin's RBAC limits).",
        args_model=CreateUserArgs,
        handler=_create_user,
        permission=("users", "create"),
        write=True,
        min_tier=AgentTier.ADMIN,
        summary_template="create user {username}",
    ),
    "admin_set_user_status": Tool(
        name="admin_set_user_status",
        description="Activate, disable or limit one user (admin/owner only, scope checked by RBAC).",
        args_model=UserStatusArgs,
        handler=_set_user_status,
        permission=("users", "update"),
        write=True,
        min_tier=AgentTier.ADMIN,
        summary_template="set {username} to {status}",
    ),
    "admin_list_nodes": Tool(
        name="admin_list_nodes",
        description="List nodes and their status (admin/owner only).",
        args_model=EmptyArgs,
        handler=_list_nodes,
        permission=("nodes", "read"),
        min_tier=AgentTier.ADMIN,
    ),
    "admin_approve_order": Tool(
        name="admin_approve_order",
        description="Approve a pending shop order and create its user (admin/owner only).",
        args_model=OrderArgs,
        handler=_approve_order,
        permission=("shop", "approve"),
        write=True,
        min_tier=AgentTier.ADMIN,
        summary_template="approve order {order_no}",
    ),
    "admin_sync_knowledge": Tool(
        name="admin_sync_knowledge",
        description="Refresh the knowledge base from all enabled sources.",
        args_model=EmptyArgs,
        handler=_sync_knowledge,
        permission=("agent", "configure"),
        write=True,
        min_tier=AgentTier.ADMIN,
    ),
}


def is_available(tool: Tool, actor: AgentActor, settings: AgentSettings) -> bool:
    if settings.allow_tools and tool.name not in settings.allow_tools:
        return False
    if TIER_ORDER.get(actor.tier.value, 0) < TIER_ORDER.get(tool.min_tier.value, 0):
        return False
    # RBAC only applies to admins; customers are limited by their tier (and never reach admin tools).
    if not actor.is_admin:
        return True
    # Chatting is not executing: a write tool needs agent.execute on top of its own permission.
    if tool.write and not actor.can("agent", "execute"):
        return False
    return tool.permission is None or actor.can(*tool.permission)


def available_tools(actor: AgentActor, settings: AgentSettings) -> list[Tool]:
    return [tool for tool in TOOLS.values() if is_available(tool, actor, settings)]


def tool_specs(actor: AgentActor, settings: AgentSettings) -> list[dict[str, Any]]:
    specs = []
    for tool in available_tools(actor, settings):
        schema = tool.args_model.model_json_schema()
        schema.pop("title", None)
        specs.append(
            {
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": schema,
                },
            }
        )
    return specs


def describe_call(name: str, arguments: dict[str, Any]) -> str:
    tool = TOOLS.get(name)
    template = tool.summary_template if tool else name
    safe = redact_mapping(arguments)
    try:
        return truncate(template.format(**{key: safe.get(key, "") for key in safe}), 400)
    except KeyError, IndexError:
        return truncate(f"{name}: {safe}", 400)


async def parse_arguments(name: str, arguments: dict[str, Any]) -> BaseModel:
    tool = TOOLS.get(name)
    if tool is None:
        raise ToolError(f"Unknown tool: {name}", status_code=404)
    if not isinstance(arguments, dict):
        raise ToolError("Tool arguments must be an object", status_code=400)
    try:
        return tool.args_model.model_validate(arguments)
    except ValidationError as exc:
        first = exc.errors()[0] if exc.errors() else {}
        raise ToolError(f"Invalid arguments for {name}: {first.get('msg', 'validation error')}", 400) from exc


async def execute(name: str, arguments: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    tool = TOOLS.get(name)
    if tool is None:
        raise ToolError(f"Unknown tool: {name}", status_code=404)
    if not is_available(tool, ctx.actor, ctx.settings):
        raise ToolDenied(f"Tool {name} is not available for this account")
    parsed = await parse_arguments(name, arguments)
    try:
        result = await tool.handler(ctx, parsed)
    except ToolError, SmartConnectionError:
        raise
    except PermissionError as exc:
        raise ToolDenied(str(exc)) from exc
    except ValueError as exc:
        raise ToolError(str(exc), status_code=400) from exc
    return redact_mapping(result) if isinstance(result, dict) else {"result": redact_mapping(result)}
