"""add narrative column to analytics.incidents

Revision ID: 5e1a7c3d9b20
Revises: dbaff8178349
Create Date: 2026-12-08

Nullable with no default, so existing rows read as not yet narrated and
``make narrate`` fills them. Adding a nullable column without a default
rewrites nothing. The downgrade drops the column and every stored
narrative with it; ``make narrate`` regenerates them after an upgrade.
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "5e1a7c3d9b20"
down_revision: str | None = "dbaff8178349"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add incidents.narrative, written by narrate/run.py."""
    op.add_column(
        "incidents",
        sa.Column("narrative", sa.Text, nullable=True),
        schema="analytics",
    )


def downgrade() -> None:
    """Drop incidents.narrative."""
    op.drop_column("incidents", "narrative", schema="analytics")
