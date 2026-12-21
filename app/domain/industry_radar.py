"""行业雷达确定性统计：复权区间位置、有效样本、相对沪深300、离散度。"""
from __future__ import annotations

from typing import Any

from app.domain.quote_freshness import QuoteMark

CYCLE_POSITIONS = ("底部", "回升", "中位", "高位", "回落")
CSI300_SYMBOL = "000300.SH"
CSI300_NAME = "沪深300"
RANGE_LOW_PCT = 30.0
RANGE_HIGH_PCT = 70.0


def analysis_last_price(ctx: dict[str, Any]) -> float | None:
    """区间位置分子：复权齐全时用前复权收盘，否则退回未复权成交价。"""
    if ctx.get("adjust_ready") and ctx.get("last_close_adj") is not None:
        return float(ctx["last_close_adj"])
    last_close = ctx.get("last_close")
    return float(last_close) if last_close is not None else None


def range_position_pct(
    last_price: float | None,
    high: float | None,
    low: float | None,
) -> float | None:
    """250 日区间位置，截断到 0–100。高低点无效时返回 None。"""
    if last_price is None or high is None or low is None:
        return None
    if high <= low:
        return None
    raw = (last_price - low) / (high - low) * 100
    return max(0.0, min(100.0, raw))


def mean_or_none(values: list[float]) -> float | None:
    if not values:
        return None
    return sum(values) / len(values)


def draft_cycle_position(
    avg_pos_pct: float | None,
    excess_120d_pct: float | None,
    avg_chg_60d_pct: float | None,
) -> str | None:
    """仅依据价格位置与相对强弱的规则草稿，不是产业周期结论。"""
    if avg_pos_pct is None:
        return None
    if avg_pos_pct < RANGE_LOW_PCT:
        if excess_120d_pct is not None and excess_120d_pct > 0:
            return "回升"
        return "底部"
    if avg_pos_pct > RANGE_HIGH_PCT:
        if avg_chg_60d_pct is not None and avg_chg_60d_pct < 0:
            return "回落"
        return "高位"
    return "中位"


def validate_qualitative(result: Any) -> dict[str, Any] | None:
    if not isinstance(result, dict):
        return None
    if result.get("cycle_position") not in CYCLE_POSITIONS:
        return None
    return result


def _exclude_reason(mark: QuoteMark | None, ctx: dict[str, Any]) -> str | None:
    if mark is None or mark.status == "missing":
        return "missing"
    if not mark.usable:
        return "stale"
    if ctx.get("last_close") is None:
        return "missing"
    return None


def _stock_row(symbol: str, name: str, ctx: dict[str, Any]) -> dict[str, Any]:
    pos = range_position_pct(
        analysis_last_price(ctx),
        ctx.get("high_250d"),
        ctx.get("low_250d"),
    )
    chg_60 = ctx.get("chg_60d_pct")
    chg_120 = ctx.get("chg_120d_pct")
    return {
        "symbol": symbol,
        "name": name,
        "chg_60d_pct": None if chg_60 is None else round(float(chg_60), 1),
        "chg_120d_pct": None if chg_120 is None else round(float(chg_120), 1),
        "pos_in_range_pct": None if pos is None else round(pos, 1),
        "price_basis": ctx.get("price_basis"),
        "last_date": ctx.get("last_date"),
    }


def _benchmark_block(
    ctx: dict[str, Any] | None,
    mark: QuoteMark | None,
) -> dict[str, Any]:
    reason = _exclude_reason(mark, ctx or {})
    usable = reason is None
    chg_60 = (ctx or {}).get("chg_60d_pct") if usable else None
    chg_120 = (ctx or {}).get("chg_120d_pct") if usable else None
    return {
        "symbol": CSI300_SYMBOL,
        "name": CSI300_NAME,
        "usable": usable,
        "exclude_reason": reason,
        "chg_60d_pct": None if chg_60 is None else round(float(chg_60), 1),
        "chg_120d_pct": None if chg_120 is None else round(float(chg_120), 1),
        "last_date": (ctx or {}).get("last_date") if usable else None,
        "source": "tencent:sh000300",
    }


def build_basket_stats(
    industry: str,
    symbols: list[str],
    contexts: dict[str, dict[str, Any]],
    marks: dict[str, QuoteMark],
    names: dict[str, str],
    benchmark_ctx: dict[str, Any] | None = None,
    benchmark_mark: QuoteMark | None = None,
) -> dict[str, Any]:
    stocks: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []
    for symbol in symbols:
        ctx = contexts.get(symbol) or {}
        name = names.get(symbol) or ""
        reason = _exclude_reason(marks.get(symbol), ctx)
        if reason is not None:
            excluded.append(
                {
                    "symbol": symbol,
                    "name": name,
                    "reason": reason,
                    "detail": None if marks.get(symbol) is None else marks[symbol].reason,
                }
            )
            continue
        stocks.append(_stock_row(symbol, name, ctx))

    chg_60_vals = [s["chg_60d_pct"] for s in stocks if s.get("chg_60d_pct") is not None]
    chg_120_vals = [s["chg_120d_pct"] for s in stocks if s.get("chg_120d_pct") is not None]
    pos_vals = [s["pos_in_range_pct"] for s in stocks if s.get("pos_in_range_pct") is not None]
    avg_60 = mean_or_none(chg_60_vals)
    avg_120 = mean_or_none(chg_120_vals)
    avg_pos = mean_or_none(pos_vals)

    benchmark = _benchmark_block(benchmark_ctx, benchmark_mark)
    excess_60 = (
        None
        if avg_60 is None or benchmark["chg_60d_pct"] is None
        else avg_60 - benchmark["chg_60d_pct"]
    )
    excess_120 = (
        None
        if avg_120 is None or benchmark["chg_120d_pct"] is None
        else avg_120 - benchmark["chg_120d_pct"]
    )

    bases = {s.get("price_basis") for s in stocks if s.get("price_basis")}
    if bases == {"qfq"}:
        price_basis = "qfq"
    elif not bases:
        price_basis = None
    elif "qfq" in bases:
        price_basis = "mixed"
    else:
        price_basis = "unadjusted_fallback"

    avg_pos_rounded = None if avg_pos is None else round(avg_pos, 1)
    avg_60_rounded = None if avg_60 is None else round(avg_60, 1)
    avg_120_rounded = None if avg_120 is None else round(avg_120, 1)
    excess_60_rounded = None if excess_60 is None else round(excess_60, 1)
    excess_120_rounded = None if excess_120 is None else round(excess_120, 1)

    return {
        "industry": industry,
        "basket_size": len(symbols),
        "valid_quote_count": len(stocks),
        "excluded": excluded,
        "price_basis": price_basis,
        "avg_chg_60d_pct": avg_60_rounded,
        "avg_chg_120d_pct": avg_120_rounded,
        "avg_pos_in_250d_range_pct": avg_pos_rounded,
        "sample_chg_60d": len(chg_60_vals),
        "sample_chg_120d": len(chg_120_vals),
        "sample_range_pos": len(pos_vals),
        "chg_60d_max_pct": None if not chg_60_vals else round(max(chg_60_vals), 1),
        "chg_60d_min_pct": None if not chg_60_vals else round(min(chg_60_vals), 1),
        "count_range_below_30": sum(1 for p in pos_vals if p < RANGE_LOW_PCT),
        "count_range_above_70": sum(1 for p in pos_vals if p > RANGE_HIGH_PCT),
        "benchmark": benchmark,
        "excess_60d_pct": excess_60_rounded,
        "excess_120d_pct": excess_120_rounded,
        "rule_draft_position": draft_cycle_position(
            avg_pos_rounded, excess_120_rounded, avg_60_rounded
        ),
        "stocks": stocks,
    }
