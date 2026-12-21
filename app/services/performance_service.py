"""从快照与总账重建单位净值，供回撤、简报和周期报告共用。"""
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.performance import (
    ExternalFlow,
    NavSnapshot,
    UnitNavPoint,
    build_unit_nav_series,
    external_flow_amount,
    quantize_unit_nav,
    quantize_units,
)
from app.storage.models import DailyQuote, LedgerEntry, PortfolioSnapshot, TradeDirection

ZERO = Decimal("0")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def _seed_market_value(
    session: AsyncSession,
    symbol: str | None,
    quantity: Decimal | None,
    as_of,
) -> Decimal | None:
    if not symbol or quantity is None or quantity <= 0:
        return None
    row = (
        await session.execute(
            select(DailyQuote.close)
            .where(DailyQuote.symbol == symbol, DailyQuote.trade_date <= as_of)
            .order_by(DailyQuote.trade_date.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if row is None:
        return None
    return quantity * row


async def load_external_flows(session: AsyncSession, portfolio_id: int) -> list[ExternalFlow]:
    entries = (
        (
            await session.execute(
                select(LedgerEntry)
                .where(LedgerEntry.portfolio_id == portfolio_id)
                .order_by(LedgerEntry.created_at, LedgerEntry.id)
            )
        )
        .scalars()
        .all()
    )
    flows: list[ExternalFlow] = []
    for entry in entries:
        seed_mv = None
        if entry.direction == TradeDirection.seed:
            seed_mv = await _seed_market_value(
                session, entry.symbol, entry.quantity, entry.trade_date
            )
        amount = external_flow_amount(
            entry.direction,
            cash_delta=entry.cash_delta,
            gross_amount=entry.gross_amount,
            quantity=entry.quantity,
            price=entry.price,
            seed_market_value=seed_mv,
        )
        if amount == ZERO:
            continue
        created_at = entry.created_at or _utcnow()
        flows.append(
            ExternalFlow(amount=amount, created_at=created_at, trade_date=entry.trade_date)
        )
    return flows


async def load_nav_snapshots(session: AsyncSession, portfolio_id: int) -> list[PortfolioSnapshot]:
    return list(
        (
            await session.execute(
                select(PortfolioSnapshot)
                .where(PortfolioSnapshot.portfolio_id == portfolio_id)
                .order_by(PortfolioSnapshot.trade_date, PortfolioSnapshot.id)
            )
        )
        .scalars()
        .all()
    )


def snapshots_to_points(rows: list[PortfolioSnapshot]) -> list[NavSnapshot]:
    return [
        NavSnapshot(
            trade_date=row.trade_date,
            nav=row.nav,
            complete=bool(row.complete),
            computed_at=row.computed_at,
        )
        for row in rows
    ]


async def compute_unit_nav_series(session: AsyncSession, portfolio_id: int) -> list[UnitNavPoint]:
    """只计算单位净值序列，不写库。读路径（持仓页、报告）使用。"""
    rows = await load_nav_snapshots(session, portfolio_id)
    flows = await load_external_flows(session, portfolio_id)
    return build_unit_nav_series(snapshots_to_points(rows), flows)


async def rebuild_unit_nav(session: AsyncSession, portfolio_id: int) -> list[UnitNavPoint]:
    """按当前总账重算并回写快照上的份额与单位净值。"""
    rows = await load_nav_snapshots(session, portfolio_id)
    flows = await load_external_flows(session, portfolio_id)
    series = build_unit_nav_series(snapshots_to_points(rows), flows)
    by_date = {point.trade_date: point for point in series}
    for row in rows:
        point = by_date.get(row.trade_date)
        if point is None:
            row.units = None
            row.unit_nav = None
            row.net_external_flow = None
            continue
        row.units = quantize_units(point.units)
        row.unit_nav = quantize_unit_nav(point.unit_nav)
        row.net_external_flow = point.net_external_flow
    await session.flush()
    return series


def series_in_range(series: list[UnitNavPoint], start, end) -> list[UnitNavPoint]:
    return [point for point in series if start <= point.trade_date <= end]
