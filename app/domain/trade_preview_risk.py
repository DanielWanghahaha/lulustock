"""买入预览上的风险摘要：复述当前提示，并判断这笔买入是否加重已超限项。

只生成展示文案，不拦截确认。观察价提醒（R11）与本次组合登记无关，不放入买入预览。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from app.domain.industry_exposure import (
    DEFAULT_MAX_CYCLICAL_WEIGHT,
    DEFAULT_MAX_INDUSTRY_WEIGHT,
    classify_holding,
    compute_industry_exposure,
    parse_limit,
)

ZERO = Decimal("0")
PREVIEW_FINDING_CODES = frozenset(
    {"R01", "R02", "R03", "R04", "R05", "R06", "R07", "R08", "R09", "R10", "R12"}
)
LEVEL_MARK = {"red": "🔴", "yellow": "🟡", "info": "ℹ️"}
DEFAULT_MAX_SINGLE = Decimal("0.08")
DEFAULT_MIN_RESERVE = Decimal("0.15")


@dataclass
class BookSnapshot:
    cash: Decimal
    quantities: dict[str, Decimal]
    closes: dict[str, Decimal]
    industries: dict[str, str | None]
    em2016: dict[str, str | None] = field(default_factory=dict)
    provisional_symbols: list[str] = field(default_factory=list)

    def unpriced_symbols(self) -> list[str]:
        return sorted(s for s, qty in self.quantities.items() if qty > 0 and s not in self.closes)

    def market_values(self) -> dict[str, Decimal]:
        return {
            symbol: qty * self.closes[symbol]
            for symbol, qty in self.quantities.items()
            if qty > 0 and symbol in self.closes
        }

    def nav(self) -> Decimal:
        return self.cash + sum(self.market_values().values(), ZERO)

    def complete(self) -> bool:
        return not self.unpriced_symbols()


@dataclass
class BookMetrics:
    nav: Decimal
    cash_weight: Decimal | None
    weights: dict[str, Decimal]
    industry_weights: dict[str, Decimal]
    cyclical_weight: Decimal | None
    complete: bool
    unknown_industry_symbols: list[str]


def apply_buy(
    book: BookSnapshot,
    *,
    symbol: str,
    quantity: Decimal,
    trade_price: Decimal,
    cash_delta: Decimal,
) -> BookSnapshot:
    """按买入登记模拟账本。已有可用收盘价继续盯市；买入标的缺价时暂用成交价。"""
    quantities = dict(book.quantities)
    quantities[symbol] = quantities.get(symbol, ZERO) + quantity
    closes = dict(book.closes)
    provisional = list(book.provisional_symbols)
    if symbol not in closes and trade_price > ZERO:
        closes[symbol] = trade_price
        if symbol not in provisional:
            provisional.append(symbol)
    industries = dict(book.industries)
    em2016 = dict(book.em2016)
    return BookSnapshot(
        cash=book.cash + cash_delta,
        quantities=quantities,
        closes=closes,
        industries=industries,
        em2016=em2016,
        provisional_symbols=provisional,
    )


def measure_book(book: BookSnapshot) -> BookMetrics:
    nav = book.nav()
    complete = book.complete()
    values = book.market_values()
    weights: dict[str, Decimal] = {}
    cash_weight = None
    industry_weights: dict[str, Decimal] = {}
    cyclical_weight = None
    unknown: list[str] = []
    if nav > ZERO and complete:
        cash_weight = book.cash / nav
        for symbol, value in values.items():
            weights[symbol] = value / nav
        classifications = {
            symbol: classify_holding(
                symbol,
                industry_name=book.industries.get(symbol),
                em2016=book.em2016.get(symbol),
            )
            for symbol in values
        }
        exposure = compute_industry_exposure(list(values.items()), classifications, nav)
        industry_weights = dict(exposure.industry_weights)
        cyclical_weight = exposure.cyclical_weight
        unknown = list(exposure.unknown_symbols)
    else:
        unknown = [
            symbol
            for symbol, qty in book.quantities.items()
            if qty > 0 and not book.industries.get(symbol)
        ]
        unknown.sort()
    return BookMetrics(
        nav=nav,
        cash_weight=cash_weight,
        weights=weights,
        industry_weights=industry_weights,
        cyclical_weight=cyclical_weight,
        complete=complete,
        unknown_industry_symbols=unknown,
    )


def _pct(weight: Decimal) -> str:
    return f"{(weight * 100):.1f}%"


def worsen_notes(
    before: BookMetrics,
    after: BookMetrics,
    *,
    symbol: str,
    industry: str | None,
    cyclical: bool,
    limits: dict | None,
    findings_codes: set[str],
) -> list[str]:
    notes: list[str] = []
    if "R07" in findings_codes or "R08" in findings_codes:
        notes.append("当前回撤已要求暂停新增风险仓或紧急复核，本次买入会增加风险仓位。")

    if not before.complete or not after.complete:
        notes.append("持仓行情不完整，暂不能判断本次买入是否加重单票、现金、行业或周期仓超限。")
        return notes

    max_single = parse_limit(limits, "max_single_stock_weight", DEFAULT_MAX_SINGLE)
    min_reserve = parse_limit(limits, "min_liquid_reserve_weight", DEFAULT_MIN_RESERVE)
    max_industry = parse_limit(limits, "max_industry_weight", DEFAULT_MAX_INDUSTRY_WEIGHT)
    max_cyclical = parse_limit(limits, "max_cyclical_weight", DEFAULT_MAX_CYCLICAL_WEIGHT)

    before_w = before.weights.get(symbol, ZERO)
    after_w = after.weights.get(symbol, ZERO)
    if after_w > max_single and after_w > before_w:
        if before_w > max_single:
            notes.append(
                f"本次买入会加重单票超限：仓位 {_pct(before_w)} → {_pct(after_w)}，上限 {_pct(max_single)}"
            )
        else:
            notes.append(f"本次买入后单票将超过上限：仓位 {_pct(after_w)} > {_pct(max_single)}")

    if (
        before.cash_weight is not None
        and after.cash_weight is not None
        and after.cash_weight < min_reserve
        and after.cash_weight < before.cash_weight
    ):
        if before.cash_weight < min_reserve:
            notes.append(
                f"本次买入会加重现金不足：现金占比 {_pct(before.cash_weight)} → {_pct(after.cash_weight)}，"
                f"下限 {_pct(min_reserve)}"
            )
        else:
            notes.append(
                f"本次买入后现金将低于下限：现金占比 {_pct(after.cash_weight)} < {_pct(min_reserve)}"
            )

    if not industry:
        notes.append("买入标的行业分类缺失，无法判断是否加重行业或周期仓超限。")
    else:
        before_ind = before.industry_weights.get(industry, ZERO)
        after_ind = after.industry_weights.get(industry, ZERO)
        if after_ind > max_industry and after_ind > before_ind:
            if before_ind > max_industry:
                notes.append(
                    f"本次买入会加重行业超限：{industry} {_pct(before_ind)} → {_pct(after_ind)}，"
                    f"上限 {_pct(max_industry)}"
                )
            else:
                notes.append(
                    f"本次买入后行业将超过上限：{industry} {_pct(after_ind)} > {_pct(max_industry)}"
                )
        if cyclical and before.cyclical_weight is not None and after.cyclical_weight is not None:
            if after.cyclical_weight > max_cyclical and after.cyclical_weight > before.cyclical_weight:
                if before.cyclical_weight > max_cyclical:
                    notes.append(
                        f"本次买入会加重周期仓超限：{_pct(before.cyclical_weight)} → {_pct(after.cyclical_weight)}，"
                        f"上限 {_pct(max_cyclical)}"
                    )
                else:
                    notes.append(
                        f"本次买入后周期仓将超过上限：{_pct(after.cyclical_weight)} > {_pct(max_cyclical)}"
                    )
    return notes


def format_buy_risk_section(
    findings: list,
    notes: list[str],
    *,
    extra_notes: list[str] | None = None,
) -> str:
    relevant = [f for f in findings if getattr(f, "code", "") in PREVIEW_FINDING_CODES]
    lines = ["⚠️ **当前风险提示**（仅供确认前核对，不拦截登记）"]
    if not relevant:
        lines.append("当前无组合风险提示。")
    else:
        for finding in relevant[:8]:
            mark = LEVEL_MARK.get(finding.level, "•")
            lines.append(f"{mark} [{finding.code}] {finding.message}")
        leftover = len(relevant) - 8
        if leftover > 0:
            lines.append(f"另有 {leftover} 条，详见 /today。")
    if notes:
        lines.append("")
        lines.append("**本次买入对照**")
        for note in notes:
            lines.append(f"· {note}")
    for note in extra_notes or []:
        lines.append(f"· {note}")
    lines.append("确认后仍会写入账本，不会因为上述提示拒绝登记。")
    return "\n".join(lines)
