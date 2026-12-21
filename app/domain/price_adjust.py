"""复权价格：历史收益/均线用前复权序列，观察价位按公司行为换算到当前股本口径。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from typing import Iterable, Sequence

ZERO = Decimal("0")
ONE = Decimal("1")
PRICE_QUANT = Decimal("0.000001")
REL_TOL = Decimal("0.0005")
ABS_TOL = Decimal("0.000001")


def qfq_factor(close: Decimal, adj_close: Decimal | None) -> Decimal | None:
    if adj_close is None or close == 0:
        return None
    return (adj_close / close).quantize(Decimal("0.0000000001"))


@dataclass(frozen=True)
class PriceBar:
    trade_date: date
    close: Decimal
    adj_close: Decimal | None = None


@dataclass(frozen=True)
class AffineAdjust:
    """当前前复权口径：adj ≈ scale * raw + offset。"""

    scale: Decimal
    offset: Decimal

    def apply(self, price: Decimal) -> Decimal:
        return (self.scale * price + self.offset).quantize(PRICE_QUANT, rounding=ROUND_HALF_UP)

    @property
    def is_identity(self) -> bool:
        return abs(self.scale - ONE) <= REL_TOL and abs(self.offset) <= Decimal("0.0001")


def _nearly_equal(a: Decimal, b: Decimal, rel: Decimal = REL_TOL, abs_tol: Decimal = ABS_TOL) -> bool:
    diff = abs(a - b)
    return diff <= abs_tol or diff <= rel * max(abs(a), abs(b), ONE)


def infer_affine_adjust(bars: Sequence[PriceBar]) -> AffineAdjust | None:
    """用同一股本口径下的未复权/前复权点拟合换算。点不足时返回 None。"""
    points = [(b.close, b.adj_close) for b in bars if b.adj_close is not None]
    if not points:
        return None
    if all(_nearly_equal(raw, adj) for raw, adj in points):
        return AffineAdjust(ONE, ZERO)

    deltas = [raw - adj for raw, adj in points]
    ratios = [adj / raw for raw, adj in points if raw != 0]
    delta_span = max(deltas) - min(deltas)
    ratio_span = (max(ratios) - min(ratios)) if ratios else ZERO
    median_delta = sorted(deltas)[len(deltas) // 2]
    median_ratio = sorted(ratios)[len(ratios) // 2] if ratios else ONE

    additive = delta_span <= max(Decimal("0.02"), abs(median_delta) * Decimal("0.02"))
    multiplicative = bool(ratios) and ratio_span <= max(Decimal("0.0005"), abs(median_ratio) * Decimal("0.002"))
    # 现金分红：腾讯前复权对历史价做近似恒定减法。
    if additive and not multiplicative:
        return AffineAdjust(ONE, (-median_delta).quantize(PRICE_QUANT, rounding=ROUND_HALF_UP))
    # 送转/拆股：比例近似恒定。
    if multiplicative and not additive:
        return AffineAdjust(median_ratio.quantize(Decimal("0.0000000001")), ZERO)

    distinct: list[tuple[Decimal, Decimal]] = []
    seen: set[Decimal] = set()
    for raw, adj in points:
        if raw in seen:
            continue
        seen.add(raw)
        distinct.append((raw, adj))
        if len(distinct) >= 2:
            break
    if len(distinct) < 2:
        raw, adj = points[-1]
        if raw == 0:
            return None
        ratio = adj / raw
        # 单点无法同时确定斜率与截距：接近整数拆股比例时按比例，否则按现金分红减法。
        split_like = abs(ratio - ratio.quantize(Decimal("0.1"))) <= Decimal("0.02") and abs(ratio - ONE) > Decimal("0.05")
        if split_like:
            return AffineAdjust(ratio.quantize(Decimal("0.0000000001")), ZERO)
        return AffineAdjust(ONE, (adj - raw).quantize(PRICE_QUANT, rounding=ROUND_HALF_UP))

    (x1, y1), (x2, y2) = distinct[0], distinct[1]
    if x1 == x2:
        return None
    scale = (y2 - y1) / (x2 - x1)
    offset = y1 - scale * x1
    return AffineAdjust(
        scale.quantize(Decimal("0.0000000001"), rounding=ROUND_HALF_UP),
        offset.quantize(PRICE_QUANT, rounding=ROUND_HALF_UP),
    )


def _mapping_consistent(bars: Sequence[PriceBar]) -> bool:
    points = [(b.close, b.adj_close) for b in bars if b.adj_close is not None]
    if len(points) <= 1:
        return True
    if all(_nearly_equal(raw, adj) for raw, adj in points):
        return True
    deltas = [raw - adj for raw, adj in points]
    ratios = [adj / raw for raw, adj in points if raw != 0]
    if max(deltas) - min(deltas) <= Decimal("0.02"):
        return True
    if ratios and max(ratios) - min(ratios) <= Decimal("0.0005"):
        return True
    distinct_raw = {raw for raw, _ in points}
    if len(distinct_raw) < 3:
        if len(bars) != 2 or bars[0].adj_close is None or bars[1].adj_close is None:
            return False
        gap_days = abs((bars[1].trade_date - bars[0].trade_date).days)
        id0 = _nearly_equal(bars[0].close, bars[0].adj_close)
        id1 = _nearly_equal(bars[1].close, bars[1].adj_close)
        return gap_days <= 15 and id0 == id1
    transform = infer_affine_adjust(bars)
    if transform is None:
        return False
    return all(
        b.adj_close is not None and abs(transform.apply(b.close) - b.adj_close) <= Decimal("0.03")
        for b in bars
    )


def basis_cohort(bars: Sequence[PriceBar], set_date: date | None) -> list[PriceBar]:
    """取设定日及之前、且与设定日同一股本口径的行情，用来推断其后发生的除权换算。"""
    ordered = sorted((b for b in bars if b.adj_close is not None), key=lambda b: b.trade_date)
    eligible = [b for b in ordered if set_date is None or b.trade_date <= set_date]
    if not eligible:
        return []
    cohort = [eligible[-1]]
    for bar in reversed(eligible[:-1]):
        trial = [bar, *cohort]
        if not _mapping_consistent(trial):
            break
        cohort = trial
    return cohort


def convert_threshold(
    threshold: Decimal | None,
    bars: Sequence[PriceBar],
    set_date: date | None,
) -> Decimal | None:
    """把设定日的成交价阈值换算到当前前复权/现价口径。"""
    if threshold is None:
        return None
    if not bars:
        return threshold
    transform = infer_affine_adjust(basis_cohort(bars, set_date))
    if transform is None or transform.is_identity:
        return threshold
    converted = transform.apply(threshold)
    return converted if converted > 0 else threshold


def bars_from_rows(rows: Iterable[tuple[date, Decimal, Decimal | None]]) -> list[PriceBar]:
    return [PriceBar(trade_date=d, close=close, adj_close=adj) for d, close, adj in rows]


def compute_price_stats(
    bars: Sequence[PriceBar],
    *,
    symbol: str,
) -> dict:
    """last_close 保持未复权成交价；涨跌幅、均线、区间高低用前复权。"""
    if not bars:
        return {}
    ordered = sorted(bars, key=lambda b: b.trade_date)
    last = ordered[-1]
    adj_ready = all(b.adj_close is not None for b in ordered)
    series = [b.adj_close if adj_ready else b.close for b in ordered]
    last_analysis = series[-1]

    def chg(n: int) -> float | None:
        if len(series) > n:
            base = series[-1 - n]
            return float((last_analysis / base - 1) * 100) if base else None
        return None

    def ma(n: int) -> float | None:
        if len(series) >= n:
            return float(sum(series[-n:]) / n)
        return None

    return {
        "symbol": symbol,
        "last_date": last.trade_date.isoformat(),
        "last_close": float(last.close),
        "last_close_adj": float(last.adj_close) if last.adj_close is not None else None,
        "high_250d": float(max(series)),
        "low_250d": float(min(series)),
        "chg_20d_pct": chg(20),
        "chg_60d_pct": chg(60),
        "chg_120d_pct": chg(120),
        "ma20": ma(20),
        "ma60": ma(60),
        "history_points": len(series),
        "price_basis": "qfq" if adj_ready else "unadjusted_fallback",
        "adjust_ready": adj_ready,
    }
