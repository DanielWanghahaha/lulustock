import asyncio
from datetime import date
from decimal import Decimal

from app.domain.industry_radar import (
    CSI300_SYMBOL,
    analysis_last_price,
    build_basket_stats,
    draft_cycle_position,
    range_position_pct,
    validate_qualitative,
)
from app.domain.quote_freshness import QuoteMark
from app.providers.llm import LLMError
from app.services.industry_service import render_industry_card, scan_industry


def _ok_mark(symbol: str, close: str = "10") -> QuoteMark:
    return QuoteMark(symbol, date(2026, 12, 21), Decimal(close), None, "ok", "ok")


def _stale_mark(symbol: str) -> QuoteMark:
    return QuoteMark(
        symbol,
        date(2026, 12, 10),
        Decimal("10"),
        None,
        "ok",
        "stale",
        "behind_market",
    )


def _missing_mark(symbol: str) -> QuoteMark:
    return QuoteMark(symbol, None, None, None, None, "missing", "missing")


def _ctx(
    *,
    last_close: float,
    last_close_adj: float | None,
    high: float,
    low: float,
    chg_60: float | None,
    chg_120: float | None = None,
    adjust_ready: bool = True,
) -> dict:
    return {
        "last_close": last_close,
        "last_close_adj": last_close_adj,
        "high_250d": high,
        "low_250d": low,
        "chg_60d_pct": chg_60,
        "chg_120d_pct": chg_120 if chg_120 is not None else chg_60,
        "adjust_ready": adjust_ready,
        "price_basis": "qfq" if adjust_ready else "unadjusted_fallback",
        "last_date": "2026-12-21",
    }


def test_range_position_uses_adjusted_close_and_clamps():
    # 未复权 50.20 相对复权高低点会得到 >100；前复权 49.22 落在区间内。
    assert analysis_last_price(
        {"adjust_ready": True, "last_close": 50.20, "last_close_adj": 49.22}
    ) == 49.22
    pos = range_position_pct(49.22, 49.40, 48.29)
    assert pos is not None
    assert 83.0 < pos < 85.0
    unadjusted_wrong = range_position_pct(50.20, 49.40, 48.29)
    assert unadjusted_wrong == 100.0
    assert range_position_pct(47.00, 49.40, 48.29) == 0.0
    assert range_position_pct(49.22, 48.29, 48.29) is None


def test_unadjusted_fallback_uses_last_close_for_range():
    ctx = _ctx(
        last_close=11.0,
        last_close_adj=None,
        high=12.0,
        low=10.0,
        chg_60=1.0,
        adjust_ready=False,
    )
    assert analysis_last_price(ctx) == 11.0
    assert range_position_pct(analysis_last_price(ctx), 12.0, 10.0) == 50.0


def test_range_average_divides_by_valid_sample_not_basket_size():
    symbols = ["AAA.SH", "BBB.SH", "CCC.SH"]
    contexts = {
        "AAA.SH": _ctx(last_close=12, last_close_adj=12, high=12, low=10, chg_60=10),
        "BBB.SH": _ctx(last_close=11, last_close_adj=11, high=12, low=10, chg_60=0),
        "CCC.SH": {
            "last_close": 10.5,
            "last_close_adj": 10.5,
            "high_250d": None,
            "low_250d": None,
            "chg_60d_pct": 5.0,
            "chg_120d_pct": 5.0,
            "adjust_ready": True,
            "price_basis": "qfq",
        },
    }
    marks = {s: _ok_mark(s) for s in symbols}
    basket = build_basket_stats("测试", symbols, contexts, marks, {s: s[:3] for s in symbols})
    # AAA=100, BBB=50；CCC 无区间，不能按 3 只把均值拉到 50。
    assert basket["sample_range_pos"] == 2
    assert basket["avg_pos_in_250d_range_pct"] == 75.0
    assert basket["avg_chg_60d_pct"] == 5.0
    assert basket["sample_chg_60d"] == 3


def test_stale_and_missing_quotes_are_excluded_from_stats():
    symbols = ["AAA.SH", "BBB.SH", "CCC.SH"]
    contexts = {
        "AAA.SH": _ctx(last_close=12, last_close_adj=12, high=12, low=10, chg_60=20),
        "BBB.SH": _ctx(last_close=8, last_close_adj=8, high=12, low=8, chg_60=-30),
        "CCC.SH": _ctx(last_close=9, last_close_adj=9, high=12, low=8, chg_60=1),
    }
    marks = {
        "AAA.SH": _ok_mark("AAA.SH"),
        "BBB.SH": _stale_mark("BBB.SH"),
        "CCC.SH": _missing_mark("CCC.SH"),
    }
    names = {"AAA.SH": "甲", "BBB.SH": "乙", "CCC.SH": "丙"}
    basket = build_basket_stats("测试", symbols, contexts, marks, names)
    assert basket["valid_quote_count"] == 1
    assert basket["avg_chg_60d_pct"] == 20.0
    assert [s["symbol"] for s in basket["stocks"]] == ["AAA.SH"]
    assert basket["stocks"][0]["name"] == "甲"
    reasons = {row["symbol"]: row["reason"] for row in basket["excluded"]}
    assert reasons == {"BBB.SH": "stale", "CCC.SH": "missing"}


def test_excess_return_vs_csi300_and_dispersion():
    symbols = ["AAA.SH", "BBB.SH", "CCC.SH"]
    contexts = {
        "AAA.SH": _ctx(last_close=12, last_close_adj=12, high=12, low=10, chg_60=20, chg_120=30),
        "BBB.SH": _ctx(last_close=10.4, last_close_adj=10.4, high=12, low=10, chg_60=18, chg_120=10),
        "CCC.SH": _ctx(last_close=10.2, last_close_adj=10.2, high=12, low=10, chg_60=-5, chg_120=-8),
        CSI300_SYMBOL: _ctx(last_close=4000, last_close_adj=4000, high=4100, low=3800, chg_60=10, chg_120=12),
    }
    marks = {s: _ok_mark(s) for s in [*symbols, CSI300_SYMBOL]}
    basket = build_basket_stats(
        "测试",
        symbols,
        contexts,
        marks,
        {},
        benchmark_ctx=contexts[CSI300_SYMBOL],
        benchmark_mark=marks[CSI300_SYMBOL],
    )
    assert basket["avg_chg_60d_pct"] == 11.0
    assert basket["excess_60d_pct"] == 1.0
    assert basket["excess_120d_pct"] == round((30 + 10 - 8) / 3 - 12, 1)
    assert basket["chg_60d_max_pct"] == 20.0
    assert basket["chg_60d_min_pct"] == -5.0
    # 位置：AAA 100, BBB 20, CCC 10 → 低于30%两只，高于70%一只
    assert basket["count_range_below_30"] == 2
    assert basket["count_range_above_70"] == 1
    assert basket["benchmark"]["source"] == "tencent:sh000300"


def test_stale_csi300_leaves_excess_unavailable():
    symbols = ["AAA.SH"]
    contexts = {
        "AAA.SH": _ctx(last_close=12, last_close_adj=12, high=12, low=10, chg_60=8, chg_120=9),
        CSI300_SYMBOL: _ctx(last_close=4000, last_close_adj=4000, high=4100, low=3800, chg_60=3, chg_120=4),
    }
    marks = {"AAA.SH": _ok_mark("AAA.SH"), CSI300_SYMBOL: _stale_mark(CSI300_SYMBOL)}
    basket = build_basket_stats(
        "测试",
        symbols,
        contexts,
        marks,
        {},
        benchmark_ctx=contexts[CSI300_SYMBOL],
        benchmark_mark=marks[CSI300_SYMBOL],
    )
    assert basket["avg_chg_60d_pct"] == 8.0
    assert basket["excess_60d_pct"] is None
    assert basket["benchmark"]["usable"] is False


def test_cycle_position_enum_and_rule_draft():
    assert validate_qualitative({"cycle_position": "回升"})["cycle_position"] == "回升"
    assert validate_qualitative({"cycle_position": "底部/回升"}) is None
    assert validate_qualitative({"cycle_position": "unknown"}) is None
    assert validate_qualitative("底部") is None
    assert draft_cycle_position(22.0, 1.5, -3.0) == "回升"
    assert draft_cycle_position(22.0, -1.0, -3.0) == "底部"
    assert draft_cycle_position(80.0, 2.0, -1.0) == "回落"
    assert draft_cycle_position(80.0, 2.0, 1.0) == "高位"
    assert draft_cycle_position(50.0, 2.0, 1.0) == "中位"
    assert draft_cycle_position(None, 2.0, 1.0) is None


def test_scan_industry_keeps_stats_when_llm_fails(monkeypatch):
    symbols_seen: list[str] = []

    async def fake_fetch(symbol: str) -> dict:
        symbols_seen.append(symbol)
        if symbol == CSI300_SYMBOL:
            return {"symbol": symbol, **_ctx(last_close=4000, last_close_adj=4000, high=4100, low=3800, chg_60=4, chg_120=6)}
        return {"symbol": symbol, **_ctx(last_close=12, last_close_adj=12, high=12, low=10, chg_60=10, chg_120=12)}

    async def fake_marks_and_names(symbols: list[str]):
        marks = {s: _ok_mark(s) for s in symbols}
        names = {s: f"名称{s[:6]}" for s in symbols if s != CSI300_SYMBOL}
        return marks, names

    async def boom(*_args, **_kwargs):
        raise LLMError("LLM 调用失败")

    monkeypatch.setattr("app.services.industry_service._fetch_context", fake_fetch)
    monkeypatch.setattr("app.services.industry_service._load_marks_and_names", fake_marks_and_names)
    monkeypatch.setattr("app.services.industry_service.chat_json", boom)

    result = asyncio.run(scan_industry("煤炭"))
    assert isinstance(result, dict)
    assert result["qualitative"] is None
    assert "LLM 调用失败" in (result["qualitative_error"] or "")
    basket = result["basket"]
    assert basket["valid_quote_count"] == 5
    assert basket["avg_chg_60d_pct"] == 10.0
    assert basket["excess_60d_pct"] == 6.0
    assert CSI300_SYMBOL in symbols_seen
    card = render_industry_card("煤炭", result)
    assert "有效样本：5/5" in card
    assert "本次未生成" in card
    assert "未核验" in card
    assert "名称601088" in card
    assert "相对沪深300超额" in card


def test_scan_industry_rejects_invalid_cycle_enum(monkeypatch):
    async def fake_fetch(symbol: str) -> dict:
        chg = 4 if symbol == CSI300_SYMBOL else 9
        return {"symbol": symbol, **_ctx(last_close=12, last_close_adj=12, high=12, low=10, chg_60=chg, chg_120=chg)}

    async def fake_marks_and_names(symbols: list[str]):
        return {s: _ok_mark(s) for s in symbols}, {s: "测试股" for s in symbols}

    calls = {"n": 0}

    async def bad_json(*_args, **_kwargs):
        calls["n"] += 1
        return {"cycle_position": "景气上行", "summary": "x"}

    monkeypatch.setattr("app.services.industry_service._fetch_context", fake_fetch)
    monkeypatch.setattr("app.services.industry_service._load_marks_and_names", fake_marks_and_names)
    monkeypatch.setattr("app.services.industry_service.chat_json", bad_json)

    result = asyncio.run(scan_industry("银行"))
    assert calls["n"] == 2
    assert result["qualitative"] is None
    assert "枚举校验" in (result["qualitative_error"] or "")
    card = render_industry_card("银行", result)
    assert "测试股" in card
    assert "本次未生成" in card
    assert "规则草稿位置" in card
