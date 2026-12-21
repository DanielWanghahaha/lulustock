"""日线质量检查：去重排序、收盘价交叉比对、日期连续性。"""
from __future__ import annotations

import itertools
from datetime import date

CLOSE_ABS_TOL = 0.02
CLOSE_REL_TOL = 0.002
# 覆盖春节、国庆等长假；更大的缺口记为连续性问题，但不把停牌误判成冲突。
MAX_CALENDAR_GAP_DAYS = 15


def closes_disagree(
    left: float,
    right: float,
    *,
    abs_tol: float = CLOSE_ABS_TOL,
    rel_tol: float = CLOSE_REL_TOL,
) -> bool:
    """绝对误差不超过 2 分钱视为一致，兼容指数源之间的四舍五入差。"""
    diff = abs(left - right)
    if diff <= abs_tol:
        return False
    scale = max(abs(left), abs(right), 1e-9)
    return (diff / scale) > rel_tol


def conflict_dates(
    primary: dict[date, float],
    other: dict[date, float],
    *,
    abs_tol: float = CLOSE_ABS_TOL,
    rel_tol: float = CLOSE_REL_TOL,
) -> set[date]:
    overlap = primary.keys() & other.keys()
    return {
        d
        for d in overlap
        if closes_disagree(primary[d], other[d], abs_tol=abs_tol, rel_tol=rel_tol)
    }


def continuity_gaps(
    dates: list[date],
    *,
    max_gap_days: int = MAX_CALENDAR_GAP_DAYS,
) -> list[tuple[date, date, int]]:
    """返回相邻交易日之间超过阈值的日历缺口（前一日, 后一日, 间隔天数）。"""
    ordered = sorted(set(dates))
    gaps: list[tuple[date, date, int]] = []
    for prev, cur in itertools.pairwise(ordered):
        gap = (cur - prev).days
        if gap > max_gap_days:
            gaps.append((prev, cur, gap))
    return gaps


def unique_sorted_dates(dates: list[date]) -> list[date]:
    return sorted(set(dates))
