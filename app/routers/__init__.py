from fastapi import APIRouter

from . import (
    admin,
    admin_role,
    api_key,
    client_auth,
    client_billing,
    client_template,
    core,
    group,
    home,
    host,
    hwid,
    node,
    passkey,
    settings,
    setup,
    subscription,
    system,
    user,
    user_template,
)

api_router = APIRouter()

routers = [
    home.router,
    client_auth.router,
    client_billing.router,
    admin.router,
    api_key.router,
    admin_role.router,
    setup.router,
    system.router,
    settings.router,
    group.router,
    core.router,
    client_template.router,
    host.router,
    node.router,
    user.router,
    subscription.router,
    user_template.router,
    hwid.router,
    passkey.router,
]

for router in routers:
    api_router.include_router(router)

__all__ = ["api_router"]
