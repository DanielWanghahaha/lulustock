from datetime import UTC, date, datetime
from decimal import Decimal

from app.config import is_real_tushare_token
from app.domain.quote_freshness import classify_quote
from app.domain.quote_quality import closes_disagree, conflict_dates, continuity_gaps


def test_closes_disagree_allows_small_rounding_and_index_ticks():
    assert closes_disagree(42.52, 42.52) is False
    assert closes_disagree(42.52, 42.53) is False  # 1 分钱
    assert closes_disagree(3987.460, 3987.456) is False
    assert closes_disagree(10.00, 10.50) is True


def test_conflict_dates_only_marks_overlapping_mismatches():
    primary = {date(2026, 12, 18): 10.0, date(2026, 12, 21): 10.2}
    other = {date(2026, 12, 18): 10.0, date(2026, 12, 21): 11.5, date(2026, 12, 17): 9.8}
    assert conflict_dates(primary, other) == {date(2026, 12, 21)}


def test_continuity_gaps_detects_long_hole_but_allows_national_day():
    dates = [
        date(2026, 9, 30),
        date(2026, 10, 9),  # 国庆长假，间隔 9 天
        date(2026, 10, 12),
        date(2026, 11, 2),  # 超过 15 天
    ]
    gaps = continuity_gaps(dates)
    assert gaps == [(date(2026, 10, 12), date(2026, 11, 2), 21)]


def test_conflict_quality_is_unusable_as_current_price():
    mark = classify_quote(
        "600036.SH",
        trade_date=date(2026, 12, 21),
        close=Decimal("42.52"),
        fetched_at=datetime(2026, 12, 21, 8, 40, tzinfo=UTC).replace(tzinfo=None),
        quality="conflict",
        market_as_of=date(2026, 12, 21),
        watermark_fetched_at=datetime(2026, 12, 21, 8, 40),
        now=datetime(2026, 12, 21, 17, 0),
    )
    assert mark.status == "stale"
    assert mark.reason == "bad_quality"
    assert mark.usable is False


def test_placeholder_tushare_token_is_not_treated_as_configured():
    assert is_real_tushare_token("") is False
    assert is_real_tushare_token("可选") is False
    assert is_real_tushare_token("short") is False
    assert is_real_tushare_token("a" * 32) is True
