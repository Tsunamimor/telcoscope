"""unique index on anomalies ts cell_id kpi_name method

Revision ID: dbaff8178349
Revises: 0315aeacb3e5
Create Date: 2026-12-01

Fails if the table already holds duplicates (from running detect twice
before this index existed). Deleting rows is left to the operator:
``TRUNCATE analytics.anomalies``, upgrade, then ``make detect``.
"""
from __future__ import annotations

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "dbaff8178349"
down_revision: str | None = "0315aeacb3e5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create the unique index that detect's upsert conflicts on."""
    op.create_index(
        "uq_anomalies_ts_cell_kpi_method",
        "anomalies",
        ["ts", "cell_id", "kpi_name", "method"],
        unique=True,
        schema="analytics",
    )


def downgrade() -> None:
    """Drop the unique index."""
    op.drop_index(
        "uq_anomalies_ts_cell_kpi_method",
        table_name="anomalies",
        schema="analytics",
    )
