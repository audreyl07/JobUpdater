"""add content_hash and notification_log

Revision ID: c9edb31dd441
Revises: 30aeab76de21
Create Date: 2026-07-22 17:10:34.865003+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c9edb31dd441'
down_revision: Union[str, Sequence[str], None] = '30aeab76de21'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

def upgrade() -> None:
    op.add_column("jobs", sa.Column("content_hash", sa.String(64), nullable=False, server_default=""))

    op.create_table(
        "notification_log",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("notification_key", sa.String(512), nullable=False, unique=True),
        sa.Column("job_id", sa.Integer(), sa.ForeignKey("jobs.id", ondelete="SET NULL"), nullable=True),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_notification_log_key", "notification_log", ["notification_key"], unique=True)


def downgrade() -> None:
    op.drop_index("ix_notification_log_key", table_name="notification_log")
    op.drop_table("notification_log")
    op.drop_column("jobs", "content_hash")
