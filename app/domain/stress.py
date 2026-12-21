"""压力情景重估：统一下跌、行业冲击、回撤与情景亏损叠加。

统一下跌沿用 β=1：已计价持仓按同一跌幅重估，现金不变。
行业冲击：已计价且已分类持仓中，市值最大的行业下跌 30%，其余已分类股票下跌 10%。
行业未知的已计价持仓按 30% 保守计入，避免把未知行业当成“其余股票”而低估冲击。
缺价或过期行情不进入市值；此时基准净值不完整，亏损比例和触线判断只覆盖已计价部分。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

ZERO = Decimal("0")
ONE = Decimal("1")
INDUSTRY_SHOCK_DROP = Decimal("0.30")
INDUSTRY_OTHER_DROP = Decimal("0.10")
UNKNOWN_INDUSTRY_DROP = Decimal("0.30")


@dataclass(frozen=True)
class StressHolding:
    symbol: str
    market_value: Decimal
    industry: str | None


@dataclass
class ScenarioOutcome:
    kind: str  # uniform | industry
    label: str
    shocked_nav: Decimal
    loss: Decimal
    loss_pct: float
    cash_weight_after: float
    drop_pct: float | None = None
    shocked_industry: str | None = None
    industry_drop_pct: float | None = None
    other_drop_pct: float | None = None
    unknown_symbols: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    scenario_breach: bool | None = None
    combined_drawdown_pct: float | None = None
    combined_breach: bool | None = None
    breach_available: bool = True


def _pct(value: Decimal) -> float:
    return float(value * 100)


def combined_drawdown(current_drawdown: Decimal, scenario_loss_frac: Decimal) -> Decimal:
    """当前回撤后再承受情景亏损：1 - (1 - 当前回撤) × (1 - 情景亏损比例)。"""
    remaining = (ONE - current_drawdown) * (ONE - scenario_loss_frac)
    combined = ONE - remaining
    if combined < ZERO:
        return ZERO
    return combined


def apply_holding_drops(
    cash: Decimal,
    holdings: list[StressHolding],
    drop_by_symbol: dict[str, Decimal],
) -> tuple[Decimal, Decimal, Decimal]:
    """按标的跌幅重估。返回 (冲击后净值, 亏损金额, 冲击后现金占比)。"""
    shocked_mv = ZERO
    for holding in holdings:
        drop = drop_by_symbol.get(holding.symbol, ZERO)
        shocked_mv += holding.market_value * (ONE - drop)
    nav = cash + sum((h.market_value for h in holdings), ZERO)
    shocked_nav = cash + shocked_mv
    loss = nav - shocked_nav
    return shocked_nav, loss, shocked_nav


def _loss_pct(loss: Decimal, nav: Decimal) -> float:
    if nav <= ZERO:
        return 0.0
    return float(loss / nav * 100)


def _cash_weight(cash: Decimal, shocked_nav: Decimal) -> float:
    if shocked_nav <= ZERO:
        return 0.0
    return float(cash / shocked_nav * 100)


def uniform_shock(cash: Decimal, holdings: list[StressHolding], drop: Decimal) -> ScenarioOutcome:
    drops = {h.symbol: drop for h in holdings}
    shocked_nav, loss, _ = apply_holding_drops(cash, holdings, drops)
    nav = cash + sum((h.market_value for h in holdings), ZERO)
    return ScenarioOutcome(
        kind="uniform",
        label=f"大盘 -{_pct(drop):.0f}%",
        shocked_nav=shocked_nav,
        loss=loss,
        loss_pct=_loss_pct(loss, nav),
        cash_weight_after=_cash_weight(cash, shocked_nav),
        drop_pct=_pct(drop),
    )


def industry_values(holdings: list[StressHolding]) -> tuple[dict[str, Decimal], list[str], Decimal]:
    values: dict[str, Decimal] = {}
    unknown: list[str] = []
    unknown_value = ZERO
    for holding in holdings:
        if holding.market_value <= ZERO:
            continue
        if not holding.industry:
            unknown.append(holding.symbol)
            unknown_value += holding.market_value
            continue
        values[holding.industry] = values.get(holding.industry, ZERO) + holding.market_value
    unknown.sort()
    return values, unknown, unknown_value


def pick_largest_industry(values: dict[str, Decimal]) -> str | None:
    if not values:
        return None
    return max(values.items(), key=lambda kv: (kv[1], kv[0]))[0]


def industry_shock(cash: Decimal, holdings: list[StressHolding]) -> ScenarioOutcome | None:
    """最大行业 -30%，其余已分类股票 -10%；未知行业按 -30% 保守计入。"""
    values, unknown, unknown_value = industry_values(holdings)
    largest = pick_largest_industry(values)
    if largest is None:
        return None

    drops: dict[str, Decimal] = {}
    for holding in holdings:
        if not holding.industry:
            drops[holding.symbol] = UNKNOWN_INDUSTRY_DROP
        elif holding.industry == largest:
            drops[holding.symbol] = INDUSTRY_SHOCK_DROP
        else:
            drops[holding.symbol] = INDUSTRY_OTHER_DROP

    shocked_nav, loss, _ = apply_holding_drops(cash, holdings, drops)
    nav = cash + sum((h.market_value for h in holdings), ZERO)
    notes: list[str] = []
    tied = [name for name, value in values.items() if value == values[largest]]
    if len(tied) > 1:
        notes.append("多个行业市值并列最大，按行业名称选取冲击对象：" + "、".join(sorted(tied)))
    if unknown:
        notes.append(
            "以下持仓行业未知，未计入任一行业桶，并按冲击档 "
            f"-{_pct(UNKNOWN_INDUSTRY_DROP):.0f}% 保守计入："
            + "、".join(unknown)
        )
        largest_value = values[largest]
        if unknown_value >= largest_value:
            notes.append("未知行业市值不低于当前已分类最大行业，最大行业可能被误判，本档结果不完整")
    return ScenarioOutcome(
        kind="industry",
        label=f"行业冲击：{largest} -{_pct(INDUSTRY_SHOCK_DROP):.0f}%，其余股票 -{_pct(INDUSTRY_OTHER_DROP):.0f}%",
        shocked_nav=shocked_nav,
        loss=loss,
        loss_pct=_loss_pct(loss, nav),
        cash_weight_after=_cash_weight(cash, shocked_nav),
        shocked_industry=largest,
        industry_drop_pct=_pct(INDUSTRY_SHOCK_DROP),
        other_drop_pct=_pct(INDUSTRY_OTHER_DROP),
        unknown_symbols=unknown,
        notes=notes,
    )


def attach_tolerance(
    outcome: ScenarioOutcome,
    *,
    nav: Decimal,
    tolerance: Decimal,
    current_drawdown: Decimal | None,
    nav_complete: bool,
) -> ScenarioOutcome:
    """写入情景触线与“当前回撤 + 情景亏损”对照。净值不完整时不给出确定触线结论。"""
    loss_frac = (outcome.loss / nav) if nav > ZERO else ZERO
    if not nav_complete:
        outcome.breach_available = False
        outcome.scenario_breach = None
        outcome.combined_drawdown_pct = None
        outcome.combined_breach = None
        return outcome

    outcome.breach_available = True
    outcome.scenario_breach = loss_frac >= tolerance
    if current_drawdown is None:
        outcome.combined_drawdown_pct = None
        outcome.combined_breach = None
        return outcome
    combined = combined_drawdown(current_drawdown, loss_frac)
    outcome.combined_drawdown_pct = float(combined * 100)
    outcome.combined_breach = combined >= tolerance
    return outcome
