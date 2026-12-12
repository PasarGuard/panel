from importlib import import_module

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations


def test_move_shadowsocks_method_to_inbounds_preserves_credentials_and_other_settings():
    migration = import_module("app.db.migrations.versions.91dc2b8a47f3_move_shadowsocks_method_to_inbounds")
    metadata = sa.MetaData()
    users = sa.Table("users", metadata, sa.Column("id", sa.Integer), sa.Column("proxy_settings", sa.JSON))
    templates = sa.Table("user_templates", metadata, sa.Column("id", sa.Integer), sa.Column("extra_settings", sa.JSON))
    settings = sa.Table("settings", metadata, sa.Column("id", sa.Integer), sa.Column("general", sa.JSON))
    cores = sa.Table(
        "core_configs",
        metadata,
        sa.Column("id", sa.Integer),
        sa.Column("type", sa.String),
        sa.Column("config", sa.JSON),
    )
    classic = {"protocol": "shadowsocks", "settings": {"clients": []}}
    aes = {"protocol": "shadowsocks", "settings": {"method": "aes-256-gcm", "clients": []}}
    ss2022 = {"protocol": "shadowsocks", "settings": {"method": "2022-blake3-aes-128-gcm", "password": "server-key"}}
    trojan = {"protocol": "trojan", "settings": {"clients": []}}
    config = {"inbounds": [classic, aes, ss2022, trojan]}

    with sa.create_engine("sqlite://").begin() as connection:
        metadata.create_all(connection)
        connection.execute(
            users.insert(),
            [
                {
                    "id": 1,
                    "proxy_settings": {"shadowsocks": {"method": "aes-128-gcm", "password": "secret"}, "trojan": {}},
                }
            ],
        )
        connection.execute(templates.insert(), [{"id": 1, "extra_settings": {"method": "aes-256-gcm", "keep": True}}])
        connection.execute(settings.insert(), [{"id": 1, "general": {"default_method": "aes-128-gcm", "keep": True}}])
        connection.execute(
            cores.insert(),
            [{"id": 1, "type": "xray", "config": config}, {"id": 2, "type": "singbox", "config": config}],
        )

        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()

        assert connection.scalar(sa.select(users.c.proxy_settings)) == {
            "shadowsocks": {"password": "secret"},
            "trojan": {},
        }
        assert connection.scalar(sa.select(templates.c.extra_settings)) == {"keep": True}
        assert connection.scalar(sa.select(settings.c.general)) == {"keep": True}
        updated = connection.scalar(sa.select(cores.c.config).where(cores.c.id == 1))
        assert updated["inbounds"] == [
            {"protocol": "shadowsocks", "settings": {"clients": [], "method": "chacha20-ietf-poly1305"}},
            aes,
            ss2022,
            trojan,
        ]
        assert connection.scalar(sa.select(cores.c.config).where(cores.c.id == 2)) == config
