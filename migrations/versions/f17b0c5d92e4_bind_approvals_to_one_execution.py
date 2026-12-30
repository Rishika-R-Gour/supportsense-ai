"""bind approvals to exact arguments and a single execution

Revision ID: f17b0c5d92e4
Revises: e83654c19f2a
Create Date: 2026-12-30 09:00:00
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "f17b0c5d92e4"
down_revision: Union[str, Sequence[str], None] = "e83654c19f2a"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("approvals") as batch_op:
        batch_op.add_column(sa.Column("arguments_hash", sa.String(length=64), nullable=True))
        batch_op.add_column(
            sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True)
        )


def downgrade() -> None:
    with op.batch_alter_table("approvals") as batch_op:
        batch_op.drop_column("consumed_at")
        batch_op.drop_column("arguments_hash")
