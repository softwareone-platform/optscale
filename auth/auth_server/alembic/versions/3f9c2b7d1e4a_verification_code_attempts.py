# pylint: disable=C0103
"""verification code attempts

Revision ID: 3f9c2b7d1e4a
Revises: 88f7bebcdcb9
Create Date: 2026-12-19 12:00:00.000000

"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = '3f9c2b7d1e4a'
down_revision = '88f7bebcdcb9'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('verification_code', sa.Column(
        'attempts', sa.Integer(), nullable=False, server_default='0'))


def downgrade():
    op.drop_column('verification_code', 'attempts')
