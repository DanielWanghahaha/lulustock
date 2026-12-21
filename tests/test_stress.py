from decimal import Decimal

from app.domain.stress import (
    StressHolding,
    attach_tolerance,
    combined_drawdown,
    industry_shock,
    pick_largest_industry,
    uniform_shock,
)
from app.services.stress_service import StressResult, format_stress_card


def _h(symbol: str, value: str, industry: str | None) -> StressHolding:
    return StressHolding(symbol, Decimal(value), industry)


def test_uniform_shock_keeps_cash_and_drops_equity():
    cash = Decimal("20000")
    holdings = [_h("601088.SH", "50000", "煤炭"), _h("600036.SH", "30000", "银行")]
    outcome = uniform_shock(cash, holdings, Decimal("0.20"))
    assert outcome.shocked_nav == Decimal("84000")
    assert outcome.loss == Decimal("16000")
    assert outcome.loss_pct == 16.0
    assert outcome.cash_weight_after == float(Decimal("20000") / Decimal("84000") * 100)


def test_industry_shock_drops_largest_industry_harder():
    cash = Decimal("20000")
    holdings = [
        _h("601088.SH", "50000", "煤炭"),
        _h("600036.SH", "20000", "银行"),
        _h("601318.SH", "10000", "保险"),
    ]
    outcome = industry_shock(cash, holdings)
    assert outcome is not None
    assert outcome.shocked_industry == "煤炭"
    # 煤炭 50000*0.7 + 银行 20000*0.9 + 保险 10000*0.9 + 现金 20000 = 82000
    assert outcome.shocked_nav == Decimal("82000")
    assert outcome.loss == Decimal("18000")
    assert outcome.loss_pct == 18.0


def test_unknown_industry_is_not_treated_as_other_and_is_shocked_conservatively():
    cash = Decimal("40000")
    holdings = [
        _h("601088.SH", "40000", "煤炭"),
        _h("999999.SZ", "20000", None),
    ]
    outcome = industry_shock(cash, holdings)
    assert outcome is not None
    assert outcome.unknown_symbols == ["999999.SZ"]
    # 煤炭 40000*0.7 + 未知 20000*0.7 + 现金 40000 = 82000；若未知按其余 -10% 则为 86000
    assert outcome.shocked_nav == Decimal("82000")
    assert any("行业未知" in note for note in outcome.notes)
    assert not any("不低于当前已分类最大行业" in note for note in outcome.notes)

    larger_unknown = industry_shock(
        Decimal("20000"),
        [_h("601088.SH", "30000", "煤炭"), _h("999999.SZ", "40000", None)],
    )
    assert larger_unknown is not None
    assert any("不低于当前已分类最大行业" in note for note in larger_unknown.notes)


def test_industry_shock_unavailable_when_no_classified_holdings():
    holdings = [_h("999999.SZ", "50000", None)]
    assert industry_shock(Decimal("10000"), holdings) is None
    assert pick_largest_industry({}) is None


def test_combined_drawdown_can_breach_even_if_scenario_loss_alone_does_not():
    # 当前回撤 10%，情景再亏 16% → 叠加 24.4% > 20%
    combined = combined_drawdown(Decimal("0.10"), Decimal("0.16"))
    assert combined == Decimal("0.244")
    outcome = uniform_shock(
        Decimal("20000"),
        [_h("601088.SH", "80000", "煤炭")],
        Decimal("0.20"),
    )
    attach_tolerance(
        outcome,
        nav=Decimal("100000"),
        tolerance=Decimal("0.20"),
        current_drawdown=Decimal("0.10"),
        nav_complete=True,
    )
    assert outcome.scenario_breach is False
    assert outcome.combined_breach is True
    assert outcome.combined_drawdown_pct == 24.4


def test_incomplete_nav_does_not_claim_breach_or_safe():
    outcome = uniform_shock(
        Decimal("20000"),
        [_h("601088.SH", "50000", "煤炭")],
        Decimal("0.30"),
    )
    attach_tolerance(
        outcome,
        nav=Decimal("70000"),
        tolerance=Decimal("0.20"),
        current_drawdown=Decimal("0.05"),
        nav_complete=False,
    )
    assert outcome.breach_available is False
    assert outcome.scenario_breach is None
    assert outcome.combined_breach is None
    assert outcome.combined_drawdown_pct is None


def test_stress_card_keeps_uniform_scenarios_and_adds_industry_shock():
    base = {
        "cash": Decimal("20000"),
        "market_value": Decimal("80000"),
        "nav": Decimal("100000"),
        "missing": [],
        "stale": [],
        "nav_complete": True,
        "tolerance_pct": 20.0,
        "positions": 2,
        "current_drawdown_pct": 10.0,
        "unknown_industry": [],
        "industry_shock_available": True,
        "industry_shock": {
            "label": "行业冲击：煤炭 -30%，其余股票 -10%",
            "shocked_nav": Decimal("82000"),
            "loss": Decimal("18000"),
            "loss_pct": 18.0,
            "cash_weight_after": 24.4,
            "notes": [],
            "scenario_breach": False,
            "combined_drawdown_pct": 26.2,
            "combined_breach": True,
            "breach_available": True,
        },
    }
    results = [
        StressResult(
            drop_pct=10,
            shocked_nav=Decimal("92000"),
            loss=Decimal("8000"),
            loss_pct=8.0,
            cash_weight_after=21.7,
            breach=False,
            scenario_breach=False,
            combined_drawdown_pct=17.2,
            combined_breach=False,
            breach_available=True,
        )
    ]
    card = format_stress_card(base, results, [])
    assert "统一下跌（β=1）" in card
    assert "大盘 -10%" in card
    assert "行业冲击：煤炭 -30%" in card
    assert "当前回撤：10.0%" in card
    assert "当前回撤叠加后 26.2%" in card
    assert "已触线" in card


def test_stress_card_marks_incomplete_nav_and_missing_industry():
    base = {
        "cash": Decimal("20000"),
        "market_value": Decimal("50000"),
        "nav": Decimal("70000"),
        "missing": ["600036.SH"],
        "stale": ["601318.SH"],
        "nav_complete": False,
        "tolerance_pct": 20.0,
        "positions": 3,
        "current_drawdown_pct": None,
        "unknown_industry": ["999999.SZ"],
        "industry_shock_available": False,
        "industry_shock": None,
    }
    results = [
        StressResult(
            drop_pct=20,
            shocked_nav=Decimal("60000"),
            loss=Decimal("10000"),
            loss_pct=14.29,
            cash_weight_after=33.3,
            breach=False,
            scenario_breach=None,
            combined_drawdown_pct=None,
            combined_breach=None,
            breach_available=False,
        )
    ]
    card = format_stress_card(base, results, ["600036.SH", "601318.SH"])
    assert "已计价基准净值（不完整）" in card
    assert "触线暂不可判定" in card
    assert "缺行情未纳入情景重估：600036.SH" in card
    assert "行情过期" in card and "601318.SH" in card
    assert "均无行业分类" in card
    assert "999999.SZ" in card
    assert "未触线" not in card
