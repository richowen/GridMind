"""015 — Switchable Octopus tariffs (Agile / Go) and the new Kraken API base URL.

Replaces the single octopus_product / octopus_tariff pair with:
  - octopus_tariff_type    'go' or 'agile' — the one setting to change when switching
  - octopus_agile_product  Agile product code (carried over from octopus_product if it was Agile)
  - octopus_go_product     Go product code
  - octopus_region         DNO region letter (carried over from the old tariff code suffix)
  - octopus_api_base       API base URL (now https://api.oegb-kraken.energy/v1)

The tariff code is derived in code as E-1R-{product}-{region}.

Revision ID: 015
Revises: 014
Create Date: 2026-12-04
"""
from alembic import op

revision = "015"
down_revision = "014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # `key` and `value` are reserved words in MariaDB — backtick-quoted.
    # INSERT IGNORE keeps any value already present, so carry-over rows go first
    # and the plain defaults only fill gaps.

    # Carry over the existing Agile product code and region before the old keys go.
    op.execute("""
        INSERT IGNORE INTO system_settings (`key`, `value`, value_type, category, description)
        SELECT 'octopus_agile_product', `value`, 'string', 'octopus', 'Agile product code (used when tariff type = agile)'
        FROM system_settings WHERE `key` = 'octopus_product' AND `value` LIKE 'AGILE-%'
    """)
    op.execute("""
        INSERT IGNORE INTO system_settings (`key`, `value`, value_type, category, description)
        SELECT 'octopus_region', UPPER(SUBSTRING_INDEX(`value`, '-', -1)), 'string', 'octopus',
               'DNO region letter (last letter of your tariff code, e.g. E)'
        FROM system_settings
        WHERE `key` = 'octopus_tariff' AND CHAR_LENGTH(SUBSTRING_INDEX(`value`, '-', -1)) = 1
    """)

    op.execute("""
        INSERT IGNORE INTO system_settings (`key`, `value`, value_type, category, description) VALUES
        ('octopus_tariff_type', 'go', 'string', 'octopus', 'Active tariff (go or agile)'),
        ('octopus_go_product', 'GO-VAR-22-10-14', 'string', 'octopus', 'Go product code (used when tariff type = go)'),
        ('octopus_agile_product', 'AGILE-24-10-01', 'string', 'octopus', 'Agile product code (used when tariff type = agile)'),
        ('octopus_region', 'E', 'string', 'octopus', 'DNO region letter (last letter of your tariff code, e.g. E)'),
        ('octopus_api_base', 'https://api.oegb-kraken.energy/v1', 'string', 'octopus', 'Octopus API base URL')
    """)

    op.execute("""
        DELETE FROM system_settings WHERE `key` IN ('octopus_product', 'octopus_tariff')
    """)


def downgrade() -> None:
    # Rebuild the old explicit codes from whichever tariff is active.
    op.execute("""
        INSERT IGNORE INTO system_settings (`key`, `value`, value_type, category, description)
        SELECT 'octopus_product', p.`value`, 'string', 'octopus', 'Octopus product code'
        FROM system_settings t
        JOIN system_settings p
          ON p.`key` = IF(LOWER(t.`value`) = 'agile', 'octopus_agile_product', 'octopus_go_product')
        WHERE t.`key` = 'octopus_tariff_type'
    """)
    op.execute("""
        INSERT IGNORE INTO system_settings (`key`, `value`, value_type, category, description)
        SELECT 'octopus_tariff', CONCAT('E-1R-', p.`value`, '-', r.`value`), 'string', 'octopus', 'Octopus tariff code'
        FROM system_settings p
        JOIN system_settings r ON r.`key` = 'octopus_region'
        WHERE p.`key` = 'octopus_product'
    """)
    op.execute("""
        INSERT IGNORE INTO system_settings (`key`, `value`, value_type, category, description) VALUES
        ('octopus_product', 'AGILE-24-10-01', 'string', 'octopus', 'Octopus product code'),
        ('octopus_tariff', 'E-1R-AGILE-24-10-01-E', 'string', 'octopus', 'Octopus tariff code')
    """)
    op.execute("""
        DELETE FROM system_settings WHERE `key` IN (
            'octopus_tariff_type', 'octopus_go_product', 'octopus_agile_product',
            'octopus_region', 'octopus_api_base'
        )
    """)
