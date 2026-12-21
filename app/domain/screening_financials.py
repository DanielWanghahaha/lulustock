"""筛选财务口径：中长期以年报为主，最新一期只做恶化检查。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

ANNUAL_LOOKBACK = 3
PROFIT_YOY_VETO_PCT = -50.0
LOSS_YEARS_VETO = 2


def is_annual_report_date(report_date: str | None) -> bool:
    text = (report_date or "").strip()
    return len(text) >= 10 and text[5:10] == "12-31"


def _as_float(value: Any) -> float | None:
    if value in (None, "", "-"):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def select_annual_reports(rows: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    annuals = [row for row in (rows or []) if is_annual_report_date(str(row.get("report_date") or ""))]
    annuals.sort(key=lambda row: str(row.get("report_date") or ""), reverse=True)
    return annuals


def latest_period(rows: list[dict[str, Any]] | None) -> dict[str, Any] | None:
    items = [row for row in (rows or []) if row.get("report_date")]
    if not items:
        return (rows or [None])[0] if rows else None
    return max(items, key=lambda row: str(row.get("report_date") or ""))


@dataclass
class ScreeningFinancials:
    report_date: str | None = None
    report_basis: str = "missing"  # annual | latest_fallback | missing
    profit_yoy: float | None = None
    revenue_yoy: float | None = None
    roe: float | None = None
    debt_ratio: float | None = None
    ocf_per_share: float | None = None
    net_profit: float | None = None
    latest_report_date: str | None = None
    latest_profit_yoy: float | None = None
    annual_loss_years: int = 0
    annual_years_used: int = 0
    veto: bool = False
    veto_reason: str = ""
    annual_reports: list[dict[str, Any]] = field(default_factory=list)

    @classmethod
    def empty(cls) -> ScreeningFinancials:
        return cls()


def _veto_reason(financials: ScreeningFinancials) -> str:
    reasons: list[str] = []
    if financials.report_basis == "annual":
        if financials.profit_yoy is not None and financials.profit_yoy < PROFIT_YOY_VETO_PCT:
            reasons.append(
                f"年报 {financials.report_date} 净利同比 {financials.profit_yoy:+.1f}%"
            )
        if financials.annual_years_used >= 2 and financials.annual_loss_years >= LOSS_YEARS_VETO:
            reasons.append(
                f"近{financials.annual_years_used}年年报有 {financials.annual_loss_years} 年亏损"
            )
        latest_is_newer = (
            financials.latest_report_date
            and financials.report_date
            and financials.latest_report_date > financials.report_date
        )
        if (
            latest_is_newer
            and financials.latest_profit_yoy is not None
            and financials.latest_profit_yoy < PROFIT_YOY_VETO_PCT
        ):
            reasons.append(
                f"最新一期 {financials.latest_report_date} 净利同比 {financials.latest_profit_yoy:+.1f}%"
            )
    elif financials.profit_yoy is not None and financials.profit_yoy < PROFIT_YOY_VETO_PCT:
        label = financials.report_date or "最近一期"
        reasons.append(f"{label} 净利同比 {financials.profit_yoy:+.1f}%（缺年报，退回最近一期）")
    if not reasons:
        return ""
    return "；".join(reasons) + "（一票否决）"


def build_screening_financials(
    annual_rows: list[dict[str, Any]] | None,
    latest_rows: list[dict[str, Any]] | None = None,
) -> ScreeningFinancials:
    """用最近年报做评分；最新一期若更新，只参与恶化否决。"""
    annuals = select_annual_reports(annual_rows)
    if not annuals:
        annuals = select_annual_reports(latest_rows)
    latest = latest_period(latest_rows) or latest_period(annual_rows)

    snapshot = ScreeningFinancials(
        latest_report_date=str(latest.get("report_date")) if latest and latest.get("report_date") else None,
        latest_profit_yoy=_as_float(latest.get("net_profit_yoy_pct")) if latest else None,
        annual_reports=annuals[:ANNUAL_LOOKBACK],
    )

    primary = annuals[0] if annuals else latest
    if primary is None:
        return snapshot

    snapshot.report_date = str(primary.get("report_date") or "") or None
    snapshot.report_basis = "annual" if annuals else "latest_fallback"
    snapshot.profit_yoy = _as_float(primary.get("net_profit_yoy_pct"))
    snapshot.revenue_yoy = _as_float(primary.get("revenue_yoy_pct"))
    snapshot.roe = _as_float(primary.get("weighted_roe_pct"))
    snapshot.debt_ratio = _as_float(primary.get("debt_ratio_pct"))
    snapshot.ocf_per_share = _as_float(primary.get("ocf_per_share"))
    snapshot.net_profit = _as_float(primary.get("net_profit"))

    window = annuals[:ANNUAL_LOOKBACK]
    snapshot.annual_years_used = len(window)
    snapshot.annual_loss_years = sum(
        1
        for row in window
        if (profit := _as_float(row.get("net_profit"))) is not None and profit < 0
    )
    snapshot.veto_reason = _veto_reason(snapshot)
    snapshot.veto = bool(snapshot.veto_reason)
    return snapshot
