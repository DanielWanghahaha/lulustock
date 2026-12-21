"""keep one daily quote row per symbol and trade date

Revision ID: e4b7c91a20f3
Revises: d8f1a2b34c56
Create Date: 2026-12-21 13:00:00.000000

"""
from typing import Sequence, Union

from alembic import op


revision: str = "e4b7c91a20f3"
down_revision: Union[str, None] = "d8f1a2b34c56"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 多源回退后同一天可能先后写入不同 source；保留最新抓取的一行。
    op.execute(
        """
        DELETE t1 FROM daily_quotes t1
        INNER JOIN daily_quotes t2
          ON t1.symbol = t2.symbol
         AND t1.trade_date = t2.trade_date
         AND (
              t1.fetched_at < t2.fetched_at
              OR (t1.fetched_at = t2.fetched_at AND t1.id < t2.id)
         )
        """
    )
    op.drop_constraint("uq_quote_symbol_date_source", "daily_quotes", type_="unique")
    op.create_unique_constraint(
        "uq_quote_symbol_date", "daily_quotes", ["symbol", "trade_date"]
    )


def downgrade() -> None:
    op.drop_constraint("uq_quote_symbol_date", "daily_quotes", type_="unique")
    op.create_unique_constraint(
        "uq_quote_symbol_date_source",
        "daily_quotes",
        ["symbol", "trade_date", "source"],
    )
