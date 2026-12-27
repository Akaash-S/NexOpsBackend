"""add_missing_init_db_columns

Revision ID: cff36326d9c5
Revises: h1a2b3c4d5e6
Create Date: 2026-12-27 19:54:37.921798

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'cff36326d9c5'
down_revision: Union[str, Sequence[str], None] = 'h1a2b3c4d5e6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add missing init_db() columns idempotently."""
    op.execute("ALTER TABLE repos ADD COLUMN IF NOT EXISTS status VARCHAR DEFAULT 'active';")
    op.execute("UPDATE repos SET status = 'active' WHERE status IS NULL;")
    op.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS email_verified BOOLEAN DEFAULT FALSE;")
    op.execute("ALTER TABLE incidents ADD COLUMN IF NOT EXISTS affected_users INTEGER DEFAULT 0;")


def downgrade() -> None:
    """No-op: production may already have these columns from init_db()."""
    pass
