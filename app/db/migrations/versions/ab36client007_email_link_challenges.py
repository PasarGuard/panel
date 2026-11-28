"""Bind verified email challenges to the already authenticated Plan B account."""

import sqlalchemy as sa
from alembic import op

revision = "ab36client007"
down_revision = "ab36client006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("client_email_challenges") as batch:
        batch.add_column(sa.Column("link_account_id", sa.String(length=36), nullable=True))
        batch.create_foreign_key(
            "fk_client_email_challenges_link_account",
            "client_accounts",
            ["link_account_id"],
            ["id"],
            ondelete="CASCADE",
        )


def downgrade() -> None:
    with op.batch_alter_table("client_email_challenges") as batch:
        batch.drop_constraint("fk_client_email_challenges_link_account", type_="foreignkey")
        batch.drop_column("link_account_id")
