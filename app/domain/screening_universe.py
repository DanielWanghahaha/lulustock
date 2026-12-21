"""筛选宇宙：排除 ST/退市与北交所，并用非纯低估值预排序扩大财务评分样本。"""
from __future__ import annotations

from typing import Any, Iterable, Protocol

FINANCIAL_ENRICH_N = 60
DIVIDEND_FETCH_CAP = 120
VALUE_CHEAP_SLOTS = 20
VALUE_LARGE_SLOTS = 20


class Screenable(Protocol):
    symbol: str
    name: str
    market: str
    pe: Any
    pb: Any
    mktcap_yi: Any


def _as_float(value: Any) -> float | None:
    if value in (None, "", "-"):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def normalize_security_name(name: str | None) -> str:
    text = (name or "").strip().upper()
    return text.replace(" ", "").replace("＊", "*").replace("ＳＴ", "ST")


def is_st_or_delisting_name(name: str | None) -> bool:
    """名称含 ST / *ST / 退市标记则视为风险证券。"""
    raw = name or ""
    normalized = normalize_security_name(raw)
    return "ST" in normalized or "退" in raw


def is_unsupported_screening_market(symbol: str | None, market: str | None = None) -> bool:
    suffix = (symbol or "").rsplit(".", 1)[-1].upper() if symbol and "." in symbol else ""
    mkt = (market or "").upper()
    return suffix == "BJ" or mkt == "BJ"


def screening_exclude_reason(
    symbol: str | None, name: str | None, market: str | None = None
) -> str | None:
    if is_unsupported_screening_market(symbol, market):
        return "北交所暂不支持财务与行情"
    if is_st_or_delisting_name(name):
        return "ST或退市风险"
    return None


def is_screening_eligible(row: Screenable) -> bool:
    return screening_exclude_reason(row.symbol, row.name, getattr(row, "market", None)) is None


def filter_screening_universe(rows: Iterable[Screenable]) -> list[Screenable]:
    return [row for row in rows if is_screening_eligible(row)]


def _rank_map(rows: list[Screenable], key_fn, *, higher_better: bool) -> dict[str, float]:
    def sort_key(row: Screenable) -> tuple:
        value = key_fn(row)
        missing = value is None
        numeric = 0.0 if value is None else float(value)
        ordered = -numeric if higher_better else numeric
        return (missing, ordered, row.symbol)

    ordered = sorted(rows, key=sort_key)
    denom = max(len(ordered) - 1, 1)
    return {row.symbol: index / denom for index, row in enumerate(ordered)}


def composite_rank(
    rows: list[Screenable],
    weights: tuple[tuple[str, bool, float], ...],
) -> list[Screenable]:
    """按字段百分位加权。weights 项为 (字段, 越高越好, 权重)。"""
    if not rows:
        return []
    key_fns = {
        "pe": lambda row: _as_float(row.pe),
        "pb": lambda row: _as_float(row.pb),
        "mktcap_yi": lambda row: _as_float(row.mktcap_yi),
    }
    parts: list[tuple[dict[str, float], float]] = []
    for field, higher_better, weight in weights:
        parts.append((_rank_map(rows, key_fns[field], higher_better=higher_better), weight))

    def score(row: Screenable) -> tuple:
        total = sum(rank[row.symbol] * weight for rank, weight in parts)
        cap = _as_float(row.mktcap_yi) or 0.0
        return (total, -cap, row.symbol)

    return sorted(rows, key=score)


VALUE_COMPOSITE_WEIGHTS = (("pe", False, 0.40), ("pb", False, 0.20), ("mktcap_yi", True, 0.40))
DIVIDEND_COMPOSITE_WEIGHTS = (("pb", False, 0.35), ("pe", False, 0.25), ("mktcap_yi", True, 0.40))


def select_value_enrichment_candidates(
    rows: Iterable[Screenable], n: int = FINANCIAL_ENRICH_N
) -> list[Screenable]:
    """价值池分层取样：低估值、大市值、综合预排序各留一部分。"""
    eligible = filter_screening_universe(rows)
    if n <= 0:
        return []
    if len(eligible) <= n:
        return list(eligible)

    cheap_n = min(VALUE_CHEAP_SLOTS, n)
    large_n = min(VALUE_LARGE_SLOTS, max(n - cheap_n, 0))

    by_pe = sorted(
        eligible,
        key=lambda row: (
            _as_float(row.pe) is None,
            _as_float(row.pe) or 0.0,
            -(_as_float(row.mktcap_yi) or 0.0),
            row.symbol,
        ),
    )
    selected: list[Screenable] = []
    seen: set[str] = set()
    for row in by_pe:
        selected.append(row)
        seen.add(row.symbol)
        if len(selected) >= cheap_n:
            break

    by_cap = sorted(
        eligible,
        key=lambda row: (
            -(_as_float(row.mktcap_yi) or 0.0),
            _as_float(row.pe) or 99.0,
            row.symbol,
        ),
    )
    large_added = 0
    for row in by_cap:
        if row.symbol in seen:
            continue
        selected.append(row)
        seen.add(row.symbol)
        large_added += 1
        if large_added >= large_n:
            break

    rest = [row for row in eligible if row.symbol not in seen]
    for row in composite_rank(rest, VALUE_COMPOSITE_WEIGHTS):
        if len(selected) >= n:
            break
        selected.append(row)
        seen.add(row.symbol)
    return selected[:n]


def select_dividend_fetch_universe(
    rows: Iterable[Screenable], cap: int = DIVIDEND_FETCH_CAP
) -> list[Screenable]:
    """红利估值合格样本通常不大，优先全取；超过上限时用 PB/PE/市值综合排序截断。"""
    eligible = filter_screening_universe(rows)
    if cap <= 0:
        return []
    if len(eligible) <= cap:
        return list(eligible)
    return composite_rank(eligible, DIVIDEND_COMPOSITE_WEIGHTS)[:cap]


def select_fallback_enrichment_candidates(
    rows: Iterable[Screenable], n: int = FINANCIAL_ENRICH_N
) -> list[Screenable]:
    """分红数据源大面积失败时，用 PB/PE/市值综合预排序取约 60 只。"""
    eligible = filter_screening_universe(rows)
    if n <= 0:
        return []
    if len(eligible) <= n:
        return list(eligible)
    return composite_rank(eligible, DIVIDEND_COMPOSITE_WEIGHTS)[:n]
