from app.db.models import Admin
from app.models.admin import AdminDetails
from app.models.admin_role import PermissionScope, RoleAccess, RoleFeatures, RoleLimits, RolePermissions


class PermissionDenied(Exception):
    def __init__(self, detail: str = "Permission denied"):
        self.detail = detail
        super().__init__(detail)


class LimitExceeded(Exception):
    def __init__(self, detail: str):
        self.detail = detail
        super().__init__(detail)


def _resolve_scope(action_perm) -> PermissionScope | None:
    """Return PermissionScope if the action value is a scoped permission, else None."""
    if isinstance(action_perm, dict):
        raw = action_perm.get("scope")
        if raw is not None:
            return PermissionScope(raw)
    return None


def _get_resource_action(admin: AdminDetails, resource: str, action: str):
    """Return the action permission value for resource+action, or None if missing."""
    permissions = admin.role.permissions if admin.role else None
    resource_perms = permissions.get(resource) if permissions else None
    return (resource_perms or {}).get(action) if resource_perms is not None else None


def _permission_level(value) -> PermissionScope:
    """Map an action to its access level, denying missing or malformed grants."""
    if value is True:
        return PermissionScope.ALL
    if isinstance(value, dict) and set(value) == {"scope"}:
        try:
            return PermissionScope(value["scope"])
        except ValueError, TypeError:
            pass
    return PermissionScope.NONE


def intersect_permissions(requested: RolePermissions, ceiling: RolePermissions) -> RolePermissions:
    """Keep only grants permitted by both maps, choosing the narrower action scope."""
    effective = {}
    for resource, actions in requested.model_dump(exclude_none=True).items():
        allowed_actions = ceiling.get(resource)
        if allowed_actions is None:
            continue
        effective[resource] = {}
        for action, value in actions.items():
            allowed = allowed_actions.get(action)
            scope = min(_permission_level(value), _permission_level(allowed))
            if scope == PermissionScope.NONE:
                grant = False
            elif value is True and allowed is True:
                grant = True
            else:
                grant = {"scope": scope}
            effective[resource][action] = grant
    return RolePermissions.model_validate(effective)


_READ_ACTIONS = frozenset({"read", "read_simple", "read_general", "logs", "stats"})


def enforce_permission(admin: AdminDetails, resource: str, action: str) -> None:
    """
    Check if admin has permission for resource+action.
    Raises PermissionDenied if not allowed.

    Resolution order:
    1. role.is_owner → ALLOW unconditionally
    2. admin.is_limited:
       - role.disabled_when_limited=True → DENY all actions
       - role.disabled_when_limited=False → DENY write actions, allow read actions
    3. permissions[resource][action]:
       - missing              → DENY
       - True                 → ALLOW
       - {scope: NONE (0)}    → DENY (explicitly disabled)
       - {scope: OWN  (1)}    → ALLOW (scope enforced separately)
       - {scope: ALL  (2)}    → ALLOW
    """
    if admin.is_owner:
        return

    if admin.is_limited:
        if admin.role and admin.role.disabled_when_limited:
            raise PermissionDenied("Admin is limited — all access blocked")
        if action not in _READ_ACTIONS:
            raise PermissionDenied("Admin is limited — write actions blocked")

    action_perm = _get_resource_action(admin, resource, action)
    if not action_perm:
        raise PermissionDenied(f"Permission denied: {resource}.{action}")

    scope = _resolve_scope(action_perm)
    if scope is PermissionScope.NONE:
        raise PermissionDenied(f"Permission denied: {resource}.{action}")


def enforce_scope(admin: AdminDetails, resource: str, action: str, target_admin_id: int | None) -> None:
    """
    Enforce scope restriction (users resource only). Call AFTER enforce_permission.
    Raises PermissionDenied if scope is OWN and target doesn't belong to this admin.
    """
    if admin.is_owner:
        return

    action_perm = _get_resource_action(admin, resource, action)
    if _resolve_scope(action_perm) is PermissionScope.OWN and target_admin_id != admin.id:
        raise PermissionDenied(f"Permission denied: {resource}.{action} (scope: own)")


def is_scope_all(admin: AdminDetails, resource: str, action: str) -> bool:
    """
    Return True if the action has scope=ALL or True (no scope restriction).
    Used to gate operations that require all-user access.
    """
    if admin.is_owner:
        return True
    action_perm = _get_resource_action(admin, resource, action)
    if action_perm is None:
        return False
    scope = _resolve_scope(action_perm)
    if scope is None:
        # True = allowed with no scope restriction = effectively all
        return action_perm is True
    return scope is PermissionScope.ALL


def get_scope_admin_id(admin: AdminDetails, resource: str, action: str) -> int | None:
    """
    Return admin.id if scope=OWN, else None.
    Pass as admin_id to CRUD queries so the DB enforces scope.
    """
    if admin.is_owner:
        return None
    if admin.role is None:
        return None
    action_perm = _get_resource_action(admin, resource, action)
    if _resolve_scope(action_perm) is PermissionScope.OWN:
        return admin.id
    return None


def is_admin_in_scope(admin: AdminDetails, action: str, target: Admin | AdminDetails) -> bool:
    """
    Return False if `admins.<action>` has scope=OWN and the target is neither the admin itself nor one of its own
    admins. Does not check that the action is allowed at all; use enforce_permission for that.
    """
    scope_admin_id = get_scope_admin_id(admin, "admins", action)
    return scope_admin_id is None or scope_admin_id in (target.id, target.parent_id)


def get_effective_limits(admin: AdminDetails) -> RoleLimits:
    """
    Merge role limits with per-admin permission_overrides.
    Non-null override values win over role limits.
    """
    base = admin.role.limits if admin.role else RoleLimits()
    return merge_limits(base, admin.permission_overrides)


def get_allowed_group_ids(admin: AdminDetails) -> list[int] | None:
    """None means all groups allowed (owner or no restriction)."""
    if admin.is_owner or admin.role is None:
        return None
    return admin.role.access.allowed_group_ids


def get_allowed_template_ids(admin: AdminDetails) -> list[int] | None:
    """None means all templates allowed (owner or no restriction)."""
    if admin.is_owner or admin.role is None:
        return None
    return admin.role.access.allowed_template_ids


def get_allowed_role_ids(admin: AdminDetails) -> list[int] | None:
    """Roles the admin may give to others. None means no restriction besides the privilege ceiling."""
    if admin.is_owner or admin.role is None:
        return None
    return admin.role.access.allowed_role_ids


def _intersect_ids(requested: list[int] | None, allowed: list[int] | None) -> list[int] | None:
    if allowed is None:
        return requested
    if requested is None:
        return allowed
    return [i for i in requested if i in set(allowed)]


def apply_group_access(admin: AdminDetails, ids: list[int] | None) -> list[int] | None:
    """Intersect requested ids with admin's allowed_group_ids."""
    return _intersect_ids(ids, get_allowed_group_ids(admin))


def apply_template_access(admin: AdminDetails, ids: list[int] | None) -> list[int] | None:
    """Intersect requested ids with admin's allowed_template_ids."""
    return _intersect_ids(ids, get_allowed_template_ids(admin))


def apply_role_access(admin: AdminDetails, ids: list[int] | None) -> list[int] | None:
    """Intersect requested ids with admin's allowed_role_ids."""
    return _intersect_ids(ids, get_allowed_role_ids(admin))


# --- Privilege ceiling: an admin may only grant or manage what it holds itself ---

# Limits where a larger value (or no value) is looser, and where a smaller value (or no value) is looser.
_UPPER_BOUND_LIMITS = ("max_users", "data_limit_max", "expire_max", "max_hwid_per_user", "on_hold_timeout_max")
_LOWER_BOUND_LIMITS = ("data_limit_min", "expire_min", "min_hwid_per_user", "on_hold_timeout_min")


def _traffic_quota(data_limit: int | None) -> int | None:
    """The enforced traffic quota: only a positive data_limit limits traffic, anything else is unlimited."""
    return data_limit if data_limit is not None and data_limit > 0 else None


def _granted_level(value) -> PermissionScope:
    """The access an action value actually grants, mirroring enforce_permission and get_scope_admin_id:
    a falsy value or scope NONE denies, scope OWN restricts to own resources, anything else is unrestricted."""
    if not value:
        return PermissionScope.NONE
    if isinstance(value, dict) and "scope" in value:
        try:
            return PermissionScope(value["scope"])
        except ValueError, TypeError:
            return PermissionScope.ALL
    return PermissionScope.ALL


def _permissions_within(target: RolePermissions, ceiling: RolePermissions) -> bool:
    for resource, actions in target.model_dump(exclude_none=True).items():
        allowed_actions = ceiling.get(resource)
        for action, value in actions.items():
            level = _granted_level(value)
            if level == PermissionScope.NONE:
                continue
            allowed = allowed_actions.get(action) if allowed_actions is not None else None
            if level > _granted_level(allowed):
                return False
    return True


def _ids_within(target: list[int] | None, ceiling: list[int] | None) -> bool:
    if ceiling is None:
        return True
    if target is None:
        return False
    return set(target) <= set(ceiling)


def _access_within(target: RoleAccess, ceiling: RoleAccess) -> bool:
    if ceiling.require_template and not target.require_template:
        return False
    return _ids_within(target.allowed_group_ids, ceiling.allowed_group_ids) and _ids_within(
        target.allowed_template_ids, ceiling.allowed_template_ids
    )


def _features_within(target: RoleFeatures, ceiling: RoleFeatures) -> bool:
    return all(getattr(ceiling, name) or not getattr(target, name) for name in type(target).model_fields)


def _limits_within(target: RoleLimits, ceiling: RoleLimits) -> bool:
    for name in _UPPER_BOUND_LIMITS:
        bound = getattr(ceiling, name)
        value = getattr(target, name)
        if bound is not None and (value is None or value > bound):
            return False
    for name in _LOWER_BOUND_LIMITS:
        bound = getattr(ceiling, name)
        value = getattr(target, name)
        if bound is not None and (value is None or value < bound):
            return False
    return True


def _admin_management_within(
    permissions: RolePermissions,
    limits: RoleLimits,
    access: RoleAccess,
    ceiling_limits: RoleLimits,
    ceiling_access: RoleAccess,
) -> bool:
    """max_admins and allowed_role_ids only mean something for an admin that can create or update other admins."""
    admins = permissions.admins
    can_create = admins is not None and _granted_level(admins.create) != PermissionScope.NONE
    can_update = admins is not None and _granted_level(admins.update) != PermissionScope.NONE
    bound = ceiling_limits.max_admins
    if can_create and bound is not None and (limits.max_admins is None or limits.max_admins > bound):
        return False
    if can_create or can_update:
        return _ids_within(access.allowed_role_ids, ceiling_access.allowed_role_ids)
    return True


def merge_limits(base: RoleLimits, overrides: RoleLimits | None) -> RoleLimits:
    """Role limits with non-null per-admin overrides applied (same rule as get_effective_limits)."""
    if overrides is None:
        return base
    return base.model_copy(
        update={k: getattr(overrides, k) for k in overrides.model_fields_set if getattr(overrides, k) is not None}
    )


def is_within_privileges(
    admin: AdminDetails,
    *,
    is_owner: bool,
    permissions: RolePermissions,
    limits: RoleLimits,
    features: RoleFeatures,
    access: RoleAccess,
    data_limit: int | None,
) -> bool:
    """
    Return True if an admin with the given role and per-admin settings holds no more than `admin` does.
    `limits` must already include the target's per-admin overrides. A data_limit of None, 0 or below means
    unlimited, as in update_admin and the runtime quota checks, which only enforce positive values.
    The owner is unrestricted.
    """
    if admin.is_owner:
        return True
    if is_owner:
        return False
    role = admin.role
    if role is None:
        return False
    if not _permissions_within(permissions, role.permissions):
        return False
    if not _access_within(access, role.access):
        return False
    if not _features_within(features, role.features):
        return False
    ceiling_limits = get_effective_limits(admin)
    if not _limits_within(limits, ceiling_limits):
        return False
    if not _admin_management_within(permissions, limits, access, ceiling_limits, role.access):
        return False
    # An admin with a traffic quota cannot hand out an unlimited or larger one.
    quota = _traffic_quota(admin.data_limit)
    if quota is None:
        return True
    target_quota = _traffic_quota(data_limit)
    return target_quota is not None and target_quota <= quota
