"""cache Eastmoney industry classification on securities

Revision ID: d8f1a2b34c56
Revises: c4e8b17a90d2
Create Date: 2026-12-21 12:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql


revision: str = "d8f1a2b34c56"
down_revision: Union[str, None] = "c4e8b17a90d2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("securities", sa.Column("industry_name", sa.String(length=32), nullable=True))
    op.add_column("securities", sa.Column("industry_em2016", sa.String(length=80), nullable=True))
    op.add_column("securities", sa.Column("industry_csrc", sa.String(length=80), nullable=True))
    op.add_column("securities", sa.Column("industry_source", sa.String(length=32), nullable=True))
    op.add_column(
        "securities",
        sa.Column("industry_updated_at", mysql.DATETIME(fsp=6), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("securities", "industry_updated_at")
    op.drop_column("securities", "industry_source")
    op.drop_column("securities", "industry_csrc")
    op.drop_column("securities", "industry_em2016")
    op.drop_column("securities", "industry_name")
