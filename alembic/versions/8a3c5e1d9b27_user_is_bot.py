"""users.is_bot: demo accounts created by scripts/seed_bots.py

Revision ID: 8a3c5e1d9b27
Revises: 141bb0450715
Create Date: 2026-12-02 12:00:00.000000
"""
import sqlalchemy as sa
from alembic import op

revision = '8a3c5e1d9b27'
down_revision = '141bb0450715'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('users', sa.Column('is_bot', sa.Boolean(), server_default=sa.false(), nullable=False))


def downgrade() -> None:
    op.drop_column('users', 'is_bot')
