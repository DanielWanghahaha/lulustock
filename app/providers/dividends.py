"""分红数据：东方财富数据中心公开分红送配记录。"""
from __future__ import annotations

import asyncio
from typing import Any

import httpx

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Referer": "https://data.eastmoney.com/",
}
_DATACENTER = "https://datacenter-web.eastmoney.com/api/data/v1/get"
_EMPTY_CODE = 9201  # 返回数据为空：该股没有分红记录，不是接口故障


def _secucode(symbol: str) -> str | None:
    code, _, suffix = symbol.partition(".")
    if suffix in ("SH", "SZ") and code.isdigit() and len(code) == 6:
        return f"{code}.{suffix}"
    return None


async def fetch_dividend_history(symbol: str, page_size: int = 30, retries: int = 2) -> tuple[bool, list[dict[str, Any]]]:
    """返回 (fetch_ok, rows)。

    fetch_ok=False 表示请求失败；fetch_ok=True 且 rows=[] 表示确认无分红记录。
    北交所代码当前不请求，按获取失败处理，避免把空结果当成“从未分红”。
    """
    secucode = _secucode(symbol)
    if secucode is None:
        return False, []

    params = {
        "reportName": "RPT_SHAREBONUS_DET",
        "columns": "ALL",
        "filter": f'(SECUCODE="{secucode}")',
        "pageNumber": "1",
        "pageSize": str(page_size),
        "sortColumns": "REPORT_DATE",
        "sortTypes": "-1",
        "source": "WEB",
        "client": "WEB",
    }
    last_error = False
    async with httpx.AsyncClient(timeout=15, headers=_HEADERS) as client:
        for attempt in range(retries + 1):
            try:
                resp = await client.get(_DATACENTER, params=params)
                resp.raise_for_status()
                payload = resp.json()
            except (httpx.HTTPError, ValueError):
                last_error = True
                if attempt < retries:
                    await asyncio.sleep(0.4 * (attempt + 1))
                continue
            if payload.get("success") is False and payload.get("code") == _EMPTY_CODE:
                return True, []
            result = payload.get("result") or {}
            rows = result.get("data") or []
            if payload.get("success") is False and not rows:
                last_error = True
                if attempt < retries:
                    await asyncio.sleep(0.4 * (attempt + 1))
                continue
            return True, list(rows)
    return (False, []) if last_error else (True, [])
