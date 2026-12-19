"""Persist per-task step limits."""

from alembic import op
import sqlalchemy as sa

revision = "0002_task_max_steps"
down_revision = "0001_initial_schema"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("tasks", sa.Column("max_steps", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("tasks", "max_steps")
