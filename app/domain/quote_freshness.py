"""判断库存收盘价能否当作当前价使用。

交易日历目前由已拉取到的行情日期回填，无法区分节假日与拉取失败。
因此用三类信号判定过期，避免把旧收盘价静默当成现价：

1. 截面落后：该标的最新 trade_date 早于全市场已入库的最近交易日
   （停牌，或部分标的拉取失败而其他标的已更新）。
2. 全市场未刷新：最近一次成功写入的 fetched_at 早于最近一个已过的
   工作日 15:30（Asia/Shanghai）。节假日若拉取成功，fetched_at 会更新，
   不会误判；若全市场拉取失败，则不会把旧价当成已确认的现价。
3. 单标的漏刷新：全库已在最近一个收盘后刷新窗口完成写入，但该标的
   fetched_at 仍停留在该窗口之前（覆盖节假日部分失败：trade_date 相同，
   但失败标的没有新的抓取时间）。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

SHANGHAI = ZoneInfo("Asia/Shanghai")
# A 股 15:00 收盘后，给行情源留出落库缓冲；定时任务在 16:35 运行。
REFRESH_HOUR = 15
REFRESH_MINUTE = 30
UNUSABLE_QUALITIES = frozenset({"stale", "missing", "conflict"})


@dataclass(frozen=True)
class QuoteMark:
    symbol: str
    trade_date: date | None
    close: Decimal | None
    fetched_at: datetime | None
    quality: str | None
    status: str  # ok | stale | missing
    reason: str | None = None  # missing | bad_quality | refresh_overdue | behind_market | fetch_lag

    @property
    def usable(self) -> bool:
        return self.status == "ok" and self.close is not None and self.trade_date is not None


def _to_shanghai(ts: datetime) -> datetime:
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(SHANGHAI)


def last_required_refresh(now: datetime | None = None) -> datetime:
    """最近一个已经过去的工作日 15:30（上海时间）。"""
    now_sh = _to_shanghai(now or datetime.now(timezone.utc))
    today_refresh = now_sh.replace(hour=REFRESH_HOUR, minute=REFRESH_MINUTE, second=0, microsecond=0)
    if now_sh.weekday() < 5 and now_sh >= today_refresh:
        return today_refresh
    day = now_sh.date() - timedelta(days=1)
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return datetime(day.year, day.month, day.day, REFRESH_HOUR, REFRESH_MINUTE, tzinfo=SHANGHAI)


def refresh_overdue(watermark_fetched_at: datetime | None, now: datetime | None = None) -> bool:
    if watermark_fetched_at is None:
        return False
    return _to_shanghai(watermark_fetched_at) < last_required_refresh(now)


def classify_quote(
    symbol: str,
    *,
    trade_date: date | None,
    close: Decimal | None,
    fetched_at: datetime | None,
    quality: str | None,
    market_as_of: date | None,
    watermark_fetched_at: datetime | None,
    now: datetime | None = None,
) -> QuoteMark:
    if trade_date is None or close is None:
        return QuoteMark(symbol, None, None, None, None, "missing", "missing")
    if quality in UNUSABLE_QUALITIES:
        return QuoteMark(symbol, trade_date, close, fetched_at, quality, "stale", "bad_quality")
    if refresh_overdue(watermark_fetched_at, now):
        return QuoteMark(symbol, trade_date, close, fetched_at, quality, "stale", "refresh_overdue")
    if market_as_of is not None and trade_date < market_as_of:
        return QuoteMark(symbol, trade_date, close, fetched_at, quality, "stale", "behind_market")
    if watermark_fetched_at is not None and fetched_at is not None:
        required = last_required_refresh(now)
        if _to_shanghai(watermark_fetched_at) >= required and _to_shanghai(fetched_at) < required:
            return QuoteMark(symbol, trade_date, close, fetched_at, quality, "stale", "fetch_lag")
    return QuoteMark(symbol, trade_date, close, fetched_at, quality, "ok", None)


def usable_closes(marks: dict[str, QuoteMark]) -> dict[str, tuple[date, Decimal]]:
    return {
        symbol: (mark.trade_date, mark.close)
        for symbol, mark in marks.items()
        if mark.usable and mark.trade_date is not None and mark.close is not None
    }


def partition_symbols(symbols: list[str], marks: dict[str, QuoteMark]) -> tuple[list[str], list[str]]:
    missing = [s for s in symbols if marks.get(s) is None or marks[s].status == "missing"]
    stale = [s for s in symbols if marks.get(s) is not None and marks[s].status == "stale"]
    return missing, stale
