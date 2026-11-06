"""start newly registered customer IDs at 50001"""
from alembic import op


revision = '0012_customer_ids_from_50001'
down_revision = '0011_registration_bonus'
branch_labels = None
depends_on = None


def upgrade():
    # Keep current customer rows and their foreign-key references intact. PostgreSQL
    # will issue 50001 next unless a larger customer ID already exists.
    if op.get_bind().dialect.name == 'postgresql':
        op.execute("""
            SELECT setval(
                pg_get_serial_sequence('customers', 'id'),
                GREATEST(50000, COALESCE((SELECT MAX(id) FROM customers), 0)),
                true
            )
        """)


def downgrade():
    # Deliberately retain the sequence position: lowering it can create ID collisions.
    pass
