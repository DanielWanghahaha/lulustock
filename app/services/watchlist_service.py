"""观察池：添加/移除/列表。"""
from datetime import date
from decimal import Decimal, InvalidOperation

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.price_adjust import convert_threshold
from app.services.portfolio_service import normalize_symbol
from app.services.quotes_service import load_price_bars_map
from app.storage.models import DailyQuote, WatchlistItem


async def list_watchlist(session: AsyncSession, user_id: int) -> list[WatchlistItem]:
    result = await session.execute(
        select(WatchlistItem).where(WatchlistItem.user_id == user_id).order_by(WatchlistItem.added_at)
    )
    return list(result.scalars().all())


async def add_watch(session: AsyncSession, user_id: int, raw_symbol: str, note: str | None = None,
                    high: Decimal | None = None, low: Decimal | None = None) -> tuple[WatchlistItem | None, str | None]:
    symbol = normalize_symbol(raw_symbol)
    if symbol is None:
        return None, f"股票代码无效：{raw_symbol}"
    existing = (
        await session.execute(
            select(WatchlistItem).where(WatchlistItem.user_id == user_id, WatchlistItem.symbol == symbol)
        )
    ).scalar_one_or_none()
    if existing is not None:
        return None, f"{symbol} 已在观察池中"
    latest = (
        await session.execute(
            select(DailyQuote.trade_date)
            .where(DailyQuote.symbol == symbol)
            .order_by(DailyQuote.trade_date.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    item = WatchlistItem(
        user_id=user_id,
        symbol=symbol,
        note=note,
        price_alert_high=high,
        price_alert_low=low,
        alert_set_date=latest or date.today(),
    )
    session.add(item)
    await session.flush()
    return item, None


async def remove_watch(session: AsyncSession, user_id: int, raw_symbol: str) -> tuple[bool, str | None]:
    symbol = normalize_symbol(raw_symbol)
    if symbol is None:
        return False, f"股票代码无效：{raw_symbol}"
    result = await session.execute(
        delete(WatchlistItem).where(WatchlistItem.user_id == user_id, WatchlistItem.symbol == symbol)
    )
    if result.rowcount == 0:
        return False, f"{symbol} 不在观察池中"
    return True, None


def alert_basis_date(item: WatchlistItem) -> date | None:
    if item.alert_set_date is not None:
        return item.alert_set_date
    if item.added_at is not None:
        return item.added_at.date()
    return None


async def effective_alert_levels(
    session: AsyncSession, items: list[WatchlistItem]
) -> dict[int, tuple[Decimal | None, Decimal | None]]:
    """返回观察项在当前股本口径下的等效上下限。"""
    bars_map = await load_price_bars_map(session, [it.symbol for it in items])
    result: dict[int, tuple[Decimal | None, Decimal | None]] = {}
    for it in items:
        bars = bars_map.get(it.symbol) or []
        set_date = alert_basis_date(it)
        result[it.id] = (
            convert_threshold(it.price_alert_high, bars, set_date),
            convert_threshold(it.price_alert_low, bars, set_date),
        )
    return result


def parse_alerts(text: str) -> tuple[Decimal | None, Decimal | None, str | None]:
    """从描述解析 上限X 下限Y；返回 (high, low, error)。"""
    high = low = None
    words = text.split()
    cleaned: list[str] = []
    i = 0
    while i < len(words):
        w = words[i]
        try:
            if w.startswith("上限"):
                high = Decimal(w[2:])
            elif w.startswith("下限"):
                low = Decimal(w[2:])
            else:
                cleaned.append(w)
        except (InvalidOperation, IndexError):
            return None, None, f"价格阈值无效：{w}"
        i += 1
    return high, low, None
