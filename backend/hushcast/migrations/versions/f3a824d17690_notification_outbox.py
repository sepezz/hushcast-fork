"""Persist notification incidents and deliveries.

Revision ID: f3a824d17690
Revises: a918c7240f2b
"""
from alembic import op
import sqlalchemy as sa

revision = "f3a824d17690"
down_revision = "a918c7240f2b"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "notification_incidents",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("incident_type", sa.String(40), nullable=False),
        sa.Column("incident_key", sa.String(200), nullable=False, unique=True),
        sa.Column("status", sa.String(12), nullable=False),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("occurrence_count", sa.Integer(), nullable=False),
        sa.Column("last_sent_at", sa.DateTime(timezone=True)),
        sa.Column("resolved_at", sa.DateTime(timezone=True)),
        sa.Column("safe_reason_code", sa.String(60), nullable=False),
    )
    op.create_table(
        "notification_deliveries",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("incident_id", sa.Integer(), sa.ForeignKey("notification_incidents.id", ondelete="CASCADE"), nullable=False),
        sa.Column("destination_type", sa.String(20), nullable=False),
        sa.Column("event_type", sa.String(40), nullable=False),
        sa.Column("subject", sa.String(250), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("state", sa.String(12), nullable=False),
        sa.Column("attempt_count", sa.Integer(), nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_attempt_at", sa.DateTime(timezone=True)),
        sa.Column("sent_at", sa.DateTime(timezone=True)),
        sa.Column("sanitized_failure_code", sa.String(60)),
    )
    op.create_index("ix_notification_deliveries_incident_id", "notification_deliveries", ["incident_id"])


def downgrade() -> None:
    op.drop_index("ix_notification_deliveries_incident_id", table_name="notification_deliveries")
    op.drop_table("notification_deliveries")
    op.drop_table("notification_incidents")
