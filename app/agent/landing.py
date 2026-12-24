"""The shared subscription landing page an admin can hand to customers.

It renders server side (Jinja, autoescaped) and talks to the public shop/smart-connection
endpoints with ``fetch``. Nothing secret is embedded: a customer's subscription token only ever
comes from the URL the customer already has, and the page shows counts, not the shared pool.
"""

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent import access, shared_subs, shop as shop_service
from app.agent.access import AgentActor
from app.db.models import Admin
from app.models.agent import AgentTier, LandingPageConfig
from app.models.settings import AgentSettings, ShopSettings
from app.settings import agent_settings, shop_settings
from app.templates import render_template


async def landing_config(
    db: AsyncSession,
    *,
    settings: AgentSettings | None = None,
    admin_username: str | None = None,
) -> LandingPageConfig:
    settings = settings or await agent_settings()
    landing = settings.landing
    return LandingPageConfig(
        enabled=landing.enabled,
        slug=landing.slug,
        title=landing.title,
        subtitle=landing.subtitle,
        support_url=landing.support_url,
        theme_color=landing.theme_color,
        show_plans=landing.show_plans,
        show_wallet=landing.show_wallet,
        show_shared_subs=landing.show_shared_subs,
        show_smart_test=landing.show_smart_test,
        admin_username=admin_username,
        smart_test_enabled=settings.smart_connection.enabled,
    )


async def build_context(
    db: AsyncSession,
    *,
    username: str | None = None,
    subscription_token: str | None = None,
    settings: AgentSettings | None = None,
    shop: ShopSettings | None = None,
) -> dict[str, Any]:
    settings = settings or await agent_settings()
    shop = shop or await shop_settings()
    config = await landing_config(db, settings=settings, admin_username=username)

    admin = None
    if username:
        admin = (await db.execute(select(Admin).where(Admin.username == username))).scalar_one_or_none()

    actor = AgentActor(tier=AgentTier.USER)
    plans: list[dict[str, Any]] = []
    if shop.enable and config.show_plans:
        result = await shop_service.list_plans(db, actor)
        plans = [plan.model_dump(mode="json") for plan in result.plans]

    wallet = None
    subscription_url = None
    if subscription_token:
        token_actor = await access.resolve_landing_token(db, subscription_token)
        if token_actor is not None:
            if config.show_wallet:
                loaded = await access.load_wallet(db, token_actor)
                if loaded is not None:
                    wallet = shop_service.wallet_view(loaded).model_dump(mode="json")
            if token_actor.user_id is not None and config.show_wallet:
                from app.db.crud.user import get_user_by_id
                from app.operation import OperatorType
                from app.operation.user import UserOperation

                db_user = await get_user_by_id(db, token_actor.user_id, load_admin=False, load_usage_logs=False)
                if db_user is not None:
                    validated = await UserOperation(OperatorType.SYSTEM).validate_user(db_user)
                    subscription_url = validated.subscription_url

    pool_stats = None
    if config.show_shared_subs:
        stats = await shared_subs.stats(db)
        pool_stats = {
            "configs": stats.configs,
            "healthy": stats.healthy,
            "by_protocol": stats.by_protocol,
        }

    return {
        "config": config,
        "admin_profile": {
            "username": admin.username if admin else username,
            "title": (admin.profile_title if admin else None) or config.title,
            "support_url": (admin.support_url if admin else None) or config.support_url,
        },
        "plans": plans,
        "wallet": wallet,
        "subscription_url": subscription_url,
        "subscription_token": subscription_token or "",
        "pool": pool_stats,
        "shop": {
            "enabled": shop.enable,
            "currency": shop.currency,
            "min_topup": shop.min_topup,
            "max_topup": shop.max_topup,
            "card_number": shop.payment.card_number,
            "card_holder": shop.payment.card_holder,
            "instructions": shop.payment.instructions,
        },
        "smart": {
            "enabled": settings.smart_connection.enabled and config.show_smart_test,
            "endpoint": "/api/agent/smart-connection/tests",
        },
    }


def render_landing(context: dict[str, Any]) -> str:
    return render_template("agent/landing.html", context)
