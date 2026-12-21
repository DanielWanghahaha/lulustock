"""store qfq closes and watchlist alert basis date

Revision ID: a7c3e91b4d20
Revises: 74acbe9512ef
Create Date: 2026-12-21 11:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "a7c3e91b4d20"
down_revision: Union[str, None] = "74acbe9512ef"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("daily_quotes", sa.Column("adj_close", sa.Numeric(precision=20, scale=6), nullable=True))
    op.add_column("daily_quotes", sa.Column("adj_factor", sa.Numeric(precision=20, scale=10), nullable=True))
    op.add_column("watchlist", sa.Column("alert_set_date", sa.Date(), nullable=True))
    op.execute(sa.text("UPDATE watchlist SET alert_set_date = DATE(added_at) WHERE alert_set_date IS NULL"))


def downgrade() -> None:
    op.drop_column("watchlist", "alert_set_date")
    op.drop_column("daily_quotes", "adj_factor")
    op.drop_column("daily_quotes", "adj_close")
