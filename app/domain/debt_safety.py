"""负债安全分：按机构类型使用单调曲线，负债越高得分不升。"""
from __future__ import annotations

from app.domain.financial_institutions import InstitutionKind, classify_institution

MAX_DEBT_SCORE = 15.0

# (满分上限, 零分起点)。银行/保险/券商杠杆是牌照业务结构，阈值高于工商业。
DEBT_CURVES: dict[InstitutionKind, tuple[float, float]] = {
    "other": (40.0, 70.0),
    "bank": (92.0, 96.0),
    "insurer": (90.0, 94.0),
    "broker": (80.0, 88.0),
}


def debt_safety_score(
    debt: float | None,
    symbol: str,
    *,
    kind: InstitutionKind | None = None,
    industry_text: str | None = None,
) -> float:
    if debt is None:
        return 0.0
    resolved = kind or classify_institution(symbol, industry_text)
    full_at, zero_at = DEBT_CURVES[resolved]
    if debt <= full_at:
        return MAX_DEBT_SCORE
    if debt >= zero_at:
        return 0.0
    return MAX_DEBT_SCORE * (zero_at - debt) / (zero_at - full_at)
