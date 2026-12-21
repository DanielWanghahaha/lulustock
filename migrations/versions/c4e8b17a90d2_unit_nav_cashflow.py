"""store unit NAV so returns ignore deposits and withdrawals

Revision ID: c4e8b17a90d2
Revises: a7c3e91b4d20
Create Date: 2026-12-21 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "c4e8b17a90d2"
down_revision: Union[str, None] = "a7c3e91b4d20"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "portfolio_snapshots",
        sa.Column("units", sa.Numeric(precision=20, scale=6), nullable=True),
    )
    op.add_column(
        "portfolio_snapshots",
        sa.Column("unit_nav", sa.Numeric(precision=20, scale=10), nullable=True),
    )
    op.add_column(
        "portfolio_snapshots",
        sa.Column("net_external_flow", sa.Numeric(precision=20, scale=6), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("portfolio_snapshots", "net_external_flow")
    op.drop_column("portfolio_snapshots", "unit_nav")
    op.drop_column("portfolio_snapshots", "units")
