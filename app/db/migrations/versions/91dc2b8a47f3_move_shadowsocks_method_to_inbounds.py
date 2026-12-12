"""Move classic Shadowsocks methods to inbounds.

Revision ID: 91dc2b8a47f3
Revises: f3a91b62d408
"""

import sqlalchemy as sa
from alembic import op

revision = "91dc2b8a47f3"
down_revision = "f3a91b62d408"
branch_labels = None
depends_on = None

DEFAULT_METHOD = "chacha20-ietf-poly1305"


def _remove_key(config, key, section=None):
    if not isinstance(config, dict):
        return False

    settings = config.get(section) if section else config
    if not isinstance(settings, dict) or key not in settings:
        return False

    del settings[key]
    return True


def _backfill_inbounds(config):
    if not isinstance(config, dict):
        return False

    changed = False
    for inbound in config.get("inbounds") or []:
        if not isinstance(inbound, dict) or inbound.get("protocol") != "shadowsocks":
            continue
        settings = inbound.get("settings")
        if settings is None:
            settings = inbound["settings"] = {}
        if isinstance(settings, dict) and settings.get("method") in (None, ""):
            settings["method"] = DEFAULT_METHOD
            changed = True
    return changed


def _rewrite_json(connection, table_name, column_name, transform, *filters):
    table = sa.table(table_name, sa.column("id", sa.Integer), sa.column(column_name, sa.JSON))
    column = table.c[column_name]
    query = sa.select(table.c.id, column).where(*filters).order_by(table.c.id).limit(1000)
    last_id = None
    while True:
        batch = connection.execute(query if last_id is None else query.where(table.c.id > last_id)).all()
        if not batch:
            break

        updates = [{"row_id": row_id, "new_json": config} for row_id, config in batch if transform(config)]
        if updates:
            connection.execute(
                table.update().where(table.c.id == sa.bindparam("row_id")).values({column: sa.bindparam("new_json")}),
                updates,
            )
        last_id = batch[-1][0]


def upgrade() -> None:
    connection = op.get_bind()
    _rewrite_json(
        connection, "core_configs", "config", _backfill_inbounds, sa.cast(sa.column("type"), sa.String) == "xray"
    )
    _rewrite_json(connection, "users", "proxy_settings", lambda config: _remove_key(config, "method", "shadowsocks"))
    _rewrite_json(connection, "user_templates", "extra_settings", lambda config: _remove_key(config, "method"))
    _rewrite_json(connection, "settings", "general", lambda config: _remove_key(config, "default_method"))


def downgrade() -> None:
    # Former per-user methods cannot be reconstructed from their current inbounds.
    pass
