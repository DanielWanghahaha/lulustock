from decimal import Decimal

from app.domain.industry import (
    canonical_industry,
    industry_from_institution_list,
    is_cyclical,
    resolve_industry,
)
from app.domain.industry_exposure import (
    classify_holding,
    compute_industry_exposure,
    evaluate_industry_limits,
)
from app.providers.industry import parse_company_survey


def test_parse_company_survey_reads_em2016():
    parsed = parse_company_survey(
        {
            "jbzl": [
                {
                    "SECURITY_NAME_ABBR": "中国神华",
                    "EM2016": "化石能源-煤炭-煤炭开采洗选",
                    "INDUSTRYCSRC1": "采矿业-煤炭开采和洗选业",
                }
            ]
        }
    )
    assert parsed is not None
    assert parsed["em2016"] == "化石能源-煤炭-煤炭开采洗选"
    assert parsed["name"] == "中国神华"
    assert parse_company_survey({"jbzl": []}) is None
    assert parse_company_survey({"jbzl": [{"EM2016": "", "INDUSTRYCSRC1": ""}]}) is None


def test_canonical_industry_splits_banks_insurers_and_energy():
    assert canonical_industry("金融-银行-股份制与城商行") == "银行"
    assert canonical_industry("金融-银行-国有银行") == "银行"
    assert canonical_industry("金融-非银行金融-保险") == "保险"
    assert canonical_industry("金融-非银行金融-证券") == "证券"
    assert canonical_industry("金融-非银行金融-多元金融") == "多元金融"
    assert canonical_industry("化石能源-煤炭-煤炭开采洗选") == "煤炭"
    assert canonical_industry("化石能源-石油天然气-石油加工") == "石油石化"
    assert canonical_industry("钢铁-钢铁-普钢") == "钢铁"
    assert canonical_industry("有色金属-贵金属-黄金") == "有色金属"
    assert canonical_industry("基础化工-化学原料-聚氨酯") == "基础化工"
    assert canonical_industry("交通运输-港口航运-航运") == "航运"
    assert canonical_industry("交通运输-港口航运-港口") == "港口"
    assert canonical_industry("交通运输-航空机场-航空") == "航空机场"
    assert canonical_industry("农林牧渔-畜牧业-养殖") == "养殖"
    assert canonical_industry("农林牧渔-畜牧业-饲料") == "农林牧渔"
    assert canonical_industry("建材-水泥-水泥") == "水泥"
    assert canonical_industry("食品饮料-饮料-白酒") == "食品饮料"
    assert canonical_industry("") is None


def test_cyclical_definition_matches_review_examples():
    assert is_cyclical(em2016="化石能源-煤炭-煤炭开采洗选")
    assert is_cyclical(em2016="钢铁-钢铁-普钢")
    assert is_cyclical(em2016="有色金属-基本金属-铝")
    assert is_cyclical(em2016="基础化工-化学原料-聚氨酯")
    assert is_cyclical(em2016="化石能源-石油天然气-石油天然气开采")
    assert is_cyclical(em2016="交通运输-港口航运-航运")
    assert is_cyclical(em2016="农林牧渔-畜牧业-养殖")
    assert is_cyclical(em2016="建材-水泥-水泥")
    assert not is_cyclical(em2016="交通运输-港口航运-港口")
    assert not is_cyclical(em2016="交通运输-航空机场-航空")
    assert not is_cyclical(em2016="农林牧渔-畜牧业-饲料")
    assert not is_cyclical(em2016="金融-银行-国有银行")
    assert not is_cyclical(em2016="食品饮料-饮料-白酒")
    assert not is_cyclical(industry_name="银行")


def test_financial_institution_list_is_fallback_when_f10_missing():
    assert industry_from_institution_list("601288.SH") == "银行"
    assert industry_from_institution_list("601318.SH") == "保险"
    assert industry_from_institution_list("600030.SH") == "证券"
    assert industry_from_institution_list("601088.SH") is None
    assert resolve_industry("601398.SH") == "银行"
    holding = classify_holding("601088.SH", em2016="化石能源-煤炭-煤炭开采洗选")
    assert holding.industry == "煤炭"
    assert holding.cyclical is True


def _exposure(rows: list[tuple[str, str, str]], cash_weight: str = "0.20"):
    """rows: (symbol, industry em2016 or '', weight of NAV). NAV = 100."""
    nav = Decimal("100")
    cash = nav * Decimal(cash_weight)
    equity = nav - cash
    holdings = []
    classifications = {}
    total_w = sum(Decimal(w) for _, _, w in rows)
    for symbol, em2016, weight in rows:
        value = nav * Decimal(weight)
        holdings.append((symbol, value))
        classifications[symbol] = classify_holding(symbol, em2016=em2016 or None)
    # 若给定权重之和 + 现金 != 1，测试仍按传入市值 / nav 计算
    _ = equity, total_w
    return compute_industry_exposure(holdings, classifications, nav)


def test_bank_plus_insurance_below_single_limit_but_top2_can_warn():
    exposure = _exposure(
        [
            ("601398.SH", "金融-银行-国有银行", "0.24"),
            ("601939.SH", "金融-银行-国有银行", "0.04"),
            ("601318.SH", "金融-非银行金融-保险", "0.22"),
        ]
    )
    assert exposure.industry_weights["银行"] == Decimal("0.28")
    findings = evaluate_industry_limits(exposure, {"max_industry_weight": 0.25})
    codes = [f.code for f in findings]
    assert "R02" in codes
    bank = next(f for f in findings if f.code == "R02")
    assert bank.level == "yellow"
    assert "银行" in bank.message


def test_industry_red_threshold_and_policy_override():
    exposure = _exposure([("601398.SH", "金融-银行-国有银行", "0.36")])
    findings = evaluate_industry_limits(exposure, {})
    red = next(f for f in findings if f.code == "R02")
    assert red.level == "red"

    mild = _exposure([("601398.SH", "金融-银行-国有银行", "0.22")])
    assert evaluate_industry_limits(mild, {"max_industry_weight": 0.25}) == []
    overridden = evaluate_industry_limits(mild, {"max_industry_weight": 0.20})
    assert any(f.code == "R02" and f.level == "yellow" for f in overridden)


def test_coal_and_nonferrous_trigger_cyclical_limit():
    exposure = _exposure(
        [
            ("601088.SH", "化石能源-煤炭-煤炭开采洗选", "0.10"),
            ("601899.SH", "有色金属-贵金属-黄金", "0.08"),
            ("600519.SH", "食品饮料-饮料-白酒", "0.20"),
        ]
    )
    assert exposure.cyclical_weight == Decimal("0.18")
    findings = evaluate_industry_limits(exposure, {"max_cyclical_weight": 0.15})
    cyclical = next(f for f in findings if f.code == "R03")
    assert cyclical.level == "yellow"
    assert "周期仓" in cyclical.message
    assert "煤炭" in cyclical.message
    assert "有色金属" in cyclical.message
    # 单行业未过 25%，白酒 20% 也不过
    assert not any(f.code == "R02" for f in findings)


def test_unknown_industry_is_explicit_and_not_silently_bucketed():
    exposure = _exposure(
        [
            ("601088.SH", "化石能源-煤炭-煤炭开采洗选", "0.10"),
            ("999999.SZ", "", "0.30"),
        ]
    )
    assert exposure.unknown_symbols == ["999999.SZ"]
    assert "未知" not in exposure.industry_weights
    findings = evaluate_industry_limits(
        exposure, {}, names={"999999.SZ": "测试股份"}
    )
    missing = next(f for f in findings if f.code == "R12")
    assert "测试股份(999999.SZ)" in missing.message
    assert "可能被低估" in missing.message
    # 未知 30% 不会被算进煤炭，煤炭仍低于 25%
    assert exposure.industry_weights["煤炭"] == Decimal("0.10")
    assert not any(f.code == "R02" for f in findings)


def test_top2_industries_warn_when_combined_over_45():
    exposure = _exposure(
        [
            ("600036.SH", "金融-银行-股份制与城商行", "0.24"),
            ("601318.SH", "金融-非银行金融-保险", "0.23"),
            ("600519.SH", "食品饮料-饮料-白酒", "0.10"),
        ]
    )
    findings = evaluate_industry_limits(exposure, {})
    assert any(f.code == "R09" and "银行+保险" in f.message for f in findings)
    # 各行业均未超过 25%
    assert not any(f.code == "R02" for f in findings)
