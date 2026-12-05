"""015 — Add battery wear cost setting for the optimizer.

Revision ID: 015
Revises: 014
Create Date: 2026-12-05
"""

from alembic import op

revision = "015"
down_revision = "014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # `key` and `value` are reserved words in MariaDB — backtick-quote them in raw SQL.
    op.execute("""
        INSERT IGNORE INTO system_settings (`key`, `value`, value_type, category, description) VALUES
        ('battery_wear_cost_pence', '2.0', 'float', 'battery',
         'Battery degradation cost per kWh discharged (p). The optimizer only cycles the battery when the saving beats this')
    """)


def downgrade() -> None:
    op.execute("DELETE FROM system_settings WHERE `key` = 'battery_wear_cost_pence'")
