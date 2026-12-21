from decimal import Decimal
from types import SimpleNamespace

from app.domain.screening_universe import (
    FINANCIAL_ENRICH_N,
    filter_screening_universe,
    is_st_or_delisting_name,
    is_unsupported_screening_market,
    screening_exclude_reason,
    select_dividend_fetch_universe,
    select_fallback_enrichment_candidates,
    select_value_enrichment_candidates,
)
from app.services.screening_service import SCREEN_CRITERIA, run_screening


def _sec(symbol: str, name: str, pe: float, pb: float, mkt: float, market: str | None = None):
    suffix = symbol.rsplit(".", 1)[-1]
    return SimpleNamespace(
        symbol=symbol,
        name=name,
        market=market or suffix,
        pe=Decimal(str(pe)),
        pb=Decimal(str(pb)),
        mktcap_yi=Decimal(str(mkt)),
    )


def test_st_and_delisting_names_are_detected():
    assert is_st_or_delisting_name("ST人福")
    assert is_st_or_delisting_name("*ST九鼎")
    assert is_st_or_delisting_name("＊ST康乐")
    assert is_st_or_delisting_name("退市海润")
    assert is_st_or_delisting_name("乐视退")
    assert is_st_or_delisting_name("st明诚")
    assert not is_st_or_delisting_name("招商银行")
    assert not is_st_or_delisting_name("中国神华")


def test_bj_symbols_are_unsupported_until_providers_cover_them():
    assert is_unsupported_screening_market("920138.BJ")
    assert is_unsupported_screening_market("430047.BJ", "BJ")
    assert not is_unsupported_screening_market("600036.SH", "SH")
    assert screening_exclude_reason("920138.BJ", "杰理科技", "BJ") == "北交所暂不支持财务与行情"
    assert screening_exclude_reason("600079.SH", "ST人福", "SH") == "ST或退市风险"
    assert screening_exclude_reason("600036.SH", "招商银行", "SH") is None


def test_filter_drops_st_and_bj_but_keeps_normal_names():
    rows = [
        _sec("600036.SH", "招商银行", 7.5, 0.91, 10723),
        _sec("600079.SH", "ST人福", 19.5, 1.78, 363),
        _sec("920138.BJ", "杰理科技", 18.1, 2.0, 117),
        _sec("000001.SZ", "平安银行", 5.7, 0.48, 2284),
    ]
    kept = filter_screening_universe(rows)
    assert [row.symbol for row in kept] == ["600036.SH", "000001.SZ"]


def _value_universe() -> list:
    rows = []
    # 25 cheap banks / builders that old PE-asc top 20 would monopolize
    for i in range(25):
        rows.append(_sec(f"601{i:03d}.SH", f"低PE{i}", 4.0 + i * 0.05, 0.4, 400 + i))
    # quality large caps with higher PE that cheapest-first never scored
    rows.extend(
        [
            _sec("600941.SH", "中国移动", 16.3, 1.61, 22528),
            _sec("000333.SZ", "美的集团", 15.9, 3.10, 6891),
            _sec("601088.SH", "中国神华", 18.9, 2.47, 10966),
            _sec("300750.SZ", "宁德时代", 12.9, 2.50, 9662),
            _sec("600036.SH", "招商银行", 7.5, 0.91, 10723),
        ]
    )
    # mid PE names to fill the composite bucket
    for i in range(40):
        rows.append(_sec(f"002{i:03d}.SZ", f"中盘{i}", 9.5 + (i % 5) * 0.2, 1.2, 150 + i))
    rows.append(_sec("600079.SH", "ST人福", 19.5, 1.78, 363))
    rows.append(_sec("920138.BJ", "杰理科技", 18.1, 2.0, 117))
    return rows


def test_value_prescreen_is_about_sixty_and_not_pure_cheapest_pe():
    selected = select_value_enrichment_candidates(_value_universe(), FINANCIAL_ENRICH_N)
    symbols = {row.symbol for row in selected}
    names = {row.name for row in selected}
    assert len(selected) == 60
    assert "中国移动" in names
    assert "美的集团" in names
    assert "中国神华" in names
    assert "宁德时代" in names
    assert "低PE0" in names  # still keep a cheap sleeve
    assert "ST人福" not in names
    assert "920138.BJ" not in symbols
    cheapest20 = {
        row.symbol
        for row in sorted(_value_universe(), key=lambda row: float(row.pe))[:20]
        if row.market != "BJ" and "ST" not in row.name
    }
    assert symbols != cheapest20
    assert any(float(row.pe) >= 15 for row in selected)


def test_value_prescreen_keeps_all_when_universe_is_small():
    rows = [
        _sec("600036.SH", "招商银行", 7.5, 0.91, 10723),
        _sec("601088.SH", "中国神华", 18.9, 2.47, 10966),
    ]
    selected = select_value_enrichment_candidates(rows, 60)
    assert [row.symbol for row in selected] == ["600036.SH", "601088.SH"]


def _dividend_universe() -> list:
    rows = []
    for i in range(50):
        rows.append(_sec(f"600{i:03d}.SH", f"低PB{i}", 6.0, 0.30 + i * 0.01, 400 + i))
    rows.extend(
        [
            _sec("601318.SH", "中国平安", 7.0, 0.93, 9744),
            _sec("601628.SH", "中国人寿", 6.3, 1.49, 9734),
            _sec("601857.SH", "中国石油", 14.3, 1.38, 22493),
            _sec("600938.SH", "中国海油", 11.5, 1.67, 14107),
        ]
    )
    rows.append(_sec("600079.SH", "ST人福", 8.0, 1.20, 363))
    rows.append(_sec("920186.BJ", "中科仪", 12.0, 1.50, 132))
    return rows


def test_dividend_fetch_universe_keeps_higher_pb_quality_names():
    universe = _dividend_universe()
    selected = select_dividend_fetch_universe(universe, cap=120)
    names = {row.name for row in selected}
    cheapest50 = {row.name for row in sorted(universe, key=lambda row: float(row.pb))[:50]}
    assert "中国平安" in names
    assert "中国人寿" in names
    assert "中国石油" in names
    assert "中国海油" in names
    assert "中国人寿" not in cheapest50
    assert "ST人福" not in names
    assert all(not row.symbol.endswith(".BJ") for row in selected)
    # 当前构造样本不足 120，应全部保留合格沪深股票
    assert len(selected) == 54


def test_dividend_fetch_cap_uses_composite_rank_not_lowest_pb():
    rows = [_sec(f"600{i:03d}.SH", f"低PB{i}", 6.0, 0.20 + i * 0.01, 350) for i in range(130)]
    rows.append(_sec("601398.SH", "工商银行", 8.6, 1.85, 30722))
    selected = select_dividend_fetch_universe(rows, cap=120)
    assert len(selected) == 120
    assert any(row.name == "工商银行" for row in selected)
    lowest_pb_120 = {row.symbol for row in sorted(rows, key=lambda row: float(row.pb))[:120]}
    assert "601398.SH" not in lowest_pb_120


def test_dividend_fallback_enriches_sixty_with_composite_rank():
    rows = [_sec(f"600{i:03d}.SH", f"样本{i}", 5.0 + i * 0.05, 0.4 + i * 0.01, 400 + i * 20) for i in range(80)]
    selected = select_fallback_enrichment_candidates(rows, 60)
    assert len(selected) == 60
    cheapest20 = {row.symbol for row in sorted(rows, key=lambda row: float(row.pb))[:20]}
    assert {row.symbol for row in selected} != cheapest20


def test_screening_notes_and_default_enrich_size():
    assert FINANCIAL_ENRICH_N == 60
    assert "约 60" in SCREEN_CRITERIA["value"]["note"]
    assert "ST" in SCREEN_CRITERIA["value"]["note"]
    assert "ST" in SCREEN_CRITERIA["dividend"]["note"]
    assert "最多 60" in SCREEN_CRITERIA["dividend"]["note"]
    assert run_screening.__defaults__[0] == 60
