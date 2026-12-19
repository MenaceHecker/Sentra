"""add evaluation_state

Revision ID: b7d41e9a2c53
Revises: 4f2c32795e56
Create Date: 2026-12-19 09:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'b7d41e9a2c53'
down_revision: Union[str, None] = '4f2c32795e56'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table('evaluation_state',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('run_id', sa.UUID(), nullable=False),
    sa.Column('generation', sa.Integer(), nullable=False),
    sa.Column('baseline_hash', sa.String(length=64), nullable=False),
    sa.Column('reference_time', sa.DateTime(timezone=True), nullable=False),
    sa.Column('ready', sa.Boolean(), nullable=False),
    sa.Column('invalidated_reason', sa.String(length=255), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint('id = 1', name='ck_evaluation_state_single_row'),
    sa.PrimaryKeyConstraint('id')
    )


def downgrade() -> None:
    op.drop_table('evaluation_state')
