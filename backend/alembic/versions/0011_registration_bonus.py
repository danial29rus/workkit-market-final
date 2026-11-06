"""mark one-time registration bonuses"""
from alembic import op
import sqlalchemy as sa


revision = '0011_registration_bonus'
down_revision = '0010_support_tickets'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('customers') as batch:
        batch.add_column(sa.Column('registration_bonus_awarded', sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade():
    with op.batch_alter_table('customers') as batch:
        batch.drop_column('registration_bonus_awarded')
