import hmac
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from aiogram.utils.web_app import WebAppInitData, safe_parse_webapp_init_data
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy import delete, func, select
from sqlalchemy.orm import selectinload

from app.db import AsyncSession, get_db
from app.db.crud.admin import (
    build_admin_details,
    find_admins_by_telegram_id,
    get_admin as get_admin_by_username,
    get_admin_by_id as get_admin_by_id_crud,
    get_admin_by_telegram_id,
)
from app.db.crud.api_key import delete_api_key, get_api_key_by_raw_key, increment_api_key_usage
from app.db.models import Admin, AdminUsageLogs, APIKey, User
from app.models.admin import AdminDetails, AdminRoleData, AdminStatus, AdminValidationResult, verify_password
from app.models.admin_role import RoleAccess, RoleFeatures, RoleLimits, RolePermissions
from app.models.api_key import APIKeyResponse
from app.models.settings import Telegram
from app.notification import remove_api_key as notify_delete_api_key
from app.operation.api_key_usage_buffer import record_api_key_usage
from app.operation.permissions import PermissionDenied, enforce_permission, intersect_permissions, is_scope_all
from app.settings import telegram_settings
from app.utils.jwt import get_admin_payload, get_admin_token_binding, get_secret_key
from config import auth_settings, runtime_settings

MINI_APP_LOGIN_MAX_AGE = timedelta(hours=24)

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/admin/token", auto_error=False)

# Owner-level role data given to env admins — full permissions, bypasses all checks
_ENV_ADMIN_ROLE = AdminRoleData(
    is_owner=True,
    permissions=RolePermissions(),  # is_owner=True bypasses permission checks entirely
    limits=RoleLimits(),
    features=RoleFeatures(),
    access=RoleAccess(),
)


def _is_token_valid_for_admin(db_admin: Admin, payload: dict, secret_key: str) -> bool:
    """Match a signed token to the current database admin credentials."""
    if db_admin.username != payload["username"] or not payload.get("binding"):
        return False
    if not hmac.compare_digest(payload["binding"], get_admin_token_binding(db_admin.hashed_password, secret_key)):
        return False
    if not db_admin.password_reset_at:
        return True
    if not payload.get("created_at"):
        return False
    return db_admin.password_reset_at.astimezone(UTC) <= payload.get("created_at")


def _extract_api_key(request: Request) -> str | None:
    auth = request.headers.get("Authorization")
    x_api_key = request.headers.get("X-Api-Key")

    if x_api_key:
        return x_api_key.strip()

    if not auth:
        return None

    scheme, _, credentials = auth.partition(" ")
    if not scheme or not credentials:
        return None

    scheme = scheme.lower().strip()
    credentials = credentials.strip()
    if scheme == "apikey":
        return credentials
    return None


async def _build_admin_metrics(db: AsyncSession, admin_id: int) -> tuple[int, int]:
    total_users = (await db.execute(select(func.count(User.id)).where(User.admin_id == admin_id))).scalar() or 0
    reseted_usage = (
        await db.execute(
            select(func.coalesce(func.sum(AdminUsageLogs.used_traffic_at_reset), 0)).where(
                AdminUsageLogs.admin_id == admin_id
            )
        )
    ).scalar() or 0
    return int(total_users), int(reseted_usage)


@dataclass
class StreamAuthorization:
    """Admission belongs to one HTTP stream. Recheck the live credentials on every sample."""

    admitted: bool = False
    key_id: int | None = None
    max_requests: int | None = None
    delete_on_close: bool = False

    async def finish(self, db: AsyncSession, request: Request) -> None:
        # Keep the exhausted row available for revocation/permission checks
        # while streaming. New requests are already rejected by is_usable.
        raw_key = _extract_api_key(request)
        if not self.delete_on_close or not raw_key:
            return
        key = await get_api_key_by_raw_key(db, raw_key)
        if key is None or key.id != self.key_id or not key.is_limited or not key.delete_on_limit:
            return
        response = APIKeyResponse.model_validate(key)
        username = key.admin.username
        # Do not delete a rotated, reset or extended key during disconnect.
        result = await db.execute(
            delete(APIKey)
            .where(
                APIKey.id == key.id,
                APIKey.key_hash == key.key_hash,
                APIKey.delete_on_limit.is_(True),
                APIKey.is_limited,
            )
            .execution_options(synchronize_session=False)
        )
        await db.commit()
        if result.rowcount:
            await notify_delete_api_key(response, username, "system (request limit reached)")


async def get_admin_from_api_key(
    db: AsyncSession, raw_key: str, *, with_metrics: bool = False, stream: StreamAuthorization | None = None
) -> AdminDetails | None:
    """Authenticate a usable key and cap custom grants by the admin's current role."""
    if not raw_key:
        return

    if not raw_key.startswith("pg_key_"):
        return

    uuid_str = raw_key[7:]
    try:
        parsed_key = UUID(uuid_str)
    except ValueError:
        return
    if parsed_key.version != 4:
        return

    db_key = await get_api_key_by_raw_key(db, raw_key)
    if db_key is None:
        return

    db_admin = db_key.admin
    if db_admin is None:
        return

    if stream is not None and stream.admitted:
        if stream.key_id != db_key.id or not db_key.is_active_credential:
            return
        # Reaching the admission quota does not revoke a running stream.
        # Compare with the last observed limit, including a change to unlimited.
        if db_key.is_limited and (not stream.max_requests or db_key.max_requests < stream.max_requests):
            return
        stream.max_requests = db_key.max_requests
    else:
        if not db_key.is_usable:
            return
        new_count = 0
        if db_key.max_requests is None:
            # Without a limit the counter is only a statistic, so requests do not queue on the key's row for it.
            record_api_key_usage(db_key.id, db_key.key_hash)
        else:
            new_count = await increment_api_key_usage(db, db_key.id)
            if new_count is None:
                # The key hit its max_requests limit concurrently; treat as exhausted.
                return
        reached_limit = db_key.max_requests is not None and db_key.max_requests > 0 and new_count >= db_key.max_requests
        if stream is not None:
            stream.key_id = db_key.id
            stream.max_requests = db_key.max_requests
            stream.delete_on_close = reached_limit and db_key.delete_on_limit
        elif reached_limit and db_key.delete_on_limit:
            api_key_resp = APIKeyResponse.model_validate(db_key)
            await delete_api_key(db, db_key)
            await db.commit()
            await notify_delete_api_key(api_key_resp, db_admin.username, "system (request limit reached)")
        # Otherwise, once reached, is_usable rejects the key on the next request via is_limited.

    if with_metrics:
        total_users, reseted_usage = await _build_admin_metrics(db, db_admin.id)
        admin = build_admin_details(db_admin, total_users=total_users, reseted_usage=reseted_usage)
    else:
        admin = build_admin_details(db_admin)

    if not db_key.inherit_permissions:
        permissions = RolePermissions.model_validate(db_key.permissions)
        if not admin.is_owner:
            permissions = intersect_permissions(
                permissions, admin.role.permissions if admin.role else RolePermissions()
            )
        role_data = dict(admin.role.model_dump() if admin.role else {})
        role_data["permissions"] = permissions.model_dump()
        role_data["is_owner"] = False  # API keys are never owner-level
        admin.role = AdminRoleData.model_validate(role_data)
        admin._custom_api_key_id = db_key.id
    return admin


async def get_admin(db: AsyncSession, token: str) -> AdminDetails | None:
    secret_key = await get_secret_key()
    payload = await get_admin_payload(token, secret_key=secret_key)
    if not payload:
        return None

    db_admin = None
    if payload.get("admin_id") is not None:
        db_admin = await get_admin_by_id_crud(db, payload["admin_id"], load_users=False, load_usage_logs=False)

    else:
        db_admin = await get_admin_by_username(db, payload["username"], load_users=False, load_usage_logs=False)

    if db_admin:
        if not _is_token_valid_for_admin(db_admin, payload, secret_key):
            return None
        return build_admin_details(db_admin)

    # Env admin fallback — no DB record, but username is a known env admin
    if payload["admin_id"] is None and payload["username"] in auth_settings.sudoers:
        return AdminDetails(username=payload["username"], role=_ENV_ADMIN_ROLE)

    return None


async def get_admin_with_metrics(db: AsyncSession, token: str) -> AdminDetails | None:
    secret_key = await get_secret_key()
    payload = await get_admin_payload(token, secret_key=secret_key)
    if not payload:
        return None

    total_users_subquery = (
        select(func.count(User.id)).where(User.admin_id == Admin.id).correlate(Admin).scalar_subquery()
    )
    reseted_usage_subquery = (
        select(func.coalesce(func.sum(AdminUsageLogs.used_traffic_at_reset), 0))
        .where(AdminUsageLogs.admin_id == Admin.id)
        .correlate(Admin)
        .scalar_subquery()
    )

    base_stmt = select(Admin, total_users_subquery, reseted_usage_subquery).options(selectinload(Admin.role))

    if payload.get("admin_id") is not None:
        admin_row = (await db.execute(base_stmt.where(Admin.id == payload["admin_id"]))).one_or_none()
    else:
        admin_row = (await db.execute(base_stmt.where(Admin.username == payload["username"]))).one_or_none()

    if admin_row:
        db_admin, total_users, reseted_usage = admin_row
        if not _is_token_valid_for_admin(db_admin, payload, secret_key):
            return None
        return build_admin_details(db_admin, total_users=total_users, reseted_usage=reseted_usage)

    # Env admin fallback — no DB record, but username is a known env admin
    if payload["admin_id"] is None and payload["username"] in auth_settings.sudoers:
        return AdminDetails(username=payload["username"], role=_ENV_ADMIN_ROLE)

    return None


async def _get_admin_from_request_credentials(
    request: Request,
    db: AsyncSession,
    token: str | None,
    *,
    with_metrics: bool = False,
    allow_api_key: bool = True,
    stream: StreamAuthorization | None = None,
) -> AdminDetails | None:
    admin: AdminDetails | None = None

    if token and not (stream and stream.admitted and stream.key_id is not None):
        try:
            if with_metrics:
                admin = await get_admin_with_metrics(db, token)
            else:
                admin = await get_admin(db, token)
        except HTTPException as exc:
            if exc.status_code not in (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN):
                raise
            admin = None

    if not admin and allow_api_key:
        api_key = _extract_api_key(request)
        if api_key:
            admin = await get_admin_from_api_key(db, api_key, with_metrics=with_metrics, stream=stream)

    return admin


async def get_current(request: Request, db: AsyncSession = Depends(get_db), token: str | None = Depends(oauth2_scheme)):
    return await get_current_for_request(request, db, token)


async def get_current_session(
    request: Request, db: AsyncSession = Depends(get_db), token: str | None = Depends(oauth2_scheme)
):
    """Require an admin session rather than an API key for credential enrollment."""
    return await get_current_for_request(request, db, token, allow_api_key=False)


async def get_current_for_request(
    request: Request,
    db: AsyncSession,
    token: str | None,
    *,
    with_metrics: bool = False,
    allow_api_key: bool = True,
    stream: StreamAuthorization | None = None,
) -> AdminDetails:
    admin = await _get_admin_from_request_credentials(
        request,
        db,
        token,
        with_metrics=with_metrics,
        allow_api_key=allow_api_key,
        stream=stream,
    )

    if not admin:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if admin.status == AdminStatus.disabled:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="your account has been disabled",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return admin


async def get_current_with_metrics(
    request: Request,
    db: AsyncSession = Depends(get_db),
    token: str | None = Depends(oauth2_scheme),
):
    admin = await _get_admin_from_request_credentials(request, db, token, with_metrics=True)

    if not admin:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if admin.status == AdminStatus.disabled:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="your account has been disabled",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return admin


async def require_permission_for_request(
    request: Request,
    db: AsyncSession,
    token: str | None,
    resource: str,
    action: str,
    *,
    stream: StreamAuthorization | None = None,
) -> AdminDetails:
    admin = await get_current_for_request(request, db, token, stream=stream)
    try:
        enforce_permission(admin, resource, action)
    except PermissionDenied as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    return admin


def require_permission(resource: str, action: str):
    """FastAPI dependency factory — checks RBAC permission for resource+action."""

    async def _check(admin: AdminDetails = Depends(get_current)):
        try:
            enforce_permission(admin, resource, action)
        except PermissionDenied as e:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
        return admin

    return _check


def require_any_permission(*permissions: tuple[str, str]):
    """FastAPI dependency factory — allow if any resource+action grant passes."""

    async def _check(admin: AdminDetails = Depends(get_current)):
        for resource, action in permissions:
            try:
                enforce_permission(admin, resource, action)
                return admin
            except PermissionDenied:
                continue
        detail = " or ".join(f"{resource}.{action}" for resource, action in permissions)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=f"Permission denied: {detail}")

    return _check


def require_scope_all(resource: str, action: str):
    """
    FastAPI dependency factory — checks RBAC permission AND requires scope=all (or owner).
    Used for operations that affect all users regardless of ownership.
    """

    async def _check(admin: AdminDetails = Depends(get_current)):
        try:
            enforce_permission(admin, resource, action)
        except PermissionDenied as e:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))

        # Scope check: must be owner or have scope=ALL (or True = no scope restriction)
        if not is_scope_all(admin, resource, action):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Permission denied: {resource}.{action} requires scope=all",
            )
        return admin

    return _check


async def require_owner(admin: AdminDetails = Depends(get_current)):
    """FastAPI dependency — allows only the owner (is_owner=True)."""
    if not admin.is_owner:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only the owner can perform this action")
    return admin


async def validate_admin(db: AsyncSession, username: str, password: str) -> AdminValidationResult | None:
    """Validate admin credentials against the database, with env admin fallback."""
    db_admin = await get_admin_by_username(db, username, load_users=False, load_usage_logs=False)
    if db_admin and await verify_password(password, db_admin.hashed_password):
        return AdminValidationResult(
            id=db_admin.id,
            username=db_admin.username,
            status=db_admin.status,
            hashed_password=db_admin.hashed_password,
        )

    # Env admin fallback — only allowed in debug/testing
    if not db_admin and auth_settings.sudoers.get(username) == password:
        if not runtime_settings.debug:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="env admin not allowed in production")
        return AdminValidationResult(username=username, status=AdminStatus.active)

    return None


async def validate_mini_app_admin(db: AsyncSession, token: str) -> AdminValidationResult | None:
    """Validate raw MiniApp init data and return it as AdminValidationResult object"""
    settings: Telegram = await telegram_settings()

    if not settings.mini_app_login or not settings.enable:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="service unavailable",
        )

    try:
        data: WebAppInitData = safe_parse_webapp_init_data(token=settings.token, init_data=token)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="invalid token",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Whoever has initData can log in with it, so it must not work forever. Telegram signs auth_date with the rest.
    if datetime.now(UTC) - data.auth_date > MINI_APP_LOGIN_MAX_AGE:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="invalid token",
            headers={"WWW-Authenticate": "Bearer"},
        )

    duplicate_admins = await find_admins_by_telegram_id(db, data.user.id, limit=2)
    if len(duplicate_admins) > 1:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Telegram ID is assigned to multiple admins. Please contact support.",
        )

    db_admin = await get_admin_by_telegram_id(db, data.user.id, load_users=False, load_usage_logs=False)
    if db_admin:
        return AdminValidationResult(
            id=db_admin.id,
            username=db_admin.username,
            status=db_admin.status,
            hashed_password=db_admin.hashed_password,
        )
    return None
