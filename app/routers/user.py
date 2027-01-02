from datetime import datetime as dt
from typing import Annotated

from fastapi import APIRouter, Depends, Request, status

from app.db import AsyncSession, get_db
from app.models.admin import AdminDetails
from app.models.settings import ConfigFormat
from app.models.stats import (
    Period,
    UserCountMetric,
    UserCountMetricStatsList,
    UserUsageStatsList,
    UserUsageTotalsList,
)
from app.models.user import (
    BulkUser,
    BulkUsersActionResponse,
    BulkUsersApplyTemplate,
    BulkUsersCreateResponse,
    BulkUsersFromTemplate,
    BulkUsersSelection,
    BulkUsersSetOwner,
    CreateUserFromTemplate,
    ExpiredUsersQuery,
    ModifyUserByTemplate,
    MovedUsersResponse,
    MoveOwnerlessUsers,
    RemoveUsersResponse,
    UserCreate,
    UserListQuery,
    UserModify,
    UserResponse,
    UserSimpleListQuery,
    UsersResponse,
    UsersSimpleResponse,
    UserStatusToggle,
    UserSubscriptionUpdateChart,
    UserSubscriptionUpdateList,
    UsersUsageBreakdownQuery,
    UsersUsageQuery,
    UsersUsageTotalsQuery,
    UserUsageQuery,
)
from app.operation import OperatorType
from app.operation.node import NodeOperation
from app.operation.subscription import SubscriptionOperation
from app.operation.user import UserOperation
from app.utils import responses

from .authentication import require_permission, require_scope_all
from .dependencies import (
    get_expired_users_query,
    get_user_list_query,
    get_user_simple_list_query,
    get_user_usage_query,
    get_users_usage_breakdown_query,
    get_users_usage_query,
    get_users_usage_totals_query,
)

user_operator = UserOperation(operator_type=OperatorType.API)
node_operator = NodeOperation(operator_type=OperatorType.API)
subscription_operator = SubscriptionOperation(operator_type=OperatorType.API)
router = APIRouter(tags=["User"], prefix="/api/user", responses={401: responses._401})


@router.post(
    "",
    response_model=UserResponse,
    responses={400: responses._400, 409: responses._409},
    status_code=status.HTTP_201_CREATED,
)
async def create_user(
    new_user: UserCreate,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "create")),
):
    """
    Create a new user

    - **username**: 3 to 32 characters, can include a-z, 0-9, and underscores.
    - **status**: User's status, defaults to `active`. Special rules if `on_hold`.
    - **expire**: UTC datetime for account expiration. Use `0` for unlimited.
    - **data_limit**: Max data usage in bytes (e.g., `1073741824` for 1GB). `0` means unlimited.
    - **data_limit_reset_strategy**: Defines how/if data limit resets. `no_reset` means it never resets.
    - **proxy_settings**: Dictionary of protocol settings (e.g., `vmess`, `vless`) will generate data for all protocol by default.
    - **group_ids**: List of group IDs to assign to the user.
    - **note**: Optional text field for additional user information or notes.
    - **on_hold_timeout**: UTC timestamp when `on_hold` status should start or end.
    - **on_hold_expire_duration**: Duration (in seconds) for how long the user should stay in `on_hold` status.
    - **next_plan**: Next user plan (resets after use).
    """

    return await user_operator.create_user(db, new_user=new_user, admin=admin)


@router.put(
    "/{id}",
    response_model=UserResponse,
    responses={400: responses._400, 403: responses._403, 404: responses._404},
)
async def modify_user(
    id: int,
    modified_user: UserModify,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "update")),
):
    """
    Modify an existing user

    - **id**: Cannot be changed. Used to identify the user.
    - **status**: User's new status. Can be 'active', 'disabled', 'on_hold', 'limited', or 'expired'.
    - **expire**: UTC datetime for new account expiration. Set to `0` for unlimited, `null` for no change.
    - **data_limit**: New max data usage in bytes (e.g., `1073741824` for 1GB). Set to `0` for unlimited, `null` for no change.
    - **data_limit_reset_strategy**: New strategy for data limit reset. Options include 'daily', 'weekly', 'monthly', or 'no_reset'.
    - **proxies**: Dictionary of new protocol settings (e.g., `vmess`, `vless`). Empty dictionary means no change.
    - **group_ids**: List of new group IDs to assign to the user. Empty list means no change.
    - **note**: New optional text for additional user information or notes. `null` means no change.
    - **on_hold_timeout**: New UTC timestamp for when `on_hold` status should start or end. Only applicable if status is changed to 'on_hold'.
    - **on_hold_expire_duration**: New duration (in seconds) for how long the user should stay in `on_hold` status. Only applicable if status is changed to 'on_hold'.
    - **next_plan**: Next user plan (resets after use).

    Note: Fields set to `null` or omitted will not be modified.
    """
    return await user_operator.modify_user_by_id(db, user_id=id, modified_user=modified_user, admin=admin)


@router.put(
    "/by-username/{username}",
    response_model=UserResponse,
    responses={400: responses._400, 403: responses._403, 404: responses._404},
)
async def modify_user_by_username(
    username: str,
    modified_user: UserModify,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "update")),
):
    return await user_operator.modify_user(db, username=username, modified_user=modified_user, admin=admin)


@router.put(
    "/by-id/{user_id}",
    response_model=UserResponse,
    responses={400: responses._400, 403: responses._403, 404: responses._404},
)
async def modify_user_by_id(
    user_id: int,
    modified_user: UserModify,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "update")),
):
    return await user_operator.modify_user_by_id(db, user_id=user_id, modified_user=modified_user, admin=admin)


@router.put(
    "/{id}/disabled",
    response_model=UserResponse,
    responses={400: responses._400, 403: responses._403, 404: responses._404},
)
async def set_user_disabled(
    id: int,
    body: UserStatusToggle,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "update")),
):
    return await user_operator.set_user_disabled_by_id(db, user_id=id, toggle=body, admin=admin)


@router.put(
    "/by-username/{username}/disabled",
    response_model=UserResponse,
    responses={400: responses._400, 403: responses._403, 404: responses._404},
)
async def set_user_disabled_by_username(
    username: str,
    body: UserStatusToggle,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "update")),
):
    return await user_operator.set_user_disabled(db, username=username, toggle=body, admin=admin)


@router.put(
    "/by-id/{user_id}/disabled",
    response_model=UserResponse,
    responses={400: responses._400, 403: responses._403, 404: responses._404},
)
async def set_user_disabled_by_id(
    user_id: int,
    body: UserStatusToggle,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "update")),
):
    return await user_operator.set_user_disabled_by_id(db, user_id=user_id, toggle=body, admin=admin)


@router.delete("/{id}", responses={403: responses._403, 404: responses._404}, status_code=status.HTTP_204_NO_CONTENT)
async def remove_user(
    id: int,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "delete")),
):
    """Remove a user"""
    return await user_operator.remove_user_by_id(db, user_id=id, admin=admin)


@router.delete(
    "/by-username/{username}",
    responses={403: responses._403, 404: responses._404},
    status_code=status.HTTP_204_NO_CONTENT,
)
async def remove_user_by_username(
    username: str,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "delete")),
):
    return await user_operator.remove_user(db, username=username, admin=admin)


@router.delete(
    "/by-id/{user_id}",
    responses={403: responses._403, 404: responses._404},
    status_code=status.HTTP_204_NO_CONTENT,
)
async def remove_user_by_id(
    user_id: int,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "delete")),
):
    return await user_operator.remove_user_by_id(db, user_id=user_id, admin=admin)


@router.post("/{id}/reset", response_model=UserResponse, responses={403: responses._403, 404: responses._404})
async def reset_user_data_usage(
    id: int,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "reset_usage")),
):
    """Reset user data usage"""
    return await user_operator.reset_user_data_usage_by_id(db, user_id=id, admin=admin)


@router.post(
    "/by-username/{username}/reset",
    response_model=UserResponse,
    responses={403: responses._403, 404: responses._404},
)
async def reset_user_data_usage_by_username(
    username: str,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "reset_usage")),
):
    return await user_operator.reset_user_data_usage(db, username=username, admin=admin)


@router.post(
    "/by-id/{user_id}/reset", response_model=UserResponse, responses={403: responses._403, 404: responses._404}
)
async def reset_user_data_usage_by_id(
    user_id: int,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "reset_usage")),
):
    return await user_operator.reset_user_data_usage_by_id(db, user_id=user_id, admin=admin)


@router.post("/{id}/revoke_sub", response_model=UserResponse, responses={403: responses._403, 404: responses._404})
async def revoke_user_subscription(
    id: int,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "revoke_sub")),
):
    """Revoke users subscription (Subscription link and proxies)"""
    return await user_operator.revoke_user_sub_by_id(db, user_id=id, admin=admin)


@router.post(
    "/by-username/{username}/revoke_sub",
    response_model=UserResponse,
    responses={403: responses._403, 404: responses._404},
)
async def revoke_user_subscription_by_username(
    username: str,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "revoke_sub")),
):
    return await user_operator.revoke_user_sub(db, username=username, admin=admin)


@router.post(
    "/by-id/{user_id}/revoke_sub",
    response_model=UserResponse,
    responses={403: responses._403, 404: responses._404},
)
async def revoke_user_subscription_by_id(
    user_id: int,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "revoke_sub")),
):
    return await user_operator.revoke_user_sub_by_id(db, user_id=user_id, admin=admin)


@router.post("s/reset", responses={403: responses._403, 404: responses._404})
async def reset_users_data_usage(
    db: AsyncSession = Depends(get_db), admin: AdminDetails = Depends(require_scope_all("users", "reset_usage"))
):
    """Reset all users data usage"""
    await user_operator.reset_users_data_usage(db, admin)
    await node_operator.restart_all_node(db, admin, after_save=True)
    return {}


@router.get(
    "s/sub_update/chart",
    response_model=UserSubscriptionUpdateChart,
    responses={403: responses._403, 404: responses._404},
)
async def get_users_sub_update_chart(
    user_id: int | None = None,
    username: str | None = None,
    admin_id: int | None = None,
    period: Period = Period.hour,
    start: dt | None = None,
    end: dt | None = None,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "read")),
):
    """Get subscription agent distribution over a period (optionally filtered by user_id/username)."""
    return await user_operator.get_users_sub_update_chart(
        db,
        admin=admin,
        user_id=user_id,
        username=username,
        admin_id=admin_id,
        period=period,
        start=start,
        end=end,
    )


@router.put("/{id}/set_owner", response_model=UserResponse, responses={403: responses._403})
async def set_owner(
    id: int,
    admin_username: str,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "set_owner")),
):
    """Set a new owner (admin) for a user."""
    return await user_operator.set_owner_by_id(db, user_id=id, admin_username=admin_username, admin=admin)


@router.put("/by-username/{username}/set_owner", response_model=UserResponse, responses={403: responses._403})
async def set_owner_by_username(
    username: str,
    admin_username: str,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "set_owner")),
):
    return await user_operator.set_owner(db, username=username, admin_username=admin_username, admin=admin)


@router.put("/by-id/{user_id}/set_owner", response_model=UserResponse, responses={403: responses._403})
async def set_owner_by_id(
    user_id: int,
    admin_username: str,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "set_owner")),
):
    return await user_operator.set_owner_by_id(db, user_id=user_id, admin_username=admin_username, admin=admin)


@router.post("/{id}/active_next", response_model=UserResponse, responses={403: responses._403, 404: responses._404})
async def active_next_plan(
    id: int,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "activate_next_plan")),
):
    """Reset user by next plan"""
    return await user_operator.active_next_plan_by_id(db, user_id=id, admin=admin)


@router.post(
    "/by-username/{username}/active_next",
    response_model=UserResponse,
    responses={403: responses._403, 404: responses._404},
)
async def active_next_plan_by_username(
    username: str,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "activate_next_plan")),
):
    return await user_operator.active_next_plan(db, username=username, admin=admin)


@router.post(
    "/by-id/{user_id}/active_next", response_model=UserResponse, responses={403: responses._403, 404: responses._404}
)
async def active_next_plan_by_id(
    user_id: int,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "activate_next_plan")),
):
    return await user_operator.active_next_plan_by_id(db, user_id=user_id, admin=admin)


@router.get("/{id}", response_model=UserResponse, responses={403: responses._403, 404: responses._404})
async def get_user(
    id: int,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "read")),
):
    """Get user information"""
    return await user_operator.get_user_by_id(db=db, user_id=id, admin=admin)


@router.get(
    "/by-username/{username}", response_model=UserResponse, responses={403: responses._403, 404: responses._404}
)
async def get_user_by_username(
    username: str,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "read")),
):
    return await user_operator.get_user(db=db, username=username, admin=admin)


@router.get("/by-id/{user_id}", response_model=UserResponse, responses={403: responses._403, 404: responses._404})
async def get_user_by_id(
    user_id: int, db: AsyncSession = Depends(get_db), admin: AdminDetails = Depends(require_permission("users", "read"))
):
    return await user_operator.get_user_by_id(db=db, user_id=user_id, admin=admin)


@router.get(
    "/{user_id}/subscription/{client_type}",
    responses={403: responses._403, 404: responses._404},
)
async def get_user_subscription_by_id(
    request: Request,
    user_id: int,
    client_type: ConfigFormat,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "read")),
):
    """Get a user's subscription content in the requested format."""
    return await subscription_operator.user_subscription_by_id(
        db,
        user_id=user_id,
        admin=admin,
        client_type=client_type,
        request_url=str(request.url),
    )


@router.get(
    "/{id}/sub_update",
    response_model=UserSubscriptionUpdateList,
    responses={403: responses._403, 404: responses._404},
)
async def get_user_sub_update_list(
    id: int,
    offset: int = 0,
    limit: int = 10,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "read")),
):
    """Get user subscription agent list"""
    return await user_operator.get_users_sub_update_list_by_id(
        db,
        user_id=id,
        admin=admin,
        offset=offset,
        limit=limit,
    )


@router.get(
    "/by-username/{username}/sub_update",
    response_model=UserSubscriptionUpdateList,
    responses={403: responses._403, 404: responses._404},
)
async def get_user_sub_update_list_by_username(
    username: str,
    offset: int = 0,
    limit: int = 10,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "read")),
):
    return await user_operator.get_users_sub_update_list(db, username=username, admin=admin, offset=offset, limit=limit)


@router.get(
    "/by-id/{user_id}/sub_update",
    response_model=UserSubscriptionUpdateList,
    responses={403: responses._403, 404: responses._404},
)
async def get_user_sub_update_list_by_id(
    user_id: int,
    offset: int = 0,
    limit: int = 10,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "read")),
):
    return await user_operator.get_users_sub_update_list_by_id(
        db,
        user_id=user_id,
        admin=admin,
        offset=offset,
        limit=limit,
    )


@router.get(
    "s", response_model=UsersResponse, responses={400: responses._400, 403: responses._403, 404: responses._404}
)
async def get_users(
    query: Annotated[UserListQuery, Depends(get_user_list_query)],
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "read")),
):
    """Get all users"""
    return await user_operator.get_users(db=db, admin=admin, query=query)


@router.get(
    "s/simple",
    response_model=UsersSimpleResponse,
    summary="Get lightweight user list",
    description="Returns only id and username for users. Optimized for dropdowns and autocomplete.",
    responses={400: responses._400, 403: responses._403},
)
async def get_users_simple(
    query: Annotated[UserSimpleListQuery, Depends(get_user_simple_list_query)],
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "read_simple")),
):
    """Get lightweight user list with only id and username"""
    return await user_operator.get_users_simple(db=db, admin=admin, query=query)


@router.get("/{id}/usage", response_model=UserUsageStatsList, responses={403: responses._403, 404: responses._404})
async def get_user_usage(
    id: int,
    query: Annotated[UserUsageQuery, Depends(get_user_usage_query)],
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "read")),
):
    """Get users usage"""
    return await user_operator.get_user_usage_by_id(db, user_id=id, admin=admin, query=query)


@router.get(
    "/by-username/{username}/usage",
    response_model=UserUsageStatsList,
    responses={403: responses._403, 404: responses._404},
)
async def get_user_usage_by_username(
    username: str,
    query: Annotated[UserUsageQuery, Depends(get_user_usage_query)],
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "read")),
):
    return await user_operator.get_user_usage(db, username=username, admin=admin, query=query)


@router.get(
    "/by-id/{user_id}/usage",
    response_model=UserUsageStatsList,
    responses={403: responses._403, 404: responses._404},
)
async def get_user_usage_by_id(
    user_id: int,
    query: Annotated[UserUsageQuery, Depends(get_user_usage_query)],
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "read")),
):
    return await user_operator.get_user_usage_by_id(db, user_id=user_id, admin=admin, query=query)


@router.get("s/usage", response_model=UserUsageStatsList)
async def get_users_usage(
    query: Annotated[UsersUsageBreakdownQuery, Depends(get_users_usage_breakdown_query)],
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "read")),
):
    """Get all users usage"""
    return await user_operator.get_users_usage(db, admin=admin, query=query)


@router.get("s/usage/top", response_model=UserUsageTotalsList, responses={403: responses._403})
async def get_users_usage_totals(
    query: Annotated[UsersUsageTotalsQuery, Depends(get_users_usage_totals_query)],
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "read")),
):
    """Get users ranked by total usage"""
    return await user_operator.get_users_usage_totals(db, admin=admin, query=query)


@router.get("s/counts/{metric}", response_model=UserCountMetricStatsList)
async def get_users_count_metric(
    metric: UserCountMetric,
    query: Annotated[UsersUsageQuery, Depends(get_users_usage_query)],
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "read")),
):
    """Get one users activity/status count metric from usage rows."""
    return await user_operator.get_users_count_metric(db, admin=admin, metric=metric, query=query)


@router.get("s/expired", response_model=list[str])
async def get_expired_users(
    query: Annotated[ExpiredUsersQuery, Depends(get_expired_users_query)],
    db: AsyncSession = Depends(get_db),
    _: AdminDetails = Depends(require_scope_all("users", "read")),
):
    """
    Get cleanup-target users in the specified scope.

    - **target**: `expired` | `limited` | `on_hold` | `disabled` | `inactive` | `ownerless`
    - **expired_after** / **expired_before** UTC datetime (optional)
    - For `expired`: filters by expiration date.
    - For `limited` / `on_hold` / `disabled`: filters by last_status_change (when they entered that status).
    - For `inactive`: filters by last activity (online_at, or created_at if never online); expired_before is required.
    - For `ownerless`: users without an admin (e.g. left behind by a deleted admin); takes no dates and no admin_username.
    """

    return await user_operator.get_expired_users(db, query=query)


@router.delete("s/expired", response_model=RemoveUsersResponse)
async def delete_expired_users(
    query: Annotated[ExpiredUsersQuery, Depends(get_expired_users_query)],
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_scope_all("users", "delete")),
):
    """
    Delete cleanup-target users in the specified scope.

    - **target**: `expired` | `limited` | `on_hold` | `disabled` | `inactive` | `ownerless`
    - **expired_after** / **expired_before** UTC datetime (optional)
    - For `expired`: filters by expiration date.
    - For `limited` / `on_hold` / `disabled`: filters by last_status_change (when they entered that status).
    - For `inactive`: filters by last activity (online_at, or created_at if never online); expired_before is required.
    - For `ownerless`: users without an admin (e.g. left behind by a deleted admin); takes no dates and no admin_username.
    - **dry_run**: if true, returns users that would be deleted without deleting them.
    """
    return await user_operator.delete_expired_users(db, admin, query=query)


@router.post(
    "s/bulk/delete",
    response_model=RemoveUsersResponse,
    responses={400: responses._400, 403: responses._403, 404: responses._404},
)
async def bulk_delete_users(
    bulk_users: BulkUsersSelection,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "delete")),
):
    """Delete selected users by ID."""
    return await user_operator.bulk_remove_users(db, bulk_users, admin)


@router.post(
    "s/bulk/reset",
    response_model=BulkUsersActionResponse,
    responses={400: responses._400, 403: responses._403, 404: responses._404},
)
async def bulk_reset_users_data_usage(
    bulk_users: BulkUsersSelection,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "reset_usage")),
):
    """Reset usage for selected users by ID."""
    return await user_operator.bulk_reset_user_data_usage(db, bulk_users, admin)


@router.post(
    "s/bulk/disable",
    response_model=BulkUsersActionResponse,
    responses={400: responses._400, 403: responses._403, 404: responses._404},
)
async def bulk_disable_users(
    bulk_users: BulkUsersSelection,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "update")),
):
    """Disable selected users by ID."""
    return await user_operator.bulk_disable_users(db, bulk_users, admin)


@router.post(
    "s/bulk/enable",
    response_model=BulkUsersActionResponse,
    responses={400: responses._400, 403: responses._403, 404: responses._404},
)
async def bulk_enable_users(
    bulk_users: BulkUsersSelection,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "update")),
):
    """Enable selected users by ID."""
    return await user_operator.bulk_enable_users(db, bulk_users, admin)


@router.post(
    "s/bulk/revoke_sub",
    response_model=BulkUsersActionResponse,
    responses={400: responses._400, 403: responses._403, 404: responses._404},
)
async def bulk_revoke_users_subscription(
    bulk_users: BulkUsersSelection,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "revoke_sub")),
):
    """Revoke subscriptions for selected users by ID."""
    return await user_operator.bulk_revoke_user_sub(db, bulk_users, admin)


@router.put(
    "s/bulk/set_owner",
    response_model=BulkUsersActionResponse,
    responses={400: responses._400, 403: responses._403, 404: responses._404},
)
async def bulk_set_owner(
    bulk_users: BulkUsersSetOwner,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "set_owner")),
):
    """Set a new owner for selected users by ID."""
    return await user_operator.bulk_set_owner(db, bulk_users, admin)


@router.post(
    "s/ownerless/set_owner",
    response_model=MovedUsersResponse,
    responses={403: responses._403, 404: responses._404},
)
async def move_ownerless_users(
    body: MoveOwnerlessUsers,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_scope_all("users", "set_owner")),
):
    """
    Move every user without an admin to an admin, for example users left behind by a deleted admin.

    `GET /api/users?no_admin=true` lists them. **disable_users** also needs `users.update` on all users.
    """
    return await user_operator.move_ownerless_users(db, admin, body)


@router.post("/from_template", status_code=status.HTTP_201_CREATED, response_model=UserResponse)
async def create_user_from_template(
    new_template_user: CreateUserFromTemplate,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "create")),
):
    return await user_operator.create_user_from_template(db, new_template_user, admin)


@router.post(
    "s/bulk/from_template",
    status_code=status.HTTP_201_CREATED,
    response_model=BulkUsersCreateResponse,
    responses={400: responses._400, 403: responses._403, 404: responses._404, 409: responses._409},
)
async def bulk_create_users_from_template(
    bulk_template_users: BulkUsersFromTemplate,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "create")),
):
    """
    Bulk create users from a template using configurable username strategies.

    - Includes the template creation fields plus `count`, `strategy`, and `start_number` (for sequences).
    - **strategy**: Username generation strategy — `sequence` or `random`.
    - **start_number**: Optional starting suffix for `sequence` strategy. Defaults to `1` and does not parse numbers from the base username.

    Returns subscription URLs for created users.
    """

    return await user_operator.bulk_create_users_from_template(db, bulk_template_users, admin)


@router.post(
    "s/bulk/apply_template",
    response_model=BulkUsersActionResponse,
    responses={400: responses._400, 403: responses._403, 404: responses._404},
)
async def bulk_apply_template_to_users(
    body: BulkUsersApplyTemplate,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "update")),
):
    """Apply a user template to selected existing users by ID."""
    return await user_operator.bulk_apply_template_to_users(db, body, admin)


@router.put("/from_template/{id}", response_model=UserResponse)
async def modify_user_with_template(
    id: int,
    modify_template_user: ModifyUserByTemplate,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "update")),
):
    return await user_operator.modify_user_with_template_by_id(db, id, modify_template_user, admin)


@router.put("/from_template/by-username/{username}", response_model=UserResponse)
async def modify_user_with_template_by_username(
    username: str,
    modify_template_user: ModifyUserByTemplate,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "update")),
):
    return await user_operator.modify_user_with_template(db, username, modify_template_user, admin)


@router.put("/from_template/by-id/{user_id}", response_model=UserResponse)
async def modify_user_with_template_by_id(
    user_id: int,
    modify_template_user: ModifyUserByTemplate,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "update")),
):
    return await user_operator.modify_user_with_template_by_id(db, user_id, modify_template_user, admin)


@router.post("s/bulk/expire", summary="Bulk sum/sub to expire of users", response_description="Success confirmation")
async def bulk_modify_users_expire(
    bulk_model: BulkUser,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_scope_all("users", "update")),
):
    """
    Bulk expire users based on the provided criteria.

    - **amount**: amount to adjust the user's quota (in seconds, positive to increase, negative to decrease) required
    - **user_ids**: Optional list of user IDs to modify
    - **admins**: Optional list of admin IDs — their users will be targeted
    - **status**: Optional status to filter users (e.g., "expired", "active"), Empty means no filtering
    - **group_ids**: Optional list of group IDs to filter users by their group membership
    - **expire_after**: Optional UTC datetime to filter users whose expire date is on or after this date
    - **expire_before**: Optional UTC datetime to filter users whose expire date is on or before this date
    """
    return await user_operator.bulk_modify_expire(db, bulk_model, admin)


@router.post(
    "s/bulk/data_limit", summary="Bulk sum/sub to data limit of users", response_description="Success confirmation"
)
async def bulk_modify_users_datalimit(
    bulk_model: BulkUser,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_scope_all("users", "update")),
):
    """
    Bulk modify users' data limit based on the provided criteria.

    - **amount**: amount to adjust the user's quota (positive to increase, negative to decrease) required
    - **user_ids**: Optional list of user IDs to modify
    - **admins**: Optional list of admin IDs — their users will be targeted
    - **status**: Optional status to filter users (e.g., "expired", "active"), Empty means no filtering
    - **group_ids**: Optional list of group IDs to filter users by their group membership
    - **expire_after**: Optional UTC datetime to filter users whose expire date is on or after this date
    - **expire_before**: Optional UTC datetime to filter users whose expire date is on or before this date
    """
    return await user_operator.bulk_modify_datalimit(db, bulk_model, admin)
