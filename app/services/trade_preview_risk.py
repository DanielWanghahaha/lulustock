"""买入确认卡上的当前风险提示与超限对照。不拦截登记。"""
from __future__ import annotations

import logging
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.industry_exposure import classify_holding
from app.domain.ledger import EntryRow, compute_cash
from app.domain.quote_freshness import usable_closes
from app.domain.trade_preview_risk import (
    BookSnapshot,
    apply_buy,
    format_buy_risk_section,
    measure_book,
    worsen_notes,
)
from app.services.ledger_service import TradePreview
from app.services.quotes_service import quote_marks
from app.services.risk_engine import _risk_limits, evaluate_portfolio
from app.storage.models import LedgerEntry, Position, Security, TradeDirection

log = logging.getLogger(__name__)


async def _industry_maps(
    session: AsyncSession, symbols: list[str]
) -> tuple[dict[str, str | None], dict[str, str | None]]:
    uniq = [s for s in dict.fromkeys(symbols) if s]
    industries: dict[str, str | None] = {s: None for s in uniq}
    em2016: dict[str, str | None] = {s: None for s in uniq}
    if not uniq:
        return industries, em2016
    rows = (
        (await session.execute(select(Security).where(Security.symbol.in_(uniq))))
        .scalars()
        .all()
    )
    by_symbol = {row.symbol: row for row in rows}
    for symbol in uniq:
        row = by_symbol.get(symbol)
        holding = classify_holding(
            symbol,
            industry_name=row.industry_name if row else None,
            em2016=row.industry_em2016 if row else None,
        )
        industries[symbol] = holding.industry
        em2016[symbol] = row.industry_em2016 if row else None
    return industries, em2016


async def build_buy_risk_section(
    session: AsyncSession,
    user_id: int,
    portfolio_id: int,
    preview: TradePreview,
) -> str:
    if preview.direction != TradeDirection.buy or not preview.symbol:
        return ""
    if preview.quantity is None or preview.price is None:
        return ""

    findings, _summary = await evaluate_portfolio(session, user_id, portfolio_id, None)
    limits = await _risk_limits(session, user_id)

    positions = (
        (await session.execute(select(Position).where(Position.portfolio_id == portfolio_id)))
        .scalars()
        .all()
    )
    symbols = [p.symbol for p in positions]
    if preview.symbol not in symbols:
        symbols.append(preview.symbol)
    marks = await quote_marks(session, symbols)
    closes_raw = usable_closes(marks)
    closes = {symbol: close for symbol, (_d, close) in closes_raw.items()}
    entries = (
        (await session.execute(select(LedgerEntry).where(LedgerEntry.portfolio_id == portfolio_id)))
        .scalars()
        .all()
    )
    cash = compute_cash(
        [EntryRow(e.trade_date, e.direction, e.symbol, e.quantity, e.price, e.fee, e.cash_delta) for e in entries]
    )
    industries, em2016 = await _industry_maps(session, symbols)
    book = BookSnapshot(
        cash=cash,
        quantities={p.symbol: p.quantity for p in positions if p.quantity > 0},
        closes=closes,
        industries=industries,
        em2016=em2016,
    )
    after_book = apply_buy(
        book,
        symbol=preview.symbol,
        quantity=preview.quantity,
        trade_price=preview.price,
        cash_delta=preview.cash_delta,
    )
    before = measure_book(book)
    after = measure_book(after_book)
    holding = classify_holding(
        preview.symbol,
        industry_name=industries.get(preview.symbol),
        em2016=em2016.get(preview.symbol),
    )
    notes = worsen_notes(
        before,
        after,
        symbol=preview.symbol,
        industry=holding.industry,
        cyclical=holding.cyclical,
        limits=limits,
        findings_codes={f.code for f in findings},
    )
    extra: list[str] = []
    if preview.symbol in after_book.provisional_symbols:
        extra.append("买入标的缺少有效行情，成交后仓位暂按成交价估算。")
    stale_or_missing = [s for s in symbols if s not in closes]
    if stale_or_missing:
        extra.append("部分持仓缺价或行情过期，精确仓位不可用。")
    return format_buy_risk_section(findings, notes, extra_notes=extra)
