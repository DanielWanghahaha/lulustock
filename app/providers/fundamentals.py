"""基本面数据：东方财富公开快照（PE/PB/市值/ROE）与 F10 主要财务指标。"""
import asyncio
from typing import Any

import httpx

from app.services.portfolio_service import normalize_symbol

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Referer": "https://emweb.securities.eastmoney.com/",
}


def _secid(symbol: str) -> str | None:
    code, _, suffix = symbol.partition(".")
    if suffix == "SH":
        return f"1.{code}"
    if suffix == "SZ":
        return f"0.{code}"
    return None


def _emcode(symbol: str) -> str | None:
    code, _, suffix = symbol.partition(".")
    if suffix in ("SH", "SZ"):
        return f"{suffix}{code}"
    return None


async def fetch_valuation_snapshot(symbol: str) -> dict[str, Any] | None:
    """实时估值快照（腾讯公开行情）：名称/现价/PE(TTM)/PB/总市值。"""
    code = _emcode(symbol)
    if code is None:
        return None
    qt_code = code.lower()  # 腾讯要求小写前缀 sh/sz
    fields: list[str] = []
    async with httpx.AsyncClient(timeout=10, headers=_HEADERS) as client:
        for _ in range(3):
            resp = await client.get(f"https://qt.gtimg.cn/q={qt_code}")
            resp.raise_for_status()
            text = resp.content.decode("gbk", errors="replace")
            fields = text.split("~")
            if len(fields) >= 47:
                break
            await asyncio.sleep(0.8)
    if len(fields) < 47:
        return None

    def _f(i: str) -> float | None:
        try:
            v = float(fields[int(i)])
            return v if v > 0 else None
        except (ValueError, IndexError):
            return None

    return {
        "name": fields[1],
        "price": _f("3"),
        "pe_ttm": _f("39"),
        "pb": _f("46"),
        "total_market_cap_yi": _f("45"),
        "float_market_cap_yi": _f("44"),
        "source": "tencent_snapshot",
    }


def _tencent_qt_code(symbol: str) -> str | None:
    code = _emcode(symbol)
    return code.lower() if code else None


def parse_tencent_last_prices(text: str) -> dict[str, float]:
    """解析腾讯批量快照，返回 {symbol: last_price}。symbol 形如 600036.SH。"""
    out: dict[str, float] = {}
    for chunk in text.split(";"):
        line = chunk.strip()
        if not line or "~" not in line:
            continue
        lowered = line.lower()
        if "v_sh" in lowered:
            market = "SH"
        elif "v_sz" in lowered:
            market = "SZ"
        else:
            continue
        fields = line.split("~")
        if len(fields) < 4:
            continue
        code = (fields[2] or "").strip()
        if not (code.isdigit() and len(code) == 6):
            continue
        try:
            price = float(fields[3])
        except (TypeError, ValueError):
            continue
        if price > 0:
            out[f"{code}.{market}"] = price
    return out


async def fetch_last_prices(symbols: list[str]) -> dict[str, float]:
    """批量拉取腾讯现价，供股息率计算。失败的代码不会出现在结果里。"""
    qt_codes = []
    for symbol in symbols:
        qt = _tencent_qt_code(symbol)
        if qt:
            qt_codes.append(qt)
    if not qt_codes:
        return {}
    prices: dict[str, float] = {}
    async with httpx.AsyncClient(timeout=12, headers=_HEADERS) as client:
        for i in range(0, len(qt_codes), 40):
            batch = qt_codes[i : i + 40]
            text = ""
            for _ in range(3):
                resp = await client.get("https://qt.gtimg.cn/q=" + ",".join(batch))
                resp.raise_for_status()
                text = resp.content.decode("gbk", errors="replace")
                if "~" in text:
                    break
                await asyncio.sleep(0.6)
            prices.update(parse_tencent_last_prices(text))
    return prices


_SUMMARY_FIELDS = {
    "REPORT_DATE": "report_date",
    "TOTALOPERATEREVE": "revenue",
    "TOTALOPERATEREVETZ": "revenue_yoy_pct",
    "PARENTNETPROFIT": "net_profit",
    "PARENTNETPROFITTZ": "net_profit_yoy_pct",
    "ROEJQ": "weighted_roe_pct",
    "XSMLL": "gross_margin_pct",
    "ZCFZL": "debt_ratio_pct",
    "MGJYXJJE": "ocf_per_share",
    "EPSJB": "eps_basic",
}


async def fetch_financial_summary(
    symbol: str, periods: int = 6, *, annual_only: bool = False
) -> list[dict[str, Any]]:
    """F10 主要财务指标（按报告期倒序）。

    type=0 为最近各期（含季报），type=1 为年报序列。
    """
    code = _emcode(symbol)
    if code is None:
        return []
    async with httpx.AsyncClient(timeout=15, headers=_HEADERS) as client:
        resp = await client.get(
            "https://emweb.securities.eastmoney.com/PC_HSF10/NewFinanceAnalysis/ZYZBAjaxNew",
            params={"type": "1" if annual_only else "0", "code": code},
        )
        resp.raise_for_status()
        rows = resp.json().get("data") or []
    out: list[dict[str, Any]] = []
    for row in rows[:periods]:
        item: dict[str, Any] = {}
        for src, dst in _SUMMARY_FIELDS.items():
            v = row.get(src)
            if dst == "report_date" and isinstance(v, str):
                item[dst] = v[:10]
            elif isinstance(v, (int, float)):
                if dst in ("revenue", "net_profit"):
                    item[dst] = round(v / 1e8, 2)  # 亿元
                else:
                    item[dst] = round(float(v), 2)
            else:
                item[dst] = None
        out.append(item)
    return out
