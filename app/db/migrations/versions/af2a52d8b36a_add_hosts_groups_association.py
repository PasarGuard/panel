"""add hosts_groups_association

Lets a group list individual hosts besides (or instead of) whole inbounds. Existing groups keep
working unchanged: they still reach every host of the inbounds they list.

Revision ID: af2a52d8b36a
Revises: f3a91b62d408
Create Date: 2026-12-09 00:00:00.000000

"""

import sqlalchemy as sa
from alembic import op

from app.db.compiles_types import SqliteCompatibleBigInteger

# revision identifiers, used by Alembic.
revision = "af2a52d8b36a"
down_revision = "f3a91b62d408"
branch_labels = None
depends_on = None

INDEX_NAME = "ix_hosts_groups_association_group_id_host_id"


def upgrade() -> None:
    op.create_table(
        "hosts_groups_association",
        sa.Column("host_id", SqliteCompatibleBigInteger(), nullable=False),
        sa.Column("group_id", SqliteCompatibleBigInteger(), nullable=False),
        sa.ForeignKeyConstraint(["host_id"], ["hosts.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["group_id"], ["groups.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("host_id", "group_id"),
    )
    op.create_index(INDEX_NAME, "hosts_groups_association", ["group_id", "host_id"], unique=False)


def downgrade() -> None:
    op.drop_index(INDEX_NAME, table_name="hosts_groups_association")
    op.drop_table("hosts_groups_association")
