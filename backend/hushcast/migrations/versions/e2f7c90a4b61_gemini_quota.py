"""Persist Gemini HTTP attempts and quota waiting state.

Revision ID: e2f7c90a4b61
Revises: d7a4b19e62c0
"""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from alembic import op


revision = "e2f7c90a4b61"
down_revision = "d7a4b19e62c0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("episodes") as batch:
        batch.add_column(sa.Column("quota_ready_at", sa.DateTime(timezone=True), nullable=True))
    op.create_table(
        "gemini_quota_attempts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("episode_id", sa.Integer(), nullable=True),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("attempted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("estimated_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("actual_tokens", sa.Integer(), nullable=True),
        sa.Column("status_code", sa.Integer(), nullable=True),
        sa.Column("outcome", sa.String(40), nullable=True),
        sa.Column("legacy_llm_call_id", sa.Integer(), nullable=True, unique=True),
    )
    op.create_index("ix_gemini_quota_attempts_attempted_at", "gemini_quota_attempts", ["attempted_at"])
    op.create_table(
        "gemini_quota_hold",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("not_before", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reason", sa.String(40), nullable=False),
    )

    # Older whole-episode calls were logged only after the response. Seed the
    # local ledger from their metadata so deployment does not reset today's
    # allowance. The attempt time is reconstructed from elapsed duration.
    bind = op.get_bind()
    rows = bind.execute(sa.text("""
        SELECT id, episode_id, model, created_at, elapsed_s, status_code,
               prompt_tokens, completion_tokens, events_json, request_json
        FROM llm_calls
        WHERE url LIKE 'https://generativelanguage.googleapis.com/%'
    """)).mappings()
    for row in rows:
        try:
            events = json.loads(row["events_json"] or "[]")
            if not any("stage: whole_episode_detection" in str(item) for item in events):
                continue
            raw_time = row["created_at"]
            completed = raw_time if isinstance(raw_time, datetime) else datetime.fromisoformat(raw_time)
            if completed.tzinfo is None:
                completed = completed.replace(tzinfo=UTC)
            attempted = completed - timedelta(seconds=max(0.0, float(row["elapsed_s"] or 0)))
        except (TypeError, ValueError):
            continue
        usage = (row["prompt_tokens"] or 0) + (row["completion_tokens"] or 0)
        bind.execute(sa.text("""
            INSERT INTO gemini_quota_attempts
              (episode_id, model, attempted_at, estimated_tokens, actual_tokens,
               status_code, outcome, legacy_llm_call_id)
            VALUES (:episode_id, :model, :attempted_at, :estimated_tokens, :actual_tokens,
                    :status_code, 'historical', :legacy_llm_call_id)
        """), {
            "episode_id": row["episode_id"], "model": row["model"],
            "attempted_at": attempted.replace(tzinfo=None),
            "estimated_tokens": len(row["request_json"] or "") // 4 + 8192,
            "actual_tokens": usage if usage else None,
            "status_code": row["status_code"], "legacy_llm_call_id": row["id"],
        })


def downgrade() -> None:
    op.drop_table("gemini_quota_hold")
    op.drop_index("ix_gemini_quota_attempts_attempted_at", table_name="gemini_quota_attempts")
    op.drop_table("gemini_quota_attempts")
    with op.batch_alter_table("episodes") as batch:
        batch.drop_column("quota_ready_at")
