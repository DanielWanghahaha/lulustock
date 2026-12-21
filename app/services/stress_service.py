"""压力测试：统一下跌情景 + 行业冲击，并对照回撤容忍线。"""
import logging
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.industry_exposure import classify_holding
from app.domain.ledger import EntryRow, compute_cash
from app.domain.performance import current_drawdown
from app.domain.quote_freshness import partition_symbols, usable_closes
from app.domain.stress import (
    ScenarioOutcome,
    StressHolding,
    attach_tolerance,
    industry_shock,
    uniform_shock,
)
from app.services.performance_service import compute_unit_nav_series
from app.services.quotes_service import quote_marks
from app.storage.models import LedgerEntry, PolicyVersion, Position, Portfolio, Security

log = logging.getLogger(__name__)


@dataclass
class StressResult:
    drop_pct: float
    shocked_nav: Decimal
    loss: Decimal
    loss_pct: float
    cash_weight_after: float
    breach: bool
    scenario_breach: bool | None = None
    combined_drawdown_pct: float | None = None
    combined_breach: bool | None = None
    breach_available: bool = True


async def _policy_payload(session: AsyncSession, user_id: int) -> dict:
    row = (
        await session.execute(
            select(PolicyVersion)
            .where(PolicyVersion.user_id == user_id, PolicyVersion.status.in_(["active", "proposed"]))
            .order_by(PolicyVersion.status.desc(), PolicyVersion.version.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return dict(row.payload or {}) if row else {}


async def _tolerance(session: AsyncSession, user_id: int) -> float:
    payload = await _policy_payload(session, user_id)
    return float(payload.get("max_drawdown_tolerance", 0.20))


async def _cached_industries(session: AsyncSession, symbols: list[str]) -> dict[str, str | None]:
    """只读已缓存行业；缺失时用金融机构名单兜底。"""
    uniq = [s for s in dict.fromkeys(symbols) if s]
    if not uniq:
        return {}
    rows = (
        (await session.execute(select(Security).where(Security.symbol.in_(uniq))))
        .scalars()
        .all()
    )
    by_symbol = {row.symbol: row for row in rows}
    result: dict[str, str | None] = {}
    for symbol in uniq:
        row = by_symbol.get(symbol)
        holding = classify_holding(
            symbol,
            industry_name=row.industry_name if row else None,
            em2016=row.industry_em2016 if row else None,
        )
        result[symbol] = holding.industry
    return result


async def _holding_industries(session: AsyncSession, symbols: list[str]) -> dict[str, str | None]:
    """优先走 PR #6 的分类缓存/补全；失败时退回只读缓存，未知行业保持为空。"""
    try:
        from app.services.industry_classification import ensure_industries

        classifications = await ensure_industries(session, symbols)
        return {symbol: info.industry for symbol, info in classifications.items()}
    except Exception:  # noqa: BLE001
        log.exception("stress industry classification failed")
        return await _cached_industries(session, symbols)


def _to_stress_result(outcome: ScenarioOutcome) -> StressResult:
    breach = bool(outcome.scenario_breach) if outcome.breach_available else False
    return StressResult(
        drop_pct=outcome.drop_pct or 0.0,
        shocked_nav=outcome.shocked_nav,
        loss=outcome.loss,
        loss_pct=outcome.loss_pct,
        cash_weight_after=outcome.cash_weight_after,
        breach=breach,
        scenario_breach=outcome.scenario_breach,
        combined_drawdown_pct=outcome.combined_drawdown_pct,
        combined_breach=outcome.combined_breach,
        breach_available=outcome.breach_available,
    )


async def run_stress(
    session: AsyncSession, portfolio: Portfolio, user_id: int, drops: list[float] | None = None
) -> tuple[dict, list[StressResult], list[str]]:
    positions = (
        (await session.execute(select(Position).where(Position.portfolio_id == portfolio.id)))
        .scalars()
        .all()
    )
    marks = await quote_marks(session, [p.symbol for p in positions])
    closes = usable_closes(marks)
    entries = (
        (await session.execute(select(LedgerEntry).where(LedgerEntry.portfolio_id == portfolio.id)))
        .scalars()
        .all()
    )
    cash = compute_cash(
        [EntryRow(e.trade_date, e.direction, e.symbol, e.quantity, e.price, e.fee, e.cash_delta) for e in entries]
    )
    missing, stale = partition_symbols([p.symbol for p in positions], marks)
    industries = await _holding_industries(session, [p.symbol for p in positions])
    holdings = [
        StressHolding(
            symbol=p.symbol,
            market_value=p.quantity * closes[p.symbol][1],
            industry=industries.get(p.symbol),
        )
        for p in positions
        if p.symbol in closes
    ]
    market_value = sum((h.market_value for h in holdings), Decimal("0"))
    nav = cash + market_value
    nav_complete = not missing and not stale

    tolerance = Decimal(str(await _tolerance(session, user_id)))
    series = await compute_unit_nav_series(session, portfolio.id)
    dd = current_drawdown(series)
    drops = drops or [0.10, 0.20, 0.30]
    results: list[StressResult] = []
    for drop in drops:
        outcome = uniform_shock(cash, holdings, Decimal(str(drop)))
        attach_tolerance(
            outcome,
            nav=nav,
            tolerance=tolerance,
            current_drawdown=dd,
            nav_complete=nav_complete,
        )
        results.append(_to_stress_result(outcome))

    shock = industry_shock(cash, holdings)
    industry_payload = None
    if shock is not None:
        attach_tolerance(
            shock,
            nav=nav,
            tolerance=tolerance,
            current_drawdown=dd,
            nav_complete=nav_complete,
        )
        industry_payload = {
            "label": shock.label,
            "shocked_industry": shock.shocked_industry,
            "industry_drop_pct": shock.industry_drop_pct,
            "other_drop_pct": shock.other_drop_pct,
            "shocked_nav": shock.shocked_nav,
            "loss": shock.loss,
            "loss_pct": shock.loss_pct,
            "cash_weight_after": shock.cash_weight_after,
            "unknown_symbols": shock.unknown_symbols,
            "notes": shock.notes,
            "scenario_breach": shock.scenario_breach,
            "combined_drawdown_pct": shock.combined_drawdown_pct,
            "combined_breach": shock.combined_breach,
            "breach_available": shock.breach_available,
        }

    unknown_priced = [h.symbol for h in holdings if not h.industry]
    base = {
        "cash": cash,
        "market_value": market_value,
        "nav": nav,
        "missing": missing,
        "stale": stale,
        "nav_complete": nav_complete,
        "tolerance_pct": float(tolerance * 100),
        "positions": len(positions),
        "current_drawdown_pct": float(dd * 100) if dd is not None else None,
        "industry_shock": industry_payload,
        "unknown_industry": unknown_priced,
        "industry_shock_available": shock is not None,
    }
    return base, results, missing + stale


def _fmt_money(value: Decimal) -> str:
    return f"{value.quantize(Decimal('0.01')):,}"


def _breach_flag(available: bool, breached: bool | None) -> str:
    if not available or breached is None:
        return "⚪ 触线暂不可判定"
    return "🔴 已触线" if breached else "✅ 未触线"


def format_stress_card(base: dict, results: list[StressResult], missing: list[str]) -> str:
    nav_complete = bool(base.get("nav_complete", True))
    nav_label = "基准净值" if nav_complete else "已计价基准净值（不完整）"
    lines = [
        "🧪 **压力测试**（情景假设，非预测、非保证）\n",
        f"{nav_label}：¥{_fmt_money(base['nav'])}（现金 {_fmt_money(base['cash'])} + 持仓市值 {_fmt_money(base['market_value'])}，{base['positions']} 只持仓）",
        f"回撤容忍线：{base['tolerance_pct']:.0f}%",
    ]
    dd = base.get("current_drawdown_pct")
    if dd is None:
        lines.append("当前回撤：暂无完整单位净值序列，无法做“当前回撤 + 情景亏损”对照")
    else:
        lines.append(f"当前回撤：{dd:.1f}%（单位净值）")
    lines.append("")

    if not nav_complete:
        lines.append(
            "⚠️ 存在缺价或过期持仓，旧收盘价未计入市值。下列亏损比例按已计价净值计算，"
            "会低估股票仓位，触线结论暂不可用。\n"
        )

    lines.append("**统一下跌（β=1）**")
    for result in results:
        flag = _breach_flag(result.breach_available, result.scenario_breach)
        lines.append(
            f"📉 大盘 -{result.drop_pct:.0f}%：净值 ¥{_fmt_money(result.shocked_nav)}"
            f"（亏损 ¥{_fmt_money(result.loss)} / {result.loss_pct:.2f}%）"
            f"，现金占比 {result.cash_weight_after:.1f}% {flag}"
        )
        if result.combined_drawdown_pct is not None:
            combined_flag = _breach_flag(True, result.combined_breach)
            lines.append(
                f"   当前回撤叠加后 {result.combined_drawdown_pct:.1f}% {combined_flag}"
            )

    shock = base.get("industry_shock")
    lines.append("\n**行业冲击**")
    if not base.get("positions"):
        lines.append("当前无持仓，行业冲击不适用。")
    elif shock is None:
        unknown = base.get("unknown_industry") or []
        if unknown:
            lines.append(
                "已计价持仓均无行业分类，无法确定最大行业，本档未计算："
                + "、".join(unknown)
            )
        else:
            lines.append("没有已计价且已分类的持仓，行业冲击未计算。")
    else:
        flag = _breach_flag(shock["breach_available"], shock["scenario_breach"])
        lines.append(
            f"📉 {shock['label']}：净值 ¥{_fmt_money(shock['shocked_nav'])}"
            f"（亏损 ¥{_fmt_money(shock['loss'])} / {shock['loss_pct']:.2f}%）"
            f"，现金占比 {shock['cash_weight_after']:.1f}% {flag}"
        )
        if shock.get("combined_drawdown_pct") is not None:
            combined_flag = _breach_flag(True, shock.get("combined_breach"))
            lines.append(
                f"   当前回撤叠加后 {shock['combined_drawdown_pct']:.1f}% {combined_flag}"
            )
        for note in shock.get("notes") or []:
            lines.append(f"⚠️ {note}")

    stale = base.get("stale") or []
    missing_only = base.get("missing") or [s for s in missing if s not in stale]
    if missing_only:
        lines.append(f"\n⚠️ 以下持仓缺行情未纳入情景重估：{'、'.join(missing_only)}")
    if stale:
        lines.append(f"\n⚠️ 以下持仓行情过期，旧收盘价未纳入情景重估：{'、'.join(stale)}")
    unknown = base.get("unknown_industry") or []
    if unknown and shock is not None:
        lines.append("\n⚠️ 行业分类缺失的已计价持仓：" + "、".join(unknown))
    lines.append("\nℹ️ 统一下跌假设所有持仓与大盘同幅下跌（β=1），未考虑个股分化与相关性变化。")
    lines.append("ℹ️ 行业冲击使用证券行业分类；最大行业 -30%，其余已分类股票 -10%。未知行业按 -30% 保守计入。")
    return "\n".join(lines)
