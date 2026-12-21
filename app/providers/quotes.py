"""日线行情 Provider：腾讯主源，多源回退由 quote_sources 组装。"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Protocol

import httpx

from app.domain.price_adjust import qfq_factor
from app.domain.quote_quality import closes_disagree
from app.providers.http import get_http_client

_TENCENT_FQKLINE = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
_TENCENT_HEADERS = {
    "Referer": "https://gu.qq.com/",
}
TENCENT_BAR_COUNT = 640
RETRY_BACKOFF_BASE = 0.4


@dataclass
class Quote:
    symbol: str
    trade_date: date
    close: float
    source: str
    fetched_at: datetime
    quality: str = "ok"
    source_url: str | None = None
    adj_close: float | None = None
    adj_factor: float | None = None


class QuotesProvider(Protocol):
    source: str

    async def get_daily_closes(self, symbol: str, begin: date, end: date) -> list[Quote]: ...


def utc_now_naive() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _tencent_code(symbol: str) -> str | None:
    code, _, suffix = symbol.partition(".")
    if suffix in ("SH", "SZ"):
        return f"{suffix.lower()}{code}"
    return None  # BJ 暂不支持


def market_code(symbol: str) -> str | None:
    """沪深代码转成 sh600036 / sz000001；北交所暂不支持。"""
    return _tencent_code(symbol)


def parse_kline_closes(rows: list) -> dict[date, float]:
    """解析腾讯日 K：[日期, 开, 收, 高, 低, 量]。"""
    closes: dict[date, float] = {}
    for row in rows or []:
        try:
            d = date.fromisoformat(row[0])
            close = float(row[2])
        except (ValueError, IndexError, TypeError):
            continue
        if close > 0:
            closes[d] = close
    return closes


def extract_kline_rows(node: dict, adjust: str) -> list:
    """复权请求优先取 qfqday/hfqday；从未除权的标的可能只返回 day。"""
    if not isinstance(node, dict):
        return []
    if adjust:
        keyed = node.get(f"{adjust}day")
        if isinstance(keyed, list):
            return keyed
    rows = node.get("day")
    return rows if isinstance(rows, list) else []


def merge_raw_and_adjusted(
    symbol: str,
    raw_closes: dict[date, float],
    adj_closes: dict[date, float],
    *,
    source: str,
    fetched_at: datetime,
    source_url: str | None,
    begin: date,
    end: date,
) -> list[Quote]:
    quotes: list[Quote] = []
    for d in sorted(raw_closes):
        if not (begin <= d <= end):
            continue
        close = raw_closes[d]
        adj = adj_closes.get(d)
        if adj is None and adj_closes:
            # 有复权序列但缺当日：不用未复权价冒充。
            adj_close = None
            factor = None
        elif adj is None:
            adj_close = close
            factor = 1.0
        else:
            adj_close = adj
            factor_dec = qfq_factor(Decimal(str(close)), Decimal(str(adj)))
            factor = float(factor_dec) if factor_dec is not None else None
        quotes.append(
            Quote(
                symbol=symbol,
                trade_date=d,
                close=close,
                source=source,
                fetched_at=fetched_at,
                source_url=source_url,
                adj_close=adj_close,
                adj_factor=factor,
            )
        )
    return quotes


def normalize_quotes(quotes: list[Quote], begin: date, end: date) -> list[Quote]:
    """过滤无效收盘、窗口外日期，并按交易日去重；同日收盘冲突则标记 conflict。"""
    by_date: dict[date, Quote] = {}
    for quote in quotes:
        if quote.close <= 0 or not (begin <= quote.trade_date <= end):
            continue
        previous = by_date.get(quote.trade_date)
        if previous is None:
            by_date[quote.trade_date] = quote
            continue
        if closes_disagree(previous.close, quote.close):
            by_date[quote.trade_date] = replace(quote, quality="conflict")
    return [by_date[d] for d in sorted(by_date)]


def apply_quality(quotes: list[Quote], conflicted: set[date]) -> list[Quote]:
    if not conflicted:
        return quotes
    return [
        replace(quote, quality="conflict") if quote.trade_date in conflicted else quote
        for quote in quotes
    ]


class TencentProvider:
    """腾讯公开日 K：未复权收盘用于现价，前复权收盘用于历史分析。"""

    source = "tencent"

    def __init__(self, client: httpx.AsyncClient | None = None) -> None:
        self._client = client

    def _http(self) -> httpx.AsyncClient:
        return self._client or get_http_client()

    async def _fetch_node(self, client: httpx.AsyncClient, code: str, adjust: str) -> tuple[dict, str]:
        param = f"{code},day,,,{TENCENT_BAR_COUNT},{adjust}"
        url = f"{_TENCENT_FQKLINE}?param={param}"
        resp = await client.get(url, headers=_TENCENT_HEADERS)
        resp.raise_for_status()
        payload = resp.json()
        node = (payload.get("data") or {}).get(code) or {}
        return node if isinstance(node, dict) else {}, url

    async def get_daily_closes(self, symbol: str, begin: date, end: date) -> list[Quote]:
        code = _tencent_code(symbol)
        if code is None:
            return []
        client = self._http()
        raw_node, raw_url = await self._fetch_node(client, code, "")
        adj_node, adj_url = await self._fetch_node(client, code, "qfq")
        raw_closes = parse_kline_closes(extract_kline_rows(raw_node, ""))
        adj_rows = extract_kline_rows(adj_node, "qfq")
        adj_closes = parse_kline_closes(adj_rows)
        # 从未除权或指数请求时，复权接口可能只给 day，且与未复权一致。
        if not adj_closes:
            adj_closes = dict(raw_closes)
        return merge_raw_and_adjusted(
            symbol,
            raw_closes,
            adj_closes,
            source=self.source,
            fetched_at=utc_now_naive(),
            source_url=adj_url or raw_url,
            begin=begin,
            end=end,
        )


async def retry_backoff(attempt: int, base: float = RETRY_BACKOFF_BASE) -> None:
    await asyncio.sleep(base * (2**attempt))


async def fetch_closes_with_retry(
    provider: QuotesProvider, symbol: str, begin: date, end: date, retries: int = 2
) -> list[Quote]:
    if getattr(provider, "handles_retries", False):
        return await provider.get_daily_closes(symbol, begin, end)
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        try:
            return await provider.get_daily_closes(symbol, begin, end)
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if attempt < retries:
                await retry_backoff(attempt)
    raise RuntimeError(f"行情获取失败 {symbol}: {last_exc}")


def get_default_provider():
    from app.providers.quote_sources import build_default_provider

    return build_default_provider()
