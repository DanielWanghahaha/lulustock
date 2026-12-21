"""行业分类：东方财富 F10 公司概况中的 EM2016 / 证监会行业。"""
from __future__ import annotations

import asyncio
from typing import Any

import httpx

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Referer": "https://emweb.securities.eastmoney.com/",
}
_PAGE_AJAX = "https://emweb.securities.eastmoney.com/PC_HSF10/CompanySurvey/PageAjax"


def eastmoney_f10_code(symbol: str) -> str | None:
    code, _, suffix = (symbol or "").partition(".")
    if suffix in ("SH", "SZ") and code.isdigit() and len(code) == 6:
        return f"{suffix}{code}"
    return None


def parse_company_survey(payload: Any) -> dict[str, str] | None:
    """从 PageAjax JSON 抽出行业字段。结构不符时返回 None。"""
    if not isinstance(payload, dict):
        return None
    rows = payload.get("jbzl")
    if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
        return None
    row = rows[0]
    em2016 = str(row.get("EM2016") or "").strip()
    csrc = str(row.get("INDUSTRYCSRC1") or "").strip()
    name = str(row.get("SECURITY_NAME_ABBR") or "").strip()
    if em2016 in {"--", "-"}:
        em2016 = ""
    if csrc in {"--", "-"}:
        csrc = ""
    if not em2016 and not csrc:
        return None
    return {
        "em2016": em2016,
        "csrc": csrc,
        "name": name,
        "source": "eastmoney_f10_em2016",
    }


async def fetch_industry_profile(symbol: str, retries: int = 2) -> dict[str, str] | None:
    """拉取单只股票的行业概况。失败返回 None，不把空结果当成已分类。"""
    code = eastmoney_f10_code(symbol)
    if code is None:
        return None
    last_error: Exception | None = None
    async with httpx.AsyncClient(timeout=12, headers=_HEADERS) as client:
        for attempt in range(retries + 1):
            try:
                resp = await client.get(_PAGE_AJAX, params={"code": code})
                resp.raise_for_status()
                parsed = parse_company_survey(resp.json())
                if parsed is not None:
                    return parsed
                return None
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                if attempt < retries:
                    await asyncio.sleep(0.4 * (attempt + 1))
    if last_error is not None:
        return None
    return None
