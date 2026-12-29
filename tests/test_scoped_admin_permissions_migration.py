import importlib.util
from pathlib import Path

import sqlalchemy as sa


def _load_migration_module():
    path = Path("app/db/migrations/versions/c3e9f1a7b2d4_scoped_admin_permissions.py")
    spec = importlib.util.spec_from_file_location("scoped_admin_permissions_migration", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_downgrade_denies_scope_own_instead_of_widening_it():
    module = _load_migration_module()

    assert module._remove_actions(
        {"read": {"scope": 1}, "update": {"scope": 2}, "delete": True, "set_status": True}
    ) == {
        "read": False,
        "update": {"scope": 2},
        "delete": True,
    }


def test_new_actions_follow_the_action_they_were_part_of(monkeypatch):
    module = _load_migration_module()
    before = {
        1: {"admins": {"update": True, "delete": True, "read": True}, "users": {"read": {"scope": 1}}},
        2: {"admins": {"update": True, "delete": False}},
        3: {"admins": {"read": True}},
        4: {"users": {"update": {"scope": 2}}},
        5: {},
    }

    engine = sa.create_engine("sqlite://")
    metadata = sa.MetaData()
    tables = [
        sa.Table(name, metadata, sa.Column("id", sa.Integer, primary_key=True), sa.Column("permissions", sa.JSON))
        for name in ("admin_roles", "api_keys")
    ]
    metadata.create_all(engine)
    with engine.begin() as connection:
        for table in tables:
            connection.execute(table.insert(), [{"id": key, "permissions": value} for key, value in before.items()])
        monkeypatch.setattr(module.op, "get_bind", lambda: connection)

        module._update_admins_permissions(module._add_actions)
        upgraded = [dict(connection.execute(sa.select(table.c.id, table.c.permissions)).all()) for table in tables]
        module._update_admins_permissions(module._remove_actions)
        downgraded = [dict(connection.execute(sa.select(table.c.id, table.c.permissions)).all()) for table in tables]

    for permissions in upgraded:
        assert permissions[1]["admins"] == {
            **before[1]["admins"],
            "set_status": True,
            "set_users_status": True,
            "delete_users": True,
        }
        assert permissions[1]["users"] == before[1]["users"]
        assert permissions[2]["admins"] == {
            **before[2]["admins"],
            "set_status": True,
            "set_users_status": True,
            "delete_users": False,
        }
        assert {key: permissions[key] for key in (3, 4, 5)} == {key: before[key] for key in (3, 4, 5)}
    assert downgraded == [before, before]
