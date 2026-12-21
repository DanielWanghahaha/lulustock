from datetime import date, datetime, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from app.domain.quote_freshness import (
    QuoteMark,
    classify_quote,
    last_required_refresh,
    partition_symbols,
    refresh_overdue,
    usable_closes,
)

SH = ZoneInfo("Asia/Shanghai")


def _sh(year, month, day, hour, minute=0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=SH)


def _utc_naive_from_sh(ts: datetime) -> datetime:
    return ts.astimezone(timezone.utc).replace(tzinfo=None)


def test_last_required_refresh_weekday_windows():
    assert last_required_refresh(_sh(2026, 12, 18, 16, 0)) == _sh(2026, 12, 18, 15, 30)  # Friday after close
    assert last_required_refresh(_sh(2026, 12, 18, 15, 0)) == _sh(2026, 12, 17, 15, 30)  # Friday before buffer
    assert last_required_refresh(_sh(2026, 12, 19, 10, 0)) == _sh(2026, 12, 18, 15, 30)  # Saturday
    assert last_required_refresh(_sh(2026, 12, 21, 10, 0)) == _sh(2026, 12, 18, 15, 30)  # Monday morning
    assert last_required_refresh(_sh(2026, 12, 21, 15, 30)) == _sh(2026, 12, 21, 15, 30)  # Monday after buffer
    assert last_required_refresh(_sh(2026, 12, 21, 15, 29)) == _sh(2026, 12, 18, 15, 30)


def test_friday_close_is_current_on_monday_morning():
    friday_fetch = _utc_naive_from_sh(_sh(2026, 12, 18, 16, 40))
    monday_morning = _sh(2026, 12, 21, 10, 0)
    assert refresh_overdue(friday_fetch, monday_morning) is False
    mark = classify_quote(
        "600036.SH",
        trade_date=date(2026, 12, 18),
        close=Decimal("32.50"),
        fetched_at=friday_fetch,
        quality="ok",
        market_as_of=date(2026, 12, 18),
        watermark_fetched_at=friday_fetch,
        now=monday_morning,
    )
    assert mark.status == "ok"
    assert mark.usable is True


def test_failed_refresh_after_monday_close_marks_friday_price_stale():
    friday_fetch = _utc_naive_from_sh(_sh(2026, 12, 18, 16, 40))
    monday_evening = _sh(2026, 12, 21, 17, 0)
    assert refresh_overdue(friday_fetch, monday_evening) is True
    mark = classify_quote(
        "600036.SH",
        trade_date=date(2026, 12, 18),
        close=Decimal("32.50"),
        fetched_at=friday_fetch,
        quality="ok",
        market_as_of=date(2026, 12, 18),
        watermark_fetched_at=friday_fetch,
        now=monday_evening,
    )
    assert mark.status == "stale"
    assert mark.reason == "refresh_overdue"
    assert mark.usable is False


def test_holiday_successful_fetch_keeps_last_session_close_current():
    monday_fetch = _utc_naive_from_sh(_sh(2026, 12, 21, 16, 40))
    monday_evening = _sh(2026, 12, 21, 17, 0)
    mark = classify_quote(
        "600036.SH",
        trade_date=date(2026, 12, 18),
        close=Decimal("32.50"),
        fetched_at=monday_fetch,
        quality="ok",
        market_as_of=date(2026, 12, 18),
        watermark_fetched_at=monday_fetch,
        now=monday_evening,
    )
    assert mark.status == "ok"


def test_suspended_or_lagging_symbol_is_stale_when_peers_have_newer_session():
    fetch = _utc_naive_from_sh(_sh(2026, 12, 21, 16, 40))
    mark = classify_quote(
        "000001.SZ",
        trade_date=date(2026, 12, 17),
        close=Decimal("11.20"),
        fetched_at=fetch,
        quality="ok",
        market_as_of=date(2026, 12, 21),
        watermark_fetched_at=fetch,
        now=_sh(2026, 12, 21, 17, 0),
    )
    assert mark.status == "stale"
    assert mark.reason == "behind_market"


def test_partial_holiday_fetch_failure_uses_fetch_lag():
    peer_fetch = _utc_naive_from_sh(_sh(2026, 12, 21, 16, 40))
    failed_fetch = _utc_naive_from_sh(_sh(2026, 12, 18, 16, 40))
    mark = classify_quote(
        "000001.SZ",
        trade_date=date(2026, 12, 18),
        close=Decimal("11.20"),
        fetched_at=failed_fetch,
        quality="ok",
        market_as_of=date(2026, 12, 18),
        watermark_fetched_at=peer_fetch,
        now=_sh(2026, 12, 21, 17, 0),
    )
    assert mark.status == "stale"
    assert mark.reason == "fetch_lag"


def test_weekend_research_refresh_does_not_stale_friday_holdings():
    friday_fetch = _utc_naive_from_sh(_sh(2026, 12, 18, 16, 40))
    monday_research = _utc_naive_from_sh(_sh(2026, 12, 21, 10, 0))
    mark = classify_quote(
        "600036.SH",
        trade_date=date(2026, 12, 18),
        close=Decimal("32.50"),
        fetched_at=friday_fetch,
        quality="ok",
        market_as_of=date(2026, 12, 18),
        watermark_fetched_at=monday_research,
        now=_sh(2026, 12, 21, 10, 30),
    )
    assert mark.status == "ok"


def test_missing_and_bad_quality():
    missing = classify_quote(
        "600036.SH",
        trade_date=None,
        close=None,
        fetched_at=None,
        quality=None,
        market_as_of=date(2026, 12, 18),
        watermark_fetched_at=None,
        now=_sh(2026, 12, 21, 10, 0),
    )
    assert missing.status == "missing"
    bad = classify_quote(
        "600036.SH",
        trade_date=date(2026, 12, 18),
        close=Decimal("32.50"),
        fetched_at=_utc_naive_from_sh(_sh(2026, 12, 18, 16, 40)),
        quality="conflict",
        market_as_of=date(2026, 12, 18),
        watermark_fetched_at=_utc_naive_from_sh(_sh(2026, 12, 18, 16, 40)),
        now=_sh(2026, 12, 21, 10, 0),
    )
    assert bad.status == "stale"
    assert bad.reason == "bad_quality"


def test_usable_closes_excludes_stale_and_missing():
    marks = {
        "AAA.SH": QuoteMark("AAA.SH", date(2026, 12, 18), Decimal("10"), None, "ok", "ok"),
        "BBB.SH": QuoteMark("BBB.SH", date(2026, 12, 10), Decimal("8"), None, "ok", "stale", "behind_market"),
        "CCC.SH": QuoteMark("CCC.SH", None, None, None, None, "missing", "missing"),
    }
    assert usable_closes(marks) == {"AAA.SH": (date(2026, 12, 18), Decimal("10"))}
    missing, stale = partition_symbols(["AAA.SH", "BBB.SH", "CCC.SH", "DDD.SH"], marks)
    assert missing == ["CCC.SH", "DDD.SH"]
    assert stale == ["BBB.SH"]
