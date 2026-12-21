"""行情统计上下文：为研究提供 52 周高低、涨跌幅、均线等确定性数据。"""
from datetime import date, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.price_adjust import compute_price_stats
from app.providers.quotes import fetch_closes_with_retry
from app.services.quotes_service import PROVIDER, load_price_bars, upsert_daily_quotes


async def gather_price_context(session: AsyncSession, symbol: str, days: int = 420) -> dict[str, Any]:
    """拉取约 250 个交易日收盘并计算统计；返回空 dict 表示无数据。"""
    end = date.today()
    begin = end - timedelta(days=days)
    try:
        quotes = await fetch_closes_with_retry(PROVIDER, symbol, begin, end)
    except RuntimeError:
        quotes = []
    if quotes:
        await upsert_daily_quotes(session, quotes)
    bars = await load_price_bars(session, symbol, limit=250)
    if not bars:
        return {}
    return compute_price_stats(bars, symbol=symbol)


async def financial_context(symbol: str) -> dict[str, Any] | None:
    """估值快照 + 报告期财务指标（东财公开 F10，未核验）。失败返回 None。"""
    from app.providers.fundamentals import fetch_financial_summary, fetch_valuation_snapshot

    try:
        val = await fetch_valuation_snapshot(symbol)
        periods = await fetch_financial_summary(symbol)
        if not val and not periods:
            return None
        return {"valuation_snapshot": val, "report_periods": periods}
    except Exception:  # noqa: BLE001
        return None
