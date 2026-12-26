import pytest

from app.models.admin import AdminDetails, AdminRoleData, AdminStatus
from app.models.admin_role import PermissionScope, RolePermissions, UsersPermissions
from app.telegram.handlers.admin import bulk_actions, user
from app.telegram.keyboards.admin import AdminPanel
from app.telegram.utils.filters import HasPermission, IsScopeAll
from app.telegram.utils.texts import Button


def _admin(scope: PermissionScope = PermissionScope.ALL, status: AdminStatus = AdminStatus.active) -> AdminDetails:
    grant = {"scope": scope}
    return AdminDetails(
        id=5,
        username="tester",
        status=status,
        role=AdminRoleData(
            permissions=RolePermissions(users=UsersPermissions(create=True, update=grant, delete=grant)),
        ),
    )


@pytest.mark.parametrize(
    ("admin", "allowed"),
    [
        pytest.param(_admin(), True, id="scope-all"),
        pytest.param(_admin(PermissionScope.OWN), False, id="scope-own"),
        pytest.param(_admin(status=AdminStatus.limited), False, id="limited"),
        pytest.param(None, False, id="not-an-admin"),
    ],
)
async def test_is_scope_all(admin, allowed):
    assert await IsScopeAll("users", "delete")(None, admin=admin) is allowed


@pytest.mark.parametrize(
    ("module", "handler"),
    [
        (bulk_actions, "bulk_template_strategy"),
        (bulk_actions, "bulk_template_start_number"),
        (user, "modify_expiry_done"),
        (user, "modify_data_limit_done"),
        (user, "modify_note_done"),
        (user, "create_user_from_template_choose"),
    ],
)
async def test_the_step_that_writes_checks_the_permission_again(module, handler):
    """An old message keeps its buttons and a dialog keeps its state after the admin loses the permission."""
    registered = [
        entry
        for observer in (module.router.message, module.router.callback_query)
        for entry in observer.handlers
        if entry.callback is getattr(module, handler)
    ]
    assert registered

    for entry in registered:
        checks = [f.callback for f in entry.filters if isinstance(f.callback, (HasPermission, IsScopeAll))]
        assert checks
        assert all([await check(None, admin=_admin()) for check in checks])
        assert not any([await check(None, admin=_admin(status=AdminStatus.limited)) for check in checks])


@pytest.mark.parametrize(("status", "shown"), [(AdminStatus.active, True), (AdminStatus.limited, False)])
def test_menu_shows_bulk_actions_only_to_admins_who_can_use_them(status, shown):
    buttons = [button.text for row in AdminPanel(_admin(status=status)).as_markup().inline_keyboard for button in row]

    assert (Button.bulk_actions in buttons) is shown
