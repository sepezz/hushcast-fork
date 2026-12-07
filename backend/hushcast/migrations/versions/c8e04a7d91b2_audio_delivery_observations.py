"""Add temporary token-free processed-audio delivery observations.

Revision ID: c8e04a7d91b2
Revises: b69b210f8341
"""
from alembic import op
import sqlalchemy as sa


revision = "c8e04a7d91b2"
down_revision = "b69b210f8341"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "audio_delivery_observations",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("episode_id", sa.Integer(), sa.ForeignKey("episodes.id", ondelete="CASCADE"), nullable=False),
        sa.Column("request_id", sa.String(32), nullable=False, unique=True),
        sa.Column("method", sa.String(8), nullable=False),
        sa.Column("range_start", sa.Integer(), nullable=True),
        sa.Column("range_end", sa.Integer(), nullable=True),
        sa.Column("range_spans_json", sa.Text(), nullable=True),
        sa.Column("file_size", sa.Integer(), nullable=False),
        sa.Column("response_status", sa.Integer(), nullable=True),
        sa.Column("bytes_sent", sa.Integer(), nullable=False),
        sa.Column("response_completed", sa.Boolean(), nullable=False),
        sa.Column("disconnect_observed", sa.Boolean(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_audio_delivery_observations_episode_id", "audio_delivery_observations", ["episode_id"])


def downgrade() -> None:
    op.drop_index("ix_audio_delivery_observations_episode_id", table_name="audio_delivery_observations")
    op.drop_table("audio_delivery_observations")
