"""017 — Force Charge hold rule: separate start threshold.

Revision ID: 017
Revises: 016
Create Date: 2026-12-05
"""

from alembic import op

revision = "017"
down_revision = "016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # `key` and `value` are reserved words in MariaDB — backtick-quote them in raw SQL.
    op.execute("""
        INSERT IGNORE INTO system_settings (`key`, `value`, value_type, category, description) VALUES
        ('force_charge_entry_kw', '1.5', 'float', 'optimization',
         'Planned charge (kW) needed to START Force Charge. Once running it stays on down to force_charge_threshold_kw')
    """)
    op.execute("""
        UPDATE system_settings
        SET description = 'Planned charge (kW) below which a running Force Charge stops (see force_charge_entry_kw to start)'
        WHERE `key` = 'force_charge_threshold_kw'
    """)


def downgrade() -> None:
    op.execute("DELETE FROM system_settings WHERE `key` = 'force_charge_entry_kw'")
    op.execute("""
        UPDATE system_settings
        SET description = 'Minimum LP charge power (kW) in period 0 to trigger Force Charge or Force Discharge mode'
        WHERE `key` = 'force_charge_threshold_kw'
    """)
