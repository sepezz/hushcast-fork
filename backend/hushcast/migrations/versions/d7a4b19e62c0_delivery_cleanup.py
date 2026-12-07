"""Track complete delivery and delivery-based purge timestamps.

Revision ID: d7a4b19e62c0
Revises: c8e04a7d91b2
"""
from alembic import op
import sqlalchemy as sa


revision = "d7a4b19e62c0"
down_revision = "c8e04a7d91b2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("episodes") as batch:
        batch.add_column(sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("delivery_purged_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("episodes") as batch:
        batch.drop_column("delivery_purged_at")
        batch.drop_column("delivered_at")
