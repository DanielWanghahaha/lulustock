import asyncio
from datetime import date

import httpx
import pytest

from app.config import get_settings
from app.providers.quote_sources import (
    MultiSourceQuotesProvider,
    SinaProvider,
    SohuProvider,
    TushareProvider,
    build_default_provider,
    parse_sina_closes,
    parse_sohu_closes,
    parse_tushare_closes,
)
from app.providers.quotes import (
    Quote,
    TencentProvider,
    fetch_closes_with_retry,
    utc_now_naive,
)

BEGIN = date(2026, 12, 15)
END = date(2026, 12, 21)


def _tencent_payload(code: str, rows: list, adj_rows: list | None = None, adjust: str = "") -> dict:
    node: dict = {"day": rows}
    if adj_rows is not None:
        node["qfqday"] = adj_rows
    elif adjust == "qfq":
        node["qfqday"] = rows
    return {"code": 0, "data": {code: node}}


TENCENT_RAW = [
    ["2026-12-18", "42.080", "42.780", "42.790", "42.010", "759011.000"],
    ["2026-12-21", "42.750", "42.520", "43.130", "42.520", "747843.000"],
]
TENCENT_QFQ = [
    ["2026-12-18", "41.100", "41.800", "41.810", "41.030", "759011.000"],
    ["2026-12-21", "42.750", "42.520", "43.130", "42.520", "747843.000"],
]
SINA_ROWS = [
    {"day": "2026-12-18", "open": "42.080", "high": "42.790", "low": "42.010", "close": "42.780", "volume": "1"},
    {"day": "2026-12-21", "open": "42.750", "high": "43.130", "low": "42.520", "close": "42.520", "volume": "1"},
]
SOHU_PAYLOAD = [
    {
        "status": 0,
        "hq": [
            ["2026-12-21", "42.75", "42.52", "-0.26", "-0.61%", "42.52", "43.13"],
            ["2026-12-18", "42.08", "42.78", "0.54", "1.28%", "42.01", "42.79"],
        ],
        "code": "cn_600036",
    }
]


def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def _no_backoff(attempt: int, base: float = 0.4) -> None:
    return None


def test_parse_sina_sohu_tushare_closes():
    assert parse_sina_closes(SINA_ROWS)[date(2026, 12, 21)] == 42.52
    assert parse_sohu_closes(SOHU_PAYLOAD)[date(2026, 12, 18)] == 42.78
    payload = {
        "code": 0,
        "data": {
            "fields": ["ts_code", "trade_date", "close"],
            "items": [["600036.SH", "20261221", 42.52]],
        },
    }
    assert parse_tushare_closes(payload)[date(2026, 12, 21)] == 42.52


def test_tencent_provider_keeps_unadjusted_close_and_qfq():
    def handler(request: httpx.Request) -> httpx.Response:
        adjust = "qfq" if request.url.params.get("param", "").endswith(",qfq") else ""
        rows = TENCENT_QFQ if adjust == "qfq" else TENCENT_RAW
        return httpx.Response(200, json=_tencent_payload("sh600036", TENCENT_RAW, rows if adjust == "qfq" else None, adjust))

    async def run():
        async with _client(handler) as client:
            quotes = await TencentProvider(client).get_daily_closes("600036.SH", BEGIN, END)
        return quotes

    quotes = asyncio.run(run())
    assert [q.close for q in quotes] == [42.78, 42.52]
    assert quotes[0].adj_close == 41.80
    assert quotes[1].adj_close == 42.52
    assert all(q.source == "tencent" for q in quotes)


def test_fallback_when_primary_http_fails(monkeypatch):
    monkeypatch.setattr("app.providers.quote_sources.retry_backoff", _no_backoff)
    calls = {"tencent": 0, "sina": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "gtimg.cn" in url:
            calls["tencent"] += 1
            return httpx.Response(500, json={"error": "tencent down"})
        if "sina.com.cn" in url:
            calls["sina"] += 1
            return httpx.Response(200, json=SINA_ROWS)
        if "sohu.com" in url:
            return httpx.Response(200, json=SOHU_PAYLOAD)
        return httpx.Response(404, json={"error": url})

    async def run():
        async with _client(handler) as client:
            provider = MultiSourceQuotesProvider(
                [TencentProvider(client), SinaProvider(client), SohuProvider(client)],
                verifiers=[SohuProvider(client)],
                retries=2,
            )
            return await provider.get_daily_closes("600036.SH", BEGIN, END)

    quotes = asyncio.run(run())
    assert calls["tencent"] == 3  # 首次 + 2 次退避重试
    assert calls["sina"] >= 1
    assert quotes
    assert all(q.source == "sina" for q in quotes)
    assert quotes[-1].close == 42.52
    assert quotes[-1].adj_close is None


def test_fallback_when_primary_returns_empty(monkeypatch):
    monkeypatch.setattr("app.providers.quote_sources.retry_backoff", _no_backoff)

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "gtimg.cn" in url:
            return httpx.Response(200, json={"code": 0, "data": {"sh600036": {"day": []}}})
        if "sina.com.cn" in url:
            return httpx.Response(200, json=SINA_ROWS)
        if "sohu.com" in url:
            return httpx.Response(200, json=SOHU_PAYLOAD)
        return httpx.Response(404)

    async def run():
        async with _client(handler) as client:
            provider = MultiSourceQuotesProvider(
                [TencentProvider(client), SinaProvider(client)],
                verifiers=[SohuProvider(client)],
            )
            return await provider.get_daily_closes("600036.SH", BEGIN, END)

    quotes = asyncio.run(run())
    assert [q.source for q in quotes] == ["sina", "sina"]
    assert quotes[-1].trade_date == date(2026, 12, 21)


def test_cross_source_mismatch_marks_conflict():
    sina_mismatch = [
        {"day": "2026-12-18", "close": "42.780"},
        {"day": "2026-12-21", "close": "50.000"},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "gtimg.cn" in url:
            adjust = "qfq" if str(request.url.params.get("param", "")).endswith(",qfq") else ""
            rows = TENCENT_QFQ if adjust == "qfq" else TENCENT_RAW
            return httpx.Response(
                200,
                json=_tencent_payload("sh600036", TENCENT_RAW, rows if adjust == "qfq" else None, adjust),
            )
        if "sina.com.cn" in url:
            return httpx.Response(200, json=sina_mismatch)
        return httpx.Response(404)

    async def run():
        async with _client(handler) as client:
            provider = MultiSourceQuotesProvider(
                [TencentProvider(client)],
                verifiers=[SinaProvider(client)],
            )
            return await provider.get_daily_closes("600036.SH", BEGIN, END)

    quotes = asyncio.run(run())
    by_date = {q.trade_date: q for q in quotes}
    assert by_date[date(2026, 12, 18)].quality == "ok"
    assert by_date[date(2026, 12, 21)].quality == "conflict"
    assert by_date[date(2026, 12, 21)].source == "tencent"
    assert by_date[date(2026, 12, 18)].adj_close == 41.80


def test_matching_cross_source_keeps_ok_and_records_primary_source():
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "gtimg.cn" in url:
            adjust = "qfq" if str(request.url.params.get("param", "")).endswith(",qfq") else ""
            rows = TENCENT_QFQ if adjust == "qfq" else TENCENT_RAW
            return httpx.Response(
                200,
                json=_tencent_payload("sh600036", TENCENT_RAW, rows if adjust == "qfq" else None, adjust),
            )
        if "sina.com.cn" in url:
            return httpx.Response(200, json=SINA_ROWS)
        return httpx.Response(404)

    async def run():
        async with _client(handler) as client:
            provider = MultiSourceQuotesProvider(
                [TencentProvider(client)],
                verifiers=[SinaProvider(client)],
            )
            return await provider.get_daily_closes("600036.SH", BEGIN, END)

    quotes = asyncio.run(run())
    assert all(q.quality == "ok" and q.source == "tencent" for q in quotes)


def test_tushare_provider_parses_daily_and_default_chain_skips_placeholder(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "fields": ["ts_code", "trade_date", "close"],
                    "items": [["600036.SH", "20261221", 42.52], ["600036.SH", "20261218", 42.78]],
                },
            },
        )

    async def run():
        async with _client(handler) as client:
            return await TushareProvider("a" * 32, client).get_daily_closes("600036.SH", BEGIN, END)

    quotes = asyncio.run(run())
    assert [q.close for q in quotes] == [42.78, 42.52]
    assert all(q.source == "tushare" and q.adj_close is None for q in quotes)

    monkeypatch.setenv("TUSHARE_TOKEN", "可选")
    get_settings.cache_clear()
    try:
        provider = build_default_provider()
        assert [p.source for p in provider.providers] == ["tencent", "sina", "sohu"]
    finally:
        get_settings.cache_clear()

    monkeypatch.setenv("TUSHARE_TOKEN", "b" * 32)
    get_settings.cache_clear()
    try:
        provider = build_default_provider()
        assert [p.source for p in provider.providers] == ["tencent", "tushare", "sina", "sohu"]
    finally:
        get_settings.cache_clear()


def test_fetch_closes_with_retry_uses_backoff_for_single_provider(monkeypatch):
    sleeps: list[int] = []

    async def fake_backoff(attempt: int, base: float = 0.4) -> None:
        sleeps.append(attempt)

    monkeypatch.setattr("app.providers.quotes.retry_backoff", fake_backoff)
    attempts = {"n": 0}

    class Flaky:
        source = "flaky"

        async def get_daily_closes(self, symbol: str, begin: date, end: date):
            attempts["n"] += 1
            if attempts["n"] < 3:
                raise RuntimeError("temporary")
            return [
                Quote(
                    symbol=symbol,
                    trade_date=date(2026, 12, 21),
                    close=42.52,
                    source="flaky",
                    fetched_at=utc_now_naive(),
                )
            ]

    quotes = asyncio.run(fetch_closes_with_retry(Flaky(), "600036.SH", BEGIN, END, retries=2))
    assert attempts["n"] == 3
    assert sleeps == [0, 1]
    assert quotes[0].close == 42.52


def test_bounded_concurrency_limits_in_flight_fetches():
    current = 0
    peak = 0

    class Slow:
        source = "slow"

        async def get_daily_closes(self, symbol: str, begin: date, end: date):
            nonlocal current, peak
            current += 1
            peak = max(peak, current)
            await asyncio.sleep(0.05)
            current -= 1
            return [
                Quote(
                    symbol=symbol,
                    trade_date=date(2026, 12, 21),
                    close=1.0,
                    source="slow",
                    fetched_at=utc_now_naive(),
                )
            ]

    async def run():
        provider = MultiSourceQuotesProvider([Slow()], verifiers=[], concurrency=2, verify_cross_source=False)
        await asyncio.gather(
            *(provider.get_daily_closes(f"60000{i}.SH", BEGIN, END) for i in range(5))
        )

    asyncio.run(run())
    assert peak <= 2
    assert peak >= 1


def test_shared_http_client_is_reused():
    from app.providers import http as http_mod

    async def run():
        await http_mod.aclose_http_client()
        first = http_mod.get_http_client()
        second = http_mod.get_http_client()
        assert first is second
        await http_mod.aclose_http_client()
        third = http_mod.get_http_client()
        assert third is not first
        await http_mod.aclose_http_client()

    asyncio.run(run())


def test_all_sources_fail_raises(monkeypatch):
    monkeypatch.setattr("app.providers.quote_sources.retry_backoff", _no_backoff)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": "down"})

    async def run():
        async with _client(handler) as client:
            provider = MultiSourceQuotesProvider(
                [TencentProvider(client), SinaProvider(client)],
                retries=0,
                verify_cross_source=False,
            )
            with pytest.raises(RuntimeError, match="行情获取失败"):
                await provider.get_daily_closes("600036.SH", BEGIN, END)

    asyncio.run(run())
