"""行情更新与快照：更新日线、交易日历、组合净值快照。"""
import asyncio
import logging
from datetime import date, datetime, timedelta
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.ledger import EntryRow, compute_cash
from app.domain.price_adjust import PriceBar, bars_from_rows
from app.domain.quote_freshness import QuoteMark, classify_quote, usable_closes
from app.providers.quotes import fetch_closes_with_retry, get_default_provider
from app.services.performance_service import rebuild_unit_nav
from app.storage.db import Session
from app.storage.models import (
    DailyQuote,
    LedgerEntry,
    Portfolio,
    PortfolioSnapshot,
    Position,
    TradingCalendar,
    WatchlistItem,
)

log = logging.getLogger(__name__)
PROVIDER = get_default_provider()
HISTORY_DAYS = 900  # 覆盖约 640 根日 K，保证复权因子能回写已存历史


async def _all_symbols(session: AsyncSession) -> list[str]:
    pos_syms = set(
        (await session.execute(select(Position.symbol).distinct())).scalars().all()
    )
    watch_syms = set(
        (await session.execute(select(WatchlistItem.symbol).distinct())).scalars().all()
    )
    return sorted(pos_syms | watch_syms)


def _dec(value: float | None) -> Decimal | None:
    if value is None:
        return None
    return Decimal(str(value))


async def upsert_daily_quotes(session: AsyncSession, quotes: list) -> set[date]:
    """写入未复权收盘，并同步前复权价。除权后必须回写历史 adj_close。"""
    trading_dates: set[date] = set()
    for q in quotes:
        stmt = mysql_insert(DailyQuote).values(
            symbol=q.symbol,
            trade_date=q.trade_date,
            close=Decimal(str(q.close)),
            adj_close=_dec(q.adj_close),
            adj_factor=_dec(q.adj_factor),
            currency="CNY",
            source=q.source,
            quality=q.quality or "ok",
            source_url=q.source_url,
            fetched_at=q.fetched_at,
        )
        updates = {
            "close": stmt.inserted.close,
            "source": stmt.inserted.source,
            "source_url": stmt.inserted.source_url,
            "fetched_at": stmt.inserted.fetched_at,
            "quality": stmt.inserted.quality,
        }
        # 新浪/搜狐/Tushare 免费档没有前复权；回退写入时保留库里已有的复权价。
        if q.adj_close is not None:
            updates["adj_close"] = stmt.inserted.adj_close
            updates["adj_factor"] = stmt.inserted.adj_factor
        stmt = stmt.on_duplicate_key_update(**updates)
        await session.execute(stmt)
        trading_dates.add(q.trade_date)
    return trading_dates


async def update_quotes_for_symbols(session: AsyncSession, symbols: list[str]) -> dict:
    """拉取未复权+前复权日线并 upsert；返回汇总。"""
    end = date.today()
    begin = end - timedelta(days=HISTORY_DAYS)
    ok, failed, unsupported = 0, 0, 0
    latest_by_symbol: dict[str, tuple[date, Decimal]] = {}
    trading_dates: set[date] = set()
    calendar_sources: dict[date, str] = {}
    supported: list[str] = []
    for symbol in symbols:
        _, _, suffix = symbol.partition(".")
        if suffix not in ("SH", "SZ"):
            unsupported += 1
            continue
        supported.append(symbol)

    async def _fetch(symbol: str) -> tuple[str, list, Exception | None]:
        try:
            quotes = await fetch_closes_with_retry(PROVIDER, symbol, begin, end)
            return symbol, quotes, None
        except RuntimeError as exc:
            return symbol, [], exc

    fetched = await asyncio.gather(*(_fetch(symbol) for symbol in supported))
    for symbol, quotes, error in fetched:
        if error is not None:
            log.warning("%s", error)
            failed += 1
            continue
        trading_dates |= await upsert_daily_quotes(session, quotes)
        for q in quotes:
            calendar_sources[q.trade_date] = q.source
        if quotes:
            last = max(quotes, key=lambda x: x.trade_date)
            latest_by_symbol[symbol] = (last.trade_date, Decimal(str(last.close)))
            ok += 1
        else:
            failed += 1
    for d in trading_dates:
        cal_stmt = mysql_insert(TradingCalendar).values(
            trade_date=d, source=calendar_sources.get(d, PROVIDER.source)
        )
        cal_stmt = cal_stmt.on_duplicate_key_update(source=cal_stmt.inserted.source)
        await session.execute(cal_stmt)
    await session.flush()
    return {
        "ok": ok,
        "failed": failed,
        "unsupported": unsupported,
        "latest": {s: (d.isoformat(), float(v)) for s, (d, v) in latest_by_symbol.items()},
    }


async def update_quotes(session: AsyncSession) -> dict:
    symbols = await _all_symbols(session)
    return await update_quotes_for_symbols(session, symbols)


async def market_watermarks(session: AsyncSession) -> tuple[date | None, datetime | None]:
    """全库最近交易日与最近一次成功写入时间，用作现价新鲜度基准。"""
    as_of = (await session.execute(select(func.max(DailyQuote.trade_date)))).scalar_one_or_none()
    calendar_as_of = await latest_trading_date(session)
    if calendar_as_of is not None and (as_of is None or calendar_as_of > as_of):
        as_of = calendar_as_of
    watermark = (await session.execute(select(func.max(DailyQuote.fetched_at)))).scalar_one_or_none()
    return as_of, watermark


async def quote_marks(session: AsyncSession, symbols: list[str]) -> dict[str, QuoteMark]:
    """每个代码最近一条收盘及其是否可作为当前价。"""
    as_of, watermark = await market_watermarks(session)
    result: dict[str, QuoteMark] = {}
    for symbol in symbols:
        row = (
            await session.execute(
                select(DailyQuote)
                .where(DailyQuote.symbol == symbol)
                .order_by(DailyQuote.trade_date.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if row is None:
            result[symbol] = classify_quote(
                symbol,
                trade_date=None,
                close=None,
                fetched_at=None,
                quality=None,
                market_as_of=as_of,
                watermark_fetched_at=watermark,
            )
        else:
            result[symbol] = classify_quote(
                symbol,
                trade_date=row.trade_date,
                close=row.close,
                fetched_at=row.fetched_at,
                quality=row.quality,
                market_as_of=as_of,
                watermark_fetched_at=watermark,
            )
    return result


async def latest_closes(session: AsyncSession, symbols: list[str]) -> dict[str, tuple[date, Decimal]]:
    """每个代码可作为当前价的最近收盘；过期或缺失的代码不会出现在结果中。"""
    return usable_closes(await quote_marks(session, symbols))


async def latest_trading_date(session: AsyncSession) -> date | None:
    row = (
        await session.execute(select(TradingCalendar.trade_date).order_by(TradingCalendar.trade_date.desc()).limit(1))
    ).scalar_one_or_none()
    return row


async def load_price_bars(session: AsyncSession, symbol: str, limit: int | None = None) -> list[PriceBar]:
    stmt = (
        select(DailyQuote.trade_date, DailyQuote.close, DailyQuote.adj_close)
        .where(DailyQuote.symbol == symbol)
        .order_by(DailyQuote.trade_date.desc())
    )
    if limit is not None:
        stmt = stmt.limit(limit)
    rows = (await session.execute(stmt)).all()
    bars = bars_from_rows((r[0], r[1], r[2]) for r in rows)
    bars.reverse()
    return bars


async def load_price_bars_map(
    session: AsyncSession, symbols: list[str]
) -> dict[str, list[PriceBar]]:
    result: dict[str, list[PriceBar]] = {s: [] for s in symbols}
    if not symbols:
        return result
    rows = (
        await session.execute(
            select(DailyQuote.symbol, DailyQuote.trade_date, DailyQuote.close, DailyQuote.adj_close)
            .where(DailyQuote.symbol.in_(symbols))
            .order_by(DailyQuote.symbol, DailyQuote.trade_date)
        )
    ).all()
    for symbol, trade_date, close, adj_close in rows:
        result.setdefault(symbol, []).append(PriceBar(trade_date, close, adj_close))
    return result


async def persist_snapshot(session: AsyncSession, portfolio: Portfolio) -> PortfolioSnapshot:
    """计算并保存当日组合快照。过期或缺失行情的持仓不计入市值，快照标记为不完整。"""
    positions = (
        (await session.execute(select(Position).where(Position.portfolio_id == portfolio.id)))
        .scalars()
        .all()
    )
    closes = await latest_closes(session, [p.symbol for p in positions])
    entries = (
        (await session.execute(select(LedgerEntry).where(LedgerEntry.portfolio_id == portfolio.id)))
        .scalars()
        .all()
    )
    cash = compute_cash(
        [
            EntryRow(e.trade_date, e.direction, e.symbol, e.quantity, e.price, e.fee, e.cash_delta)
            for e in entries
        ]
    )
    market_value = Decimal("0")
    complete = True
    for p in positions:
        if p.symbol in closes:
            market_value += p.quantity * closes[p.symbol][1]
        else:
            complete = False
    trade_date = date.today()
    snap = (
        await session.execute(
            select(PortfolioSnapshot).where(
                PortfolioSnapshot.portfolio_id == portfolio.id,
                PortfolioSnapshot.trade_date == trade_date,
            )
        )
    ).scalar_one_or_none()
    if snap is None:
        snap = PortfolioSnapshot(portfolio_id=portfolio.id, trade_date=trade_date)
        session.add(snap)
    snap.cash = cash
    snap.market_value = market_value
    snap.nav = cash + market_value
    snap.complete = complete
    # 与总账 created_at 使用同一数据库时钟，便于把现金流对齐到快照窗口
    snap.computed_at = func.now()
    await session.flush()
    await rebuild_unit_nav(session, portfolio.id)
    return snap
