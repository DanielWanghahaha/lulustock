"""行业权重与周期仓：用可用收盘价相对净值计算，未知行业单独列出。"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from app.domain.industry import cyclical_sleeve, is_cyclical, resolve_industry

ZERO = Decimal("0")
DEFAULT_MAX_INDUSTRY_WEIGHT = Decimal("0.25")
DEFAULT_MAX_INDUSTRY_WEIGHT_RED = Decimal("0.35")
DEFAULT_MAX_CYCLICAL_WEIGHT = Decimal("0.15")
DEFAULT_MAX_TOP2_INDUSTRY_WEIGHT = Decimal("0.45")


@dataclass(frozen=True)
class HoldingIndustry:
    symbol: str
    industry: str | None
    em2016: str | None = None
    cyclical: bool = False
    sleeve: str | None = None


@dataclass
class IndustryExposure:
    industry_values: dict[str, Decimal] = field(default_factory=dict)
    industry_weights: dict[str, Decimal] = field(default_factory=dict)
    cyclical_value: Decimal = ZERO
    cyclical_weight: Decimal = ZERO
    cyclical_sleeve_values: dict[str, Decimal] = field(default_factory=dict)
    cyclical_sleeve_weights: dict[str, Decimal] = field(default_factory=dict)
    unknown_symbols: list[str] = field(default_factory=list)
    unknown_value: Decimal = ZERO
    unknown_weight: Decimal = ZERO
    classified_value: Decimal = ZERO


@dataclass(frozen=True)
class ExposureFinding:
    level: str
    code: str
    message: str


def parse_limit(limits: dict | None, key: str, default: Decimal) -> Decimal:
    raw = (limits or {}).get(key, default)
    try:
        value = Decimal(str(raw))
    except Exception:  # noqa: BLE001
        return default
    if value <= 0:
        return default
    return value


def classify_holding(
    symbol: str,
    *,
    industry_name: str | None = None,
    em2016: str | None = None,
) -> HoldingIndustry:
    industry = resolve_industry(symbol, em2016=em2016, stored_name=industry_name)
    cyclical = bool(industry) and is_cyclical(em2016=em2016, industry_name=industry)
    sleeve = cyclical_sleeve(em2016=em2016, industry_name=industry) if cyclical else None
    return HoldingIndustry(
        symbol=symbol,
        industry=industry,
        em2016=em2016,
        cyclical=cyclical,
        sleeve=sleeve,
    )


def compute_industry_exposure(
    holdings: list[tuple[str, Decimal]],
    classifications: dict[str, HoldingIndustry],
    nav: Decimal,
) -> IndustryExposure:
    """holdings: (symbol, market_value)。nav 必须为完整口径净值。"""
    exposure = IndustryExposure()
    if nav <= 0:
        return exposure
    for symbol, value in holdings:
        info = classifications.get(symbol) or classify_holding(symbol)
        industry = info.industry
        if not industry:
            exposure.unknown_symbols.append(symbol)
            exposure.unknown_value += value
            continue
        exposure.classified_value += value
        exposure.industry_values[industry] = exposure.industry_values.get(industry, ZERO) + value
        if info.cyclical:
            exposure.cyclical_value += value
            sleeve = info.sleeve or industry
            exposure.cyclical_sleeve_values[sleeve] = (
                exposure.cyclical_sleeve_values.get(sleeve, ZERO) + value
            )
    for industry, value in exposure.industry_values.items():
        exposure.industry_weights[industry] = value / nav
    for sleeve, value in exposure.cyclical_sleeve_values.items():
        exposure.cyclical_sleeve_weights[sleeve] = value / nav
    exposure.unknown_weight = exposure.unknown_value / nav
    exposure.cyclical_weight = exposure.cyclical_value / nav
    exposure.unknown_symbols.sort()
    return exposure


def _pct(weight: Decimal) -> str:
    return f"{(weight * 100):.1f}%"


def _limit_pct(limit: Decimal) -> str:
    quantized = (limit * 100).quantize(Decimal("1"))
    if limit * 100 == quantized:
        return f"{quantized:.0f}%"
    return f"{(limit * 100):.1f}%"


def evaluate_industry_limits(
    exposure: IndustryExposure,
    limits: dict | None,
    *,
    names: dict[str, str] | None = None,
) -> list[ExposureFinding]:
    findings: list[ExposureFinding] = []
    names = names or {}

    def _nm(symbol: str) -> str:
        if names.get(symbol):
            return f"{names[symbol]}({symbol})"
        return symbol

    max_industry = parse_limit(limits, "max_industry_weight", DEFAULT_MAX_INDUSTRY_WEIGHT)
    max_industry_red = parse_limit(limits, "max_industry_weight_red", DEFAULT_MAX_INDUSTRY_WEIGHT_RED)
    if max_industry_red < max_industry:
        max_industry_red = max_industry
    max_cyclical = parse_limit(limits, "max_cyclical_weight", DEFAULT_MAX_CYCLICAL_WEIGHT)
    max_top2 = parse_limit(limits, "max_top2_industry_weight", DEFAULT_MAX_TOP2_INDUSTRY_WEIGHT)

    ranked = sorted(exposure.industry_weights.items(), key=lambda kv: kv[1], reverse=True)
    for industry, weight in ranked:
        if weight >= max_industry_red:
            findings.append(
                ExposureFinding(
                    "red",
                    "R02",
                    f"行业集中度严重超限：{industry} 仓位 {_pct(weight)} ≥ {_limit_pct(max_industry_red)}"
                    f"（暂停使超限加重的新增建议）",
                )
            )
        elif weight > max_industry:
            findings.append(
                ExposureFinding(
                    "yellow",
                    "R02",
                    f"行业集中度超限：{industry} 仓位 {_pct(weight)} > 上限 {_limit_pct(max_industry)}"
                    f"（暂停使超限加重的新增建议）",
                )
            )

    if len(ranked) >= 2:
        top2_weight = ranked[0][1] + ranked[1][1]
        if top2_weight > max_top2:
            findings.append(
                ExposureFinding(
                    "yellow",
                    "R09",
                    f"行业合计集中：{ranked[0][0]}+{ranked[1][0]} 合计 {_pct(top2_weight)}"
                    f" > {_limit_pct(max_top2)}",
                )
            )

    if exposure.cyclical_weight > max_cyclical:
        sleeve_txt = "、".join(
            f"{name} {_pct(weight)}"
            for name, weight in sorted(
                exposure.cyclical_sleeve_weights.items(),
                key=lambda kv: kv[1],
                reverse=True,
            )
        )
        detail = f"（{sleeve_txt}）" if sleeve_txt else ""
        findings.append(
            ExposureFinding(
                "yellow",
                "R03",
                f"周期仓超限：周期仓 {_pct(exposure.cyclical_weight)} > 上限 {_limit_pct(max_cyclical)}{detail}",
            )
        )

    if exposure.unknown_symbols:
        listed = "、".join(_nm(s) for s in exposure.unknown_symbols)
        weight_note = ""
        if exposure.unknown_weight > 0:
            weight_note = f"，合计 {_pct(exposure.unknown_weight)} 净值"
        findings.append(
            ExposureFinding(
                "yellow",
                "R12",
                f"行业分类缺失：{listed}{weight_note}。未知行业不计入任一行业桶，"
                f"行业集中度与周期仓可能被低估",
            )
        )
    return findings
