"""020 — Backup reserve, storm and power cut warnings, and power cut response settings.

Every feature here is off until it is switched on in Settings, so upgrading changes nothing.

Revision ID: 020
Revises: 019
Create Date: 2027-01-01
"""

from alembic import op

revision = "020"
down_revision = "019"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # `key` and `value` are reserved words in MariaDB — backtick-quote them in raw SQL.
    op.execute("""
        INSERT IGNORE INTO system_settings (`key`, `value`, value_type, category, description) VALUES
        ('backup_reserve_enabled', 'false', 'bool', 'backup',
         'Hold a battery reserve for power cuts (sets the inverter''s on-grid minimum)'),
        ('backup_reserve_percent', '15', 'float', 'backup', 'Never go below this (battery %)'),
        ('backup_reserve_hours', '3', 'float', 'backup',
         'Aim to hold this many hours of usual use, dipping towards the level above only when prices make it worthwhile (0 = off)'),
        ('backup_reserve_risk_percent', '50', 'float', 'backup', 'Never go below this while a power cut is more likely (battery %)'),
        ('risk_warnings_enabled', 'false', 'bool', 'backup', 'Check for storm warnings and planned power cuts'),
        ('risk_lead_hours', '12', 'float', 'backup', 'Start raising the reserve this many hours before a warning begins'),
        ('risk_met_office_region', '', 'string', 'backup', 'Met Office region'),
        ('risk_met_office_area', '', 'string', 'backup',
         'County or council within the region, spelled as in Met Office warnings (optional, blank = whole region)'),
        ('risk_met_office_min_level', 'yellow', 'string', 'backup', 'Lowest Met Office warning level to act on'),
        ('risk_met_office_hazards', 'wind,snow,thunderstorm,lightning', 'string', 'backup',
         'Met Office warning types to act on'),
        ('risk_power_cut_postcode', '', 'string', 'backup',
         'Full postcode, for planned and nearby power cuts (National Grid area only; never sent anywhere)'),
        ('outage_response_enabled', 'false', 'bool', 'backup',
         'During a power cut, turn off immersions and the devices below, and leave the inverter alone'),
        ('outage_shed_entities', '', 'string', 'backup',
         'Other devices to turn off in a power cut (climate.… or switch.… entities, separated by commas)'),
        ('ha_entity_min_soc_on_grid', 'number.foxinverter_min_soc_on_grid', 'string', 'ha_entities',
         'Inverter minimum battery % while on grid (set by the backup reserve)'),
        ('ha_entity_min_soc_off_grid', 'number.foxinverter_min_soc', 'string', 'ha_entities',
         'Inverter minimum battery % during a power cut (read only)'),
        ('ha_entity_inverter_state', 'sensor.foxinverter_inverter_state', 'string', 'ha_entities',
         'Inverter state, used to tell when the grid is down')
    """)


def downgrade() -> None:
    op.execute("""
        DELETE FROM system_settings WHERE category = 'backup' OR `key` IN (
            'ha_entity_min_soc_on_grid', 'ha_entity_min_soc_off_grid', 'ha_entity_inverter_state')
    """)
