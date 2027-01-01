"""021 — Choose where the solar forecast comes from, and describe the panels for Open-Meteo.

Revision ID: 021
Revises: 019
Create Date: 2027-01-01
"""

from alembic import op

revision = "021"
down_revision = "019"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # `key` and `value` are reserved words in MariaDB — backtick-quote them in raw SQL.
    op.execute("""
        INSERT IGNORE INTO system_settings (`key`, `value`, value_type, category, description) VALUES
        ('solar_forecast_source', 'open_meteo', 'string', 'solar',
         'Where the solar forecast comes from. Solcast is also the backup when Open-Meteo is unavailable'),
        ('solar_panel_kwp', '10.6', 'float', 'solar', 'Solar panel size (kWp)'),
        ('solar_panel_tilt', '10', 'float', 'solar', 'Panel tilt (degrees, 0 = flat)'),
        ('solar_panel_direction', '210', 'float', 'solar', 'Compass direction the panels face (degrees, 180 = south)')
    """)


def downgrade() -> None:
    op.execute("DELETE FROM system_settings WHERE category = 'solar'")
