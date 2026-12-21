"""Persist user reference image attachments."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0003_task_attachments"
down_revision = "0002_task_max_steps"
branch_labels = None
depends_on = None


def upgrade() -> None:
    json_type = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
    op.add_column("tasks", sa.Column("attachments", json_type, nullable=False, server_default="[]"))
    op.add_column("task_steps", sa.Column("attachments", json_type, nullable=False, server_default="[]"))


def downgrade() -> None:
    op.drop_column("task_steps", "attachments")
    op.drop_column("tasks", "attachments")
