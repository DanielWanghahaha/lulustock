"""组合业绩：用单位净值 / 时间加权收益剔除入金、出金等外部现金流。

账户净值 = 现金 + 持仓市值，会随入金上升、随出金下降，不能直接当作投资收益。
本模块把组合看成基金份额：

- 首个完整且净值为正的快照作为起点，单位净值 = 1，份额 = 当时净值。
- 外部现金流按「上一完整快照单位净值」申购或赎回份额（现金流视为发生在区间起点）。
- 之后单位净值 = 账户净值 / 份额。收益与回撤只看单位净值序列。

现金流归属按入账时间 ``created_at`` 对齐快照 ``computed_at``，因为快照现金是
计算当时账上的全部余额，而不是按成交日回溯的历史现金。

分红是投资收益，留在净值里，不作为外部现金流。买入/卖出只是资产再配置。
CSV 追加建仓（seed）视为实物投入，按投入金额增加份额。
不完整快照（缺行情或行情过期）不进入收益/回撤序列，但其间发生的现金流仍计入
下一完整快照的份额调整。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal

from app.storage.models import TradeDirection

ZERO = Decimal("0")
ONE = Decimal("1")
UNIT_NAV_QUANT = Decimal("0.0000000001")
UNITS_QUANT = Decimal("0.000001")
RETURN_QUANT = Decimal("0.0001")


def quantize_unit_nav(value: Decimal) -> Decimal:
    return value.quantize(UNIT_NAV_QUANT)


def quantize_units(value: Decimal) -> Decimal:
    return value.quantize(UNITS_QUANT)


@dataclass(frozen=True)
class NavSnapshot:
    trade_date: date
    nav: Decimal
    complete: bool
    computed_at: datetime | None = None


@dataclass(frozen=True)
class ExternalFlow:
    amount: Decimal  # 正数=投入，负数=取出
    created_at: datetime
    trade_date: date | None = None


@dataclass(frozen=True)
class UnitNavPoint:
    trade_date: date
    nav: Decimal
    units: Decimal
    unit_nav: Decimal
    net_external_flow: Decimal
    computed_at: datetime | None = None


def snapshot_time(snap: NavSnapshot) -> datetime:
    if snap.computed_at is not None:
        return snap.computed_at
    return datetime.combine(snap.trade_date, time.max)


def external_flow_amount(
    direction: TradeDirection | str,
    cash_delta: Decimal | None = None,
    gross_amount: Decimal | None = None,
    quantity: Decimal | None = None,
    price: Decimal | None = None,
    seed_market_value: Decimal | None = None,
) -> Decimal:
    """把一条总账分录折成外部现金流；内部交易与分红返回 0。"""
    if isinstance(direction, str):
        direction = TradeDirection(direction)
    cash_delta = cash_delta or ZERO
    if direction == TradeDirection.deposit:
        return cash_delta if cash_delta != ZERO else (gross_amount or ZERO)
    if direction == TradeDirection.withdraw:
        if cash_delta != ZERO:
            return cash_delta
        amount = gross_amount or ZERO
        return -amount if amount > 0 else ZERO
    if direction == TradeDirection.seed:
        if seed_market_value is not None:
            return seed_market_value
        if gross_amount is not None:
            return gross_amount
        return (quantity or ZERO) * (price or ZERO)
    return ZERO


def _flows_in_window(
    flows: list[ExternalFlow],
    start_exclusive: datetime,
    end_inclusive: datetime,
) -> Decimal:
    total = ZERO
    for flow in flows:
        if start_exclusive < flow.created_at <= end_inclusive:
            total += flow.amount
    return total


def build_unit_nav_series(
    snapshots: list[NavSnapshot],
    flows: list[ExternalFlow],
) -> list[UnitNavPoint]:
    """由完整快照与外部现金流生成单位净值序列。"""
    usable = [
        snap
        for snap in snapshots
        if snap.complete and snap.nav is not None and snap.nav > ZERO
    ]
    usable.sort(key=lambda s: (s.trade_date, snapshot_time(s)))
    if not usable:
        return []

    ordered_flows = sorted(flows, key=lambda f: f.created_at)
    series: list[UnitNavPoint] = []

    first = usable[0]
    units = first.nav
    unit_nav = ONE
    series.append(
        UnitNavPoint(
            trade_date=first.trade_date,
            nav=first.nav,
            units=units,
            unit_nav=unit_nav,
            net_external_flow=ZERO,
            computed_at=first.computed_at,
        )
    )
    prev = first
    prev_units = units
    prev_unit_nav = unit_nav

    for snap in usable[1:]:
        start = snapshot_time(prev)
        end = snapshot_time(snap)
        cf = _flows_in_window(ordered_flows, start, end)

        if prev_units <= ZERO or prev_unit_nav <= ZERO:
            units = snap.nav
            unit_nav = ONE
        else:
            units = prev_units + (cf / prev_unit_nav)
            if units <= ZERO:
                # 份额被赎光：下一完整正净值重新作为起点
                units = snap.nav
                unit_nav = ONE
            else:
                unit_nav = snap.nav / units

        point = UnitNavPoint(
            trade_date=snap.trade_date,
            nav=snap.nav,
            units=units,
            unit_nav=unit_nav,
            net_external_flow=cf,
            computed_at=snap.computed_at,
        )
        series.append(point)
        prev = snap
        prev_units = units
        prev_unit_nav = unit_nav

    return series


def period_return(series: list[UnitNavPoint]) -> Decimal | None:
    """区间时间加权收益 = 期末单位净值 / 期初单位净值 - 1。"""
    if len(series) < 2:
        return None
    start = series[0].unit_nav
    end = series[-1].unit_nav
    if start <= ZERO:
        return None
    return (end / start - ONE).quantize(RETURN_QUANT)


def current_drawdown(series: list[UnitNavPoint]) -> Decimal | None:
    """当前回撤 = (历史最高单位净值 - 最新单位净值) / 历史最高单位净值。"""
    if not series:
        return None
    peak = max(point.unit_nav for point in series)
    current = series[-1].unit_nav
    if peak <= ZERO:
        return ZERO
    dd = (peak - current) / peak
    if dd < ZERO:
        return ZERO
    return dd.quantize(RETURN_QUANT)


def max_drawdown(series: list[UnitNavPoint]) -> Decimal | None:
    """区间最大回撤：沿单位净值序列用滚动高点计算。"""
    if len(series) < 2:
        return None
    peak = series[0].unit_nav
    max_dd = ZERO
    for point in series:
        if point.unit_nav > peak:
            peak = point.unit_nav
        if peak > ZERO:
            dd = (peak - point.unit_nav) / peak
            if dd > max_dd:
                max_dd = dd
    return max_dd.quantize(RETURN_QUANT)


def cumulative_return(series: list[UnitNavPoint]) -> Decimal | None:
    """相对起点的累计时间加权收益。"""
    if not series:
        return None
    start = series[0].unit_nav
    if start <= ZERO:
        return None
    return (series[-1].unit_nav / start - ONE).quantize(RETURN_QUANT)
