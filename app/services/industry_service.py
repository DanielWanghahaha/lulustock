"""行业周期雷达：代表股篮子确定性统计 + LLM 定性周期判断（明确标注未核验）。

供需/库存/产能数据源尚未接入。价格统计使用前复权口径、有效样本和相对沪深300超额收益；
模型失败时仍返回篮子统计。定性判断继续标明未核验。
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from app.domain.industry_radar import (
    CSI300_NAME,
    CSI300_SYMBOL,
    CYCLE_POSITIONS,
    build_basket_stats,
    validate_qualitative,
)
from app.providers.llm import LLMError, chat_json
from app.services.market_context import gather_price_context
from app.services.quotes_service import quote_marks
from app.services.search_service import names_for
from app.storage.db import Session

log = logging.getLogger(__name__)

INDUSTRY_MAP: dict[str, list[str]] = {
    "煤炭": ["601088.SH", "601225.SH", "600188.SH", "601898.SH", "601015.SH"],
    "银行": ["601398.SH", "601939.SH", "600036.SH", "601166.SH", "600016.SH"],
    "白酒": ["600519.SH", "000858.SZ", "000568.SZ", "600809.SH", "000596.SZ"],
    "房地产": ["000002.SZ", "600048.SH", "600606.SH", "001979.SZ", "600383.SH"],
    "钢铁": ["600019.SH", "000709.SZ", "600010.SH", "002110.SZ", "000898.SZ"],
    "有色": ["601899.SH", "601600.SH", "600111.SH", "603993.SH", "000060.SZ"],
    "电力": ["600900.SH", "601016.SH", "600021.SH", "003816.SZ", "600886.SH"],
    "医药": ["600276.SH", "000538.SZ", "601607.SH", "000661.SZ", "600436.SH"],
    "半导体": ["688981.SH", "002371.SZ", "603986.SH", "002049.SZ", "688012.SH"],
    "新能源车": ["300750.SZ", "002594.SZ", "601127.SH", "600066.SH", "002460.SZ"],
}

SYSTEM_PROMPT = """你是行业周期研究员。基于给出的代表股篮子统计（确定性数据）与你的行业知识，输出行业周期定性判断。
必须声明：你的供需/库存/产能判断来自模型知识，未经实时数据核验。
cycle_position 必须是以下之一：底部、回升、中位、高位、回落。
规则草稿只依据价格位置和相对沪深300超额收益，你可以同意或反对，但必须说明依据的是哪些已给定数。
只输出严格 JSON：
{
  "cycle_position": "底部|回升|中位|高位|回落",
  "supply_demand_view": "供需格局定性描述（无数据时明确说缺乏核验）",
  "earnings_trend_view": "盈利趋势定性判断",
  "risks": ["行业主要风险"],
  "watch_points": ["建议跟踪的公开数据（如官方库存、行业开工率、价格指数）"],
  "summary": "不超过100字总结"
}"""


def supported_industries() -> list[str]:
    return list(INDUSTRY_MAP.keys())


def _fmt_pct(value: float | None, digits: int = 1, signed: bool = False) -> str:
    if value is None:
        return "—"
    spec = f"+.{digits}f" if signed else f".{digits}f"
    return f"{value:{spec}}%"


def _exclude_label(reason: str | None) -> str:
    if reason == "stale":
        return "行情过期"
    return "行情缺失"


def _basis_label(basis: str | None) -> str:
    if basis == "qfq":
        return "前复权"
    if basis == "mixed":
        return "部分前复权、部分未复权回退"
    if basis == "unadjusted_fallback":
        return "未复权回退"
    return "—"


async def _fetch_context(symbol: str) -> dict[str, Any]:
    async with Session() as session:
        ctx = await gather_price_context(session, symbol, days=420)
        await session.commit()
    return {"symbol": symbol, **(ctx or {})}


async def _load_marks_and_names(symbols: list[str]) -> tuple[dict, dict[str, str]]:
    async with Session() as session:
        marks = await quote_marks(session, symbols)
        try:
            names = await names_for(session, [s for s in symbols if s != CSI300_SYMBOL])
        except Exception as exc:  # noqa: BLE001
            log.warning("industry radar name lookup failed: %s", exc)
            names = {}
        await session.commit()
    return marks, names


async def _ask_qualitative(industry: str, basket: dict[str, Any]) -> dict[str, Any]:
    user_prompt = (
        f"行业：{industry}\n"
        f"规则草稿位置：{basket.get('rule_draft_position') or '无法计算'}\n"
        f"篮子统计：{basket}"
    )
    result = await chat_json(SYSTEM_PROMPT, user_prompt, max_tokens=1500, temperature=0.2)
    valid = validate_qualitative(result)
    if valid is not None:
        return valid
    result = await chat_json(
        SYSTEM_PROMPT,
        user_prompt + "\n\n注意：上次输出未通过校验。cycle_position 必须是 底部|回升|中位|高位|回落 之一。",
        max_tokens=1500,
        temperature=0.0,
    )
    valid = validate_qualitative(result)
    if valid is None:
        raise LLMError("行业判断输出未通过周期位置枚举校验")
    return valid


async def scan_industry(industry: str) -> dict[str, Any] | str:
    symbols = INDUSTRY_MAP.get(industry)
    if not symbols:
        return f"暂不支持行业「{industry}」。支持：{'、'.join(supported_industries())}"

    fetch_symbols = [*symbols, CSI300_SYMBOL]
    fetched = await asyncio.gather(*(_fetch_context(sym) for sym in fetch_symbols))
    contexts = {row["symbol"]: row for row in fetched}
    marks, names = await _load_marks_and_names(fetch_symbols)

    basket = build_basket_stats(
        industry,
        symbols,
        contexts,
        marks,
        names,
        benchmark_ctx=contexts.get(CSI300_SYMBOL),
        benchmark_mark=marks.get(CSI300_SYMBOL),
    )
    if basket["valid_quote_count"] == 0:
        return f"行业「{industry}」代表股行情获取失败"

    qualitative: dict[str, Any] | None = None
    qualitative_error: str | None = None
    try:
        qualitative = await _ask_qualitative(industry, basket)
    except LLMError as exc:
        qualitative_error = str(exc)
        log.warning("industry qualitative skipped: %s", exc)
    except Exception as exc:  # noqa: BLE001
        qualitative_error = f"{type(exc).__name__}: {exc}"
        log.exception("industry qualitative failed")

    return {
        "basket": basket,
        "qualitative": qualitative,
        "qualitative_error": qualitative_error,
        "rule_draft": basket.get("rule_draft_position"),
    }


def render_industry_card(industry: str, result: dict[str, Any]) -> str:
    basket = result["basket"]
    q = result.get("qualitative")
    lines = [
        f"🏭 **{industry} 行业雷达**（价格位置观察：统计确定性 + 定性判断未核验）\n",
        f"有效样本：{basket['valid_quote_count']}/{basket['basket_size']} 只代表股行情有效",
        f"价格口径：{_basis_label(basket.get('price_basis'))}",
        f"篮子 60 日均涨幅：{_fmt_pct(basket.get('avg_chg_60d_pct'), signed=True)}"
        f"（样本 {basket.get('sample_chg_60d', 0)}）",
        f"篮子 120 日均涨幅：{_fmt_pct(basket.get('avg_chg_120d_pct'), signed=True)}"
        f"（样本 {basket.get('sample_chg_120d', 0)}）",
        f"篮子 250 日区间位置：{_fmt_pct(basket.get('avg_pos_in_250d_range_pct'), digits=0)}"
        f"（0=最低 100=最高，样本 {basket.get('sample_range_pos', 0)}）",
    ]

    bench = basket.get("benchmark") or {}
    if bench.get("usable"):
        lines.append(
            f"{CSI300_NAME} 60/120 日涨幅：{_fmt_pct(bench.get('chg_60d_pct'), signed=True)} / "
            f"{_fmt_pct(bench.get('chg_120d_pct'), signed=True)}"
        )
        lines.append(
            f"相对{CSI300_NAME}超额：60 日 {_fmt_pct(basket.get('excess_60d_pct'), signed=True)}，"
            f"120 日 {_fmt_pct(basket.get('excess_120d_pct'), signed=True)}"
        )
    else:
        lines.append(f"相对{CSI300_NAME}超额：本次不可用（基准行情缺失或过期）")

    max_chg = basket.get("chg_60d_max_pct")
    min_chg = basket.get("chg_60d_min_pct")
    if max_chg is not None and min_chg is not None:
        lines.append(
            f"篮子内 60 日涨跌：最高 {_fmt_pct(max_chg, signed=True)}，最低 {_fmt_pct(min_chg, signed=True)}"
        )
    lines.append(
        f"区间位置分布：低于 30% {basket.get('count_range_below_30', 0)} 只，"
        f"高于 70% {basket.get('count_range_above_70', 0)} 只"
    )

    draft = basket.get("rule_draft_position")
    if draft:
        lines.append(f"规则草稿位置：{draft}（只依据价格与相对强弱，不是产业周期结论）")

    excluded = basket.get("excluded") or []
    if excluded:
        bits = []
        for item in excluded:
            label = item.get("name") or item["symbol"]
            bits.append(f"{label}（{_exclude_label(item.get('reason'))}）")
        lines.append("未计入：" + "、".join(bits))

    lines += ["", "**代表股：**"]
    for s in basket["stocks"]:
        title = f"{s['name']} {s['symbol']}" if s.get("name") else s["symbol"]
        chg = _fmt_pct(s.get("chg_60d_pct"), signed=True)
        pos = _fmt_pct(s.get("pos_in_range_pct"), digits=0)
        lines.append(f"• {title}  60日 {chg}  区间位置 {pos}")

    cycle_icons = {"底部": "🟢", "回升": "🔵", "中位": "🟡", "高位": "🔴", "回落": "🟠"}
    if isinstance(q, dict) and q.get("cycle_position") in CYCLE_POSITIONS:
        lines += [
            "",
            f"**周期判断（模型，未核验）：**{cycle_icons.get(q.get('cycle_position'), '•')} {q.get('cycle_position')}",
            f"· 供需：{(q.get('supply_demand_view') or '')[:150]}",
            f"· 盈利：{(q.get('earnings_trend_view') or '')[:150]}",
        ]
        risks = q.get("risks") or []
        if risks:
            lines.append(f"· 风险：{'；'.join(str(x) for x in risks[:4])[:150]}")
        watch = q.get("watch_points") or []
        if watch:
            lines.append(f"\n**建议跟踪：**{'；'.join(str(x) for x in watch[:4])}")
        summary = q.get("summary")
        if summary:
            lines.append(f"· 摘要：{str(summary)[:120]}")
    else:
        lines += ["", "**周期判断：**本次未生成"]
        err = result.get("qualitative_error")
        if err:
            lines.append(f"· 原因：{str(err)[:120]}")

    lines.append("\n⚠️ 供需/库存/产能为模型知识，未经实时数据核验；本雷达不构成投资建议。")
    return "\n".join(lines)
