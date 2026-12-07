"""Add per-podcast title exclusion phrases."""
import sqlalchemy as sa
from alembic import op

revision = "c8e731a290df"
down_revision = "b4c905d123ab"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("feeds", sa.Column("excluded_title_phrases", sa.Text(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("feeds") as batch_op:
        batch_op.drop_column("excluded_title_phrases")
