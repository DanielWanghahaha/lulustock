"""多源日线：腾讯主源，失败或空结果时回退到可选 Tushare、新浪、搜狐。"""
from __future__ import annotations

import asyncio
import logging
from datetime import date

import httpx

from app.config import get_settings, is_real_tushare_token
from app.domain.quote_quality import conflict_dates, continuity_gaps
from app.providers.http import get_http_client
from app.providers.quotes import (
    Quote,
    QuotesProvider,
    TencentProvider,
    apply_quality,
    market_code,
    normalize_quotes,
    retry_backoff,
    utc_now_naive,
)

log = logging.getLogger(__name__)

_SINA_KLINE = (
    "https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
    "CN_MarketData.getKLineData"
)
_SINA_HEADERS = {"Referer": "https://finance.sina.com.cn"}
SINA_BAR_COUNT = 640

_SOHU_KLINE = "https://q.stock.sohu.com/hisHq"
_TUSHARE_API = "https://api.tushare.pro"


def parse_sina_closes(rows: list) -> dict[date, float]:
    closes: dict[date, float] = {}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        try:
            d = date.fromisoformat(str(row.get("day", ""))[:10])
            close = float(row["close"])
        except (KeyError, TypeError, ValueError):
            continue
        if close > 0:
            closes[d] = close
    return closes


def parse_sohu_closes(payload: object) -> dict[date, float]:
    closes: dict[date, float] = {}
    if not isinstance(payload, list) or not payload:
        return closes
    node = payload[0] if isinstance(payload[0], dict) else {}
    if node.get("status") not in (0, "0", None):
        return closes
    for row in node.get("hq") or []:
        try:
            d = date.fromisoformat(row[0])
            close = float(row[2])
        except (ValueError, IndexError, TypeError):
            continue
        if close > 0:
            closes[d] = close
    return closes


def parse_tushare_closes(payload: dict) -> dict[date, float]:
    data = payload.get("data") or {}
    fields = data.get("fields") or []
    items = data.get("items") or []
    try:
        date_idx = fields.index("trade_date")
        close_idx = fields.index("close")
    except ValueError:
        return {}
    closes: dict[date, float] = {}
    for item in items:
        try:
            raw_date = str(item[date_idx])
            d = date(int(raw_date[0:4]), int(raw_date[4:6]), int(raw_date[6:8]))
            close = float(item[close_idx])
        except (ValueError, IndexError, TypeError):
            continue
        if close > 0:
            closes[d] = close
    return closes


def _raw_quotes(
    symbol: str,
    closes: dict[date, float],
    *,
    source: str,
    source_url: str | None,
    begin: date,
    end: date,
) -> list[Quote]:
    now = utc_now_naive()
    quotes: list[Quote] = []
    for d in sorted(closes):
        if begin <= d <= end:
            quotes.append(
                Quote(
                    symbol=symbol,
                    trade_date=d,
                    close=closes[d],
                    source=source,
                    fetched_at=now,
                    source_url=source_url,
                    adj_close=None,
                    adj_factor=None,
                )
            )
    return quotes


class SinaProvider:
    """新浪公开日 K，未复权；覆盖沪深股票和常见指数。"""

    source = "sina"

    def __init__(self, client: httpx.AsyncClient | None = None) -> None:
        self._client = client

    def _http(self) -> httpx.AsyncClient:
        return self._client or get_http_client()

    async def get_daily_closes(self, symbol: str, begin: date, end: date) -> list[Quote]:
        code = market_code(symbol)
        if code is None:
            return []
        url = (
            f"{_SINA_KLINE}?symbol={code}&scale=240&ma=no&datalen={SINA_BAR_COUNT}"
        )
        resp = await self._http().get(url, headers=_SINA_HEADERS)
        resp.raise_for_status()
        payload = resp.json()
        if not payload:
            return []
        return _raw_quotes(
            symbol,
            parse_sina_closes(payload if isinstance(payload, list) else []),
            source=self.source,
            source_url=url,
            begin=begin,
            end=end,
        )


class SohuProvider:
    """搜狐公开历史行情，未复权；股票可用，沪深300等指数通常无数据。"""

    source = "sohu"

    def __init__(self, client: httpx.AsyncClient | None = None) -> None:
        self._client = client

    def _http(self) -> httpx.AsyncClient:
        return self._client or get_http_client()

    async def get_daily_closes(self, symbol: str, begin: date, end: date) -> list[Quote]:
        code, _, suffix = symbol.partition(".")
        if suffix not in ("SH", "SZ") or not code.isdigit():
            return []
        params = {
            "code": f"cn_{code}",
            "start": begin.strftime("%Y%m%d"),
            "end": end.strftime("%Y%m%d"),
            "stat": "1",
            "order": "D",
            "period": "d",
        }
        resp = await self._http().get(_SOHU_KLINE, params=params)
        resp.raise_for_status()
        payload = resp.json()
        return _raw_quotes(
            symbol,
            parse_sohu_closes(payload),
            source=self.source,
            source_url=str(resp.request.url),
            begin=begin,
            end=end,
        )


class TushareProvider:
    """Tushare Pro 日线。仅在配置了真实 token 时启用；免费档只有未复权收盘。"""

    source = "tushare"

    def __init__(self, token: str, client: httpx.AsyncClient | None = None) -> None:
        self.token = token
        self._client = client

    def _http(self) -> httpx.AsyncClient:
        return self._client or get_http_client()

    async def get_daily_closes(self, symbol: str, begin: date, end: date) -> list[Quote]:
        _, _, suffix = symbol.partition(".")
        if suffix not in ("SH", "SZ"):
            return []
        body = {
            "api_name": "daily",
            "token": self.token,
            "params": {
                "ts_code": symbol,
                "start_date": begin.strftime("%Y%m%d"),
                "end_date": end.strftime("%Y%m%d"),
            },
            "fields": "ts_code,trade_date,close",
        }
        resp = await self._http().post(_TUSHARE_API, json=body)
        resp.raise_for_status()
        payload = resp.json()
        if not isinstance(payload, dict) or payload.get("code") not in (0, "0"):
            msg = payload.get("msg") if isinstance(payload, dict) else payload
            raise RuntimeError(f"Tushare daily 失败: {msg}")
        return _raw_quotes(
            symbol,
            parse_tushare_closes(payload),
            source=self.source,
            source_url=_TUSHARE_API,
            begin=begin,
            end=end,
        )


class MultiSourceQuotesProvider:
    """主源失败或返回空时自动回退，并记录实际写入来源。"""

    source = "multi"
    handles_retries = True

    def __init__(
        self,
        providers: list[QuotesProvider],
        *,
        verifiers: list[QuotesProvider] | None = None,
        concurrency: int = 6,
        retries: int = 2,
        verify_cross_source: bool = True,
    ) -> None:
        if not providers:
            raise ValueError("至少需要一个行情源")
        self.providers = providers
        self.verifiers = verifiers if verifiers is not None else list(providers)
        self.retries = retries
        self.verify_cross_source = verify_cross_source
        self._sem = asyncio.Semaphore(max(1, concurrency))

    async def _fetch_with_retry(
        self, provider: QuotesProvider, symbol: str, begin: date, end: date
    ) -> list[Quote]:
        last_exc: Exception | None = None
        for attempt in range(self.retries + 1):
            try:
                quotes = await provider.get_daily_closes(symbol, begin, end)
                return normalize_quotes(quotes, begin, end)
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                log.warning(
                    "行情源 %s 获取 %s 失败（第 %s 次）: %s",
                    provider.source,
                    symbol,
                    attempt + 1,
                    exc,
                )
                if attempt < self.retries:
                    await retry_backoff(attempt)
        raise RuntimeError(f"{provider.source} 行情获取失败 {symbol}: {last_exc}")

    def _verifier_for(self, used_source: str) -> QuotesProvider | None:
        for provider in self.verifiers:
            if provider.source != used_source:
                return provider
        return None

    async def _cross_check(
        self, symbol: str, begin: date, end: date, quotes: list[Quote]
    ) -> list[Quote]:
        verifier = self._verifier_for(quotes[0].source)
        if verifier is None:
            return quotes
        try:
            other = normalize_quotes(
                await verifier.get_daily_closes(symbol, begin, end), begin, end
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("交叉校验源 %s 获取 %s 失败: %s", verifier.source, symbol, exc)
            return quotes
        if not other:
            return quotes
        conflicted = conflict_dates(
            {q.trade_date: q.close for q in quotes},
            {q.trade_date: q.close for q in other},
        )
        if conflicted:
            log.warning(
                "行情交叉比对冲突 %s %s vs %s dates=%s",
                symbol,
                quotes[0].source,
                verifier.source,
                sorted(d.isoformat() for d in conflicted),
            )
        return apply_quality(quotes, conflicted)

    async def get_daily_closes(self, symbol: str, begin: date, end: date) -> list[Quote]:
        async with self._sem:
            errors: list[str] = []
            chosen: list[Quote] = []
            for provider in self.providers:
                try:
                    quotes = await self._fetch_with_retry(provider, symbol, begin, end)
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{provider.source}: {exc}")
                    continue
                if quotes:
                    if provider is not self.providers[0]:
                        log.warning(
                            "行情主源不可用，%s 回退到 %s", symbol, provider.source
                        )
                    chosen = quotes
                    break
                log.warning("行情源 %s 返回空结果 %s", provider.source, symbol)
            if not chosen:
                if errors:
                    raise RuntimeError(f"行情获取失败 {symbol}: {'; '.join(errors)}")
                return []
            gaps = continuity_gaps([q.trade_date for q in chosen])
            if gaps:
                log.warning(
                    "行情日期不连续 %s source=%s gaps=%s",
                    symbol,
                    chosen[0].source,
                    [(a.isoformat(), b.isoformat(), n) for a, b, n in gaps],
                )
            if self.verify_cross_source:
                chosen = await self._cross_check(symbol, begin, end, chosen)
            return chosen


def build_default_provider() -> MultiSourceQuotesProvider:
    settings = get_settings()
    providers: list[QuotesProvider] = [TencentProvider()]
    if is_real_tushare_token(settings.tushare_token):
        providers.append(TushareProvider(settings.tushare_token.strip()))
    providers.extend([SinaProvider(), SohuProvider()])
    # 交叉校验优先用独立免费源，避免消耗 Tushare 配额。
    verifiers: list[QuotesProvider] = [SinaProvider(), SohuProvider(), TencentProvider()]
    return MultiSourceQuotesProvider(
        providers,
        verifiers=verifiers,
        concurrency=settings.quote_fetch_concurrency,
        verify_cross_source=settings.quote_verify_cross_source,
    )
