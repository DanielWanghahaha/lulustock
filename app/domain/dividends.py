"""分红记录口径：已实施现金分红、近 12 个月股息率、近 3 年连续性和支付率。"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Iterable

# 东方财富 RPT_SHAREBONUS_DET 的 PRETAX_BONUS_RMB 是每 10 股派息（含税）。
CASH_PER_BOARD_LOT = 10.0
TTM_DAYS = 365
CONTINUITY_YEARS = 3
MIN_DIVIDEND_YIELD_PCT = 3.0
MIN_YEARS_PAID_3Y = 2
MAX_PAYOUT_RATIO_PCT = 100.0


@dataclass(frozen=True)
class DividendEvent:
    report_date: date | None
    ex_date: date | None
    cash_per_10: float
    cash_per_share: float
    progress: str
    eps: float | None
    implemented: bool


@dataclass
class DividendMetrics:
    fetch_ok: bool
    price: float | None = None
    dps_ttm: float | None = None
    dividend_yield_pct: float | None = None
    years_paid_3y: int | None = None
    payout_ratio_pct: float | None = None
    annual_eps: float | None = None
    events: list[DividendEvent] = field(default_factory=list)
    reason: str = ""


def parse_date(value: Any) -> date | None:
    if value in (None, "", "-"):
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        try:
            return datetime.strptime(text[:10], "%Y/%m/%d").date()
        except ValueError:
            return None


def _as_float(value: Any) -> float | None:
    if value in (None, "", "-"):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def is_implemented_progress(progress: str | None) -> bool:
    text = (progress or "").strip()
    return "实施" in text


def parse_dividend_event(row: dict[str, Any]) -> DividendEvent | None:
    cash_per_10 = _as_float(row.get("PRETAX_BONUS_RMB"))
    if cash_per_10 is None:
        cash_per_10 = 0.0
    progress = str(row.get("ASSIGN_PROGRESS") or "")
    ex_date = parse_date(row.get("EX_DIVIDEND_DATE"))
    implemented = bool(cash_per_10 > 0 and ex_date is not None and is_implemented_progress(progress))
    return DividendEvent(
        report_date=parse_date(row.get("REPORT_DATE")),
        ex_date=ex_date,
        cash_per_10=cash_per_10,
        cash_per_share=round(cash_per_10 / CASH_PER_BOARD_LOT, 6),
        progress=progress,
        eps=_as_float(row.get("BASIC_EPS")),
        implemented=implemented,
    )


def parse_dividend_events(rows: Iterable[dict[str, Any]]) -> list[DividendEvent]:
    events: list[DividendEvent] = []
    for row in rows:
        event = parse_dividend_event(row)
        if event is not None:
            events.append(event)
    return events


def trailing_cash_per_share(events: Iterable[DividendEvent], as_of: date) -> float:
    start = as_of - timedelta(days=TTM_DAYS)
    total = 0.0
    for event in events:
        if not event.implemented or event.ex_date is None:
            continue
        if start <= event.ex_date <= as_of:
            total += event.cash_per_share
    return round(total, 6)


def years_paid_in_window(events: Iterable[DividendEvent], as_of: date, years: int = CONTINUITY_YEARS) -> int:
    window = {as_of.year - offset for offset in range(years)}
    paid: set[int] = set()
    for event in events:
        if event.implemented and event.ex_date is not None and event.ex_date.year in window:
            paid.add(event.ex_date.year)
    return len(paid)


def latest_annual_eps(events: Iterable[DividendEvent]) -> tuple[date | None, float | None]:
    annual: list[DividendEvent] = [
        event
        for event in events
        if event.report_date is not None
        and event.report_date.month == 12
        and event.report_date.day == 31
        and event.eps is not None
    ]
    if not annual:
        return None, None
    latest = max(annual, key=lambda event: event.report_date or date.min)
    return latest.report_date, latest.eps


def fiscal_year_cash_per_share(events: Iterable[DividendEvent], fiscal_year: int) -> float:
    total = 0.0
    for event in events:
        if not event.implemented or event.report_date is None:
            continue
        if event.report_date.year == fiscal_year:
            total += event.cash_per_share
    return round(total, 6)


def compute_dividend_metrics(
    rows: Iterable[dict[str, Any]] | None,
    price: float | None,
    as_of: date | None = None,
    *,
    fetch_ok: bool = True,
    reason: str = "",
) -> DividendMetrics:
    as_of = as_of or date.today()
    if not fetch_ok:
        return DividendMetrics(fetch_ok=False, price=price, reason=reason or "分红数据获取失败")

    events = parse_dividend_events(rows or [])
    dps_ttm = trailing_cash_per_share(events, as_of)
    years_paid = years_paid_in_window(events, as_of)
    annual_date, annual_eps = latest_annual_eps(events)
    payout = None
    if annual_date is not None and annual_eps is not None and annual_eps > 0:
        payout = round(fiscal_year_cash_per_share(events, annual_date.year) / annual_eps * 100, 2)

    yield_pct = None
    metric_reason = reason
    if price is not None and price > 0:
        yield_pct = round(dps_ttm / price * 100, 2)
    else:
        metric_reason = metric_reason or "缺少有效现价，无法计算股息率"

    return DividendMetrics(
        fetch_ok=True,
        price=price,
        dps_ttm=dps_ttm,
        dividend_yield_pct=yield_pct,
        years_paid_3y=years_paid,
        payout_ratio_pct=payout,
        annual_eps=annual_eps,
        events=events,
        reason=metric_reason,
    )


def dividend_screen_reject_reason(metrics: DividendMetrics) -> str | None:
    """未通过红利硬条件时返回原因；通过则返回 None。"""
    if not metrics.fetch_ok:
        return metrics.reason or "分红数据获取失败"
    if metrics.dividend_yield_pct is None:
        return metrics.reason or "无法计算股息率"
    if metrics.dividend_yield_pct < MIN_DIVIDEND_YIELD_PCT:
        return f"近12个月股息率 {metrics.dividend_yield_pct:.2f}% < {MIN_DIVIDEND_YIELD_PCT:.0f}%"
    if (metrics.years_paid_3y or 0) < MIN_YEARS_PAID_3Y:
        return f"近{CONTINUITY_YEARS}年仅 {metrics.years_paid_3y or 0} 年现金分红"
    if metrics.annual_eps is not None and metrics.annual_eps <= 0:
        return "最近年报每股收益非正"
    if metrics.payout_ratio_pct is not None and metrics.payout_ratio_pct > MAX_PAYOUT_RATIO_PCT:
        return f"股利支付率 {metrics.payout_ratio_pct:.0f}% > {MAX_PAYOUT_RATIO_PCT:.0f}%"
    return None
