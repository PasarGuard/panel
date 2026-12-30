"""Expand storage for TLS certificate pins."""

import sqlalchemy as sa
from alembic import op

revision = "fe2a935ee902"
down_revision = "f3a91b62d408"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("hosts") as batch_op:
        batch_op.alter_column(
            "pinned_peer_cert_sha256",
            existing_type=sa.String(length=128),
            type_=sa.Text(),
            existing_nullable=True,
        )


def downgrade() -> None:
    hosts = sa.table("hosts", sa.column("pinned_peer_cert_sha256"))
    oversized = sa.select(hosts.c.pinned_peer_cert_sha256).where(
        sa.func.length(hosts.c.pinned_peer_cert_sha256) > 128
    )
    if op.get_bind().execute(oversized.limit(1)).first() is not None:
        raise RuntimeError("Cannot downgrade while hosts contain TLS pins longer than 128 characters")

    with op.batch_alter_table("hosts") as batch_op:
        batch_op.alter_column(
            "pinned_peer_cert_sha256",
            existing_type=sa.Text(),
            type_=sa.String(length=128),
            existing_nullable=True,
        )
