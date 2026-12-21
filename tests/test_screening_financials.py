from app.domain.debt_safety import debt_safety_score
from app.domain.financial_institutions import (
    BANK_SYMBOLS,
    classify_from_industry,
    classify_institution,
)
from app.domain.screening_financials import build_screening_financials
from app.services.screening_service import (
    _debt_safe,
    score_dividend_components,
    score_value_components,
)


def _period(
    report_date: str,
    *,
    roe: float,
    profit_yoy: float,
    rev_yoy: float = 3.0,
    debt: float = 40.0,
    ocf: float = 1.2,
    net_profit: float = 10.0,
) -> dict:
    return {
        "report_date": report_date,
        "weighted_roe_pct": roe,
        "net_profit_yoy_pct": profit_yoy,
        "revenue_yoy_pct": rev_yoy,
        "debt_ratio_pct": debt,
        "ocf_per_share": ocf,
        "net_profit": net_profit,
    }


def test_non_financial_debt_score_is_monotonic_around_old_reversal():
    scores = [_debt_safe(debt, "601088.SH") for debt in (40, 55, 69, 70, 79, 80, 85, 90)]
    assert scores[0] == 15.0
    assert scores[3] == 0.0
    assert scores[4] == 0.0
    assert scores[6] == 0.0
    assert all(left >= right for left, right in zip(scores, scores[1:]))
    # 旧逻辑：79% 得 0，85% 因 debt>80 放宽阈值反而得分
    assert _debt_safe(79.0, "601088.SH") >= _debt_safe(85.0, "601088.SH")


def test_explicit_bank_list_covers_missed_and_excludes_insurers():
    missed_by_prefix = ["601288.SH", "600000.SH", "000001.SZ", "002142.SZ", "601818.SH", "601658.SH"]
    for symbol in missed_by_prefix:
        assert classify_institution(symbol) == "bank"
        assert symbol in BANK_SYMBOLS
    assert classify_institution("601398.SH") == "bank"
    assert classify_institution("600036.SH") == "bank"
    for insurer in ("601318.SH", "601319.SH", "601336.SH", "601601.SH", "601628.SH"):
        assert classify_institution(insurer) == "insurer"
    assert classify_institution("600030.SH") == "broker"
    assert classify_institution("601088.SH") == "other"


def test_industry_text_fallback_classifies_financials():
    assert classify_from_industry("金融-银行-国有银行") == "bank"
    assert classify_from_industry("金融业-保险业") == "insurer"
    assert classify_from_industry("金融-非银行金融-证券") == "broker"
    assert classify_institution("999999.SH", "金融-银行-股份制与城商行") == "bank"


def test_bank_and_insurer_debt_curves_are_separate_and_monotonic():
    bank_scores = [debt_safety_score(debt, "601288.SH") for debt in (90, 92, 94, 96)]
    insurer_scores = [debt_safety_score(debt, "601318.SH") for debt in (88, 90, 92, 94)]
    broker_scores = [debt_safety_score(debt, "600030.SH") for debt in (78, 80, 84, 88)]
    assert bank_scores[0] == 15.0
    assert bank_scores[-1] == 0.0
    assert insurer_scores[0] == 15.0
    assert insurer_scores[-1] == 0.0
    assert broker_scores[0] == 15.0
    assert broker_scores[-1] == 0.0
    assert all(left >= right for left, right in zip(bank_scores, bank_scores[1:]))
    assert all(left >= right for left, right in zip(insurer_scores, insurer_scores[1:]))
    assert all(left >= right for left, right in zip(broker_scores, broker_scores[1:]))
    # 90% 对银行/保险仍属常态杠杆，对工商业应为 0
    assert debt_safety_score(90.0, "601288.SH") == 15.0
    assert debt_safety_score(90.0, "601318.SH") == 15.0
    assert debt_safety_score(90.0, "601088.SH") == 0.0
    # 保险、券商不走银行曲线
    assert debt_safety_score(93.0, "601318.SH") < debt_safety_score(93.0, "601288.SH")
    assert debt_safety_score(85.0, "600030.SH") < 15.0


def test_screening_uses_latest_annual_report_not_quarter():
    annuals = [
        _period("2025-12-31", roe=12.76, profit_yoy=-5.3, rev_yoy=-13.2, debt=33.2, ocf=3.78, net_profit=528.49),
        _period("2024-12-31", roe=13.55, profit_yoy=-6.5, net_profit=558.05),
        _period("2023-12-31", roe=14.52, profit_yoy=-14.3, net_profit=596.94),
    ]
    latest = [_period("2026-09-30", roe=8.81, profit_yoy=3.79, rev_yoy=8.97, debt=40.8, ocf=4.27, net_profit=444.03)]
    fin = build_screening_financials(annuals, latest)
    assert fin.report_basis == "annual"
    assert fin.report_date == "2025-12-31"
    assert fin.roe == 12.76
    assert fin.profit_yoy == -5.3
    assert fin.debt_ratio == 33.2
    assert fin.latest_report_date == "2026-09-30"
    assert fin.latest_profit_yoy == 3.79
    assert fin.veto is False


def test_annual_profit_collapse_vetoes_even_if_quarter_looks_fine():
    annuals = [_period("2025-12-31", roe=4.0, profit_yoy=-62.0, net_profit=8.0)]
    latest = [_period("2026-06-30", roe=3.0, profit_yoy=12.0, net_profit=5.0)]
    fin = build_screening_financials(annuals, latest)
    assert fin.veto is True
    assert "年报 2025-12-31" in fin.veto_reason
    assert "-62.0%" in fin.veto_reason


def test_latest_period_deterioration_is_additional_veto():
    annuals = [
        _period("2025-12-31", roe=12.0, profit_yoy=4.0, net_profit=20.0),
        _period("2024-12-31", roe=11.0, profit_yoy=3.0, net_profit=19.0),
        _period("2023-12-31", roe=10.0, profit_yoy=2.0, net_profit=18.0),
    ]
    latest = [_period("2026-09-30", roe=3.0, profit_yoy=-55.0, net_profit=4.0)]
    fin = build_screening_financials(annuals, latest)
    assert fin.roe == 12.0
    assert fin.profit_yoy == 4.0
    assert fin.veto is True
    assert "最新一期 2026-09-30" in fin.veto_reason


def test_two_annual_loss_years_veto():
    annuals = [
        _period("2025-12-31", roe=-2.0, profit_yoy=-10.0, net_profit=-3.0),
        _period("2024-12-31", roe=8.0, profit_yoy=5.0, net_profit=6.0),
        _period("2023-12-31", roe=-1.0, profit_yoy=-8.0, net_profit=-1.5),
    ]
    fin = build_screening_financials(annuals, [_period("2026-03-31", roe=1.0, profit_yoy=2.0)])
    assert fin.annual_loss_years == 2
    assert fin.veto is True
    assert "2 年亏损" in fin.veto_reason


def test_missing_annual_falls_back_to_latest_period():
    latest = [_period("2026-09-30", roe=8.8, profit_yoy=-51.0, net_profit=4.0)]
    fin = build_screening_financials([], latest)
    assert fin.report_basis == "latest_fallback"
    assert fin.report_date == "2026-09-30"
    assert fin.roe == 8.8
    assert fin.veto is True
    assert "缺年报" in fin.veto_reason


def test_value_score_uses_annual_roe_scale():
    annual_score, _ = score_value_components(
        pe=10.0, roe=12.76, profit_yoy=-5.3, rev_yoy=-13.2, ocf=3.78
    )
    quarter_score, _ = score_value_components(
        pe=10.0, roe=8.81, profit_yoy=3.79, rev_yoy=8.97, ocf=4.27
    )
    assert annual_score != quarter_score


def test_dividend_scoring_weights_unchanged_when_financials_are_annual():
    score, components = score_dividend_components(
        pb=1.0,
        profit_yoy=-5.3,
        rev_yoy=-13.2,
        ocf=3.78,
        metrics=None,
        dividend_data_used=False,
    )
    assert "治理(未评分)" not in components
    assert "分红可持续(代理)" in components
    assert 0 <= score <= 100
