"""022 — The Met Office county setting takes several names.

Revision ID: 022
Revises: 020
Create Date: 2027-01-02
"""

from alembic import op

revision = "022"
down_revision = "020"
branch_labels = None
depends_on = None


def _describe(text: str) -> None:
    op.execute(f"UPDATE system_settings SET description = '{text}' WHERE `key` = 'risk_met_office_area'")


def upgrade() -> None:
    _describe("Counties or councils within the region, spelled as in Met Office warnings and separated by commas "
              "(optional, blank = whole region)")


def downgrade() -> None:
    _describe("County or council within the region, spelled as in Met Office warnings (optional, blank = whole region)")
