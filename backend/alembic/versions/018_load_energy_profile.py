"""018 — Record the inverter's daily load-energy counter for the time-of-day load profile.

Revision ID: 018
Revises: 017
Create Date: 2026-12-05
"""

import sqlalchemy as sa
from alembic import op

revision = "018"
down_revision = "017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("system_states", sa.Column("load_energy_today_kwh", sa.Float(), nullable=True))
    # `key` and `value` are reserved words in MariaDB — backtick-quote them in raw SQL.
    op.execute("""
        INSERT IGNORE INTO system_settings (`key`, `value`, value_type, category, description) VALUES
        ('ha_entity_load_energy_today', 'sensor.foxinverter_load_energy_today', 'string', 'ha_entities',
         'House load energy so far today (kWh, resets at midnight) — builds the time-of-day load profile')
    """)
    op.execute("""
        UPDATE system_settings
        SET description = 'House load (kW) the optimizer assumes for half-hours without at least 3 days of recorded history'
        WHERE `key` = 'assumed_load_kw'
    """)


def downgrade() -> None:
    op.execute("DELETE FROM system_settings WHERE `key` = 'ha_entity_load_energy_today'")
    op.execute("""
        UPDATE system_settings
        SET description = 'Assumed constant household load for optimizer (kW)'
        WHERE `key` = 'assumed_load_kw'
    """)
    op.drop_column("system_states", "load_energy_today_kwh")
