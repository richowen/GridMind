"""016 — Add fortnightly full-charge SOC calibration interval setting.

Revision ID: 016
Revises: 015
Create Date: 2026-12-05
"""

from alembic import op

revision = "016"
down_revision = "015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # `key` and `value` are reserved words in MariaDB — backtick-quote them in raw SQL.
    op.execute("""
        INSERT IGNORE INTO system_settings (`key`, `value`, value_type, category, description) VALUES
        ('battery_calibration_interval_days', '14', 'int', 'battery',
         'Force a full charge if SOC has not reached 99% in this many days, so the BMS re-aligns its SOC reading (0 = off)')
    """)


def downgrade() -> None:
    op.execute("DELETE FROM system_settings WHERE `key` = 'battery_calibration_interval_days'")
