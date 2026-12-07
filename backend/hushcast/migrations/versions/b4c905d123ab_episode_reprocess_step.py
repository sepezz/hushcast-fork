"""Persist explicit audio-only reprocessing across retries and restarts."""
import sqlalchemy as sa
from alembic import op

revision = "b4c905d123ab"
down_revision = "f3a824d17690"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("episodes", sa.Column("reprocess_from_step", sa.String(20), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("episodes") as batch_op:
        batch_op.drop_column("reprocess_from_step")
