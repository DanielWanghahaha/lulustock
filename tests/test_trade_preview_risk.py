from dataclasses import dataclass
from decimal import Decimal

from app.domain.trade_preview_risk import (
    BookSnapshot,
    apply_buy,
    format_buy_risk_section,
    measure_book,
    worsen_notes,
)


@dataclass
class _Finding:
    level: str
    code: str
    message: str


def _book(**kwargs) -> BookSnapshot:
    defaults = dict(
        cash=Decimal("20000"),
        quantities={"600036.SH": Decimal("1000"), "601088.SH": Decimal("1000")},
        closes={"600036.SH": Decimal("40"), "601088.SH": Decimal("40")},
        industries={"600036.SH": "银行", "601088.SH": "煤炭"},
        em2016={},
    )
    defaults.update(kwargs)
    return BookSnapshot(**defaults)


def test_buy_preview_lists_current_findings_and_does_not_block():
    findings = [
        _Finding("yellow", "R01", "集中度超限：招商银行 仓位 9.0%"),
        _Finding("yellow", "R11", "观察价位触达：不应出现在买入预览"),
        _Finding("red", "R07", "当前回撤 16.0% ≥ 15%：暂停新增风险仓位建议"),
    ]
    text = format_buy_risk_section(
        findings,
        ["当前回撤已要求暂停新增风险仓或紧急复核，本次买入会增加风险仓位。"],
    )
    assert "当前风险提示" in text
    assert "[R01]" in text
    assert "[R07]" in text
    assert "R11" not in text
    assert "不拦截登记" in text
    assert "不会因为上述提示拒绝登记" in text
    assert "本次买入会增加风险仓位" in text


def test_buy_worsens_single_stock_and_cash_limits():
    # 净值 100000：招行 40000=40%，煤炭 40000，现金 20000
    before_book = _book()
    after_book = apply_buy(
        before_book,
        symbol="600036.SH",
        quantity=Decimal("100"),
        trade_price=Decimal("40"),
        cash_delta=Decimal("-4000"),
    )
    before = measure_book(before_book)
    after = measure_book(after_book)
    notes = worsen_notes(
        before,
        after,
        symbol="600036.SH",
        industry="银行",
        cyclical=False,
        limits={"max_single_stock_weight": 0.08, "min_liquid_reserve_weight": 0.15},
        findings_codes={"R01"},
    )
    assert any("加重单票超限" in n for n in notes)
    # 现金原本 20%，买入后更低但仍可能高于 15%；这里现金 20000/100000=20%
    # 再买 4000 后现金 16000 / 100000 = 16%，仍高于 15%，不应报现金超限
    assert not any("现金" in n for n in notes)


def test_buy_that_breaks_cash_floor_is_noted():
    before_book = _book(cash=Decimal("16000"), quantities={"600036.SH": Decimal("2100")}, closes={"600036.SH": Decimal("40")}, industries={"600036.SH": "银行"})
    # nav = 16000 + 84000 = 100000, cash 16%
    after_book = apply_buy(
        before_book,
        symbol="600036.SH",
        quantity=Decimal("100"),
        trade_price=Decimal("40"),
        cash_delta=Decimal("-4000"),
    )
    notes = worsen_notes(
        measure_book(before_book),
        measure_book(after_book),
        symbol="600036.SH",
        industry="银行",
        cyclical=False,
        limits={"min_liquid_reserve_weight": 0.15, "max_single_stock_weight": 0.90},
        findings_codes=set(),
    )
    assert any("现金将低于下限" in n or "加重现金不足" in n for n in notes)


def test_buy_worsens_industry_and_cyclical_limits():
    before_book = BookSnapshot(
        cash=Decimal("20000"),
        quantities={"601088.SH": Decimal("700"), "601225.SH": Decimal("100"), "600036.SH": Decimal("200")},
        closes={
            "601088.SH": Decimal("40"),
            "601225.SH": Decimal("40"),
            "600036.SH": Decimal("40"),
        },
        industries={"601088.SH": "煤炭", "601225.SH": "煤炭", "600036.SH": "银行"},
    )
    # 煤炭 32000=32%，周期仓 32%，银行 8000，现金 20000，净值 100000
    after_book = apply_buy(
        before_book,
        symbol="601225.SH",
        quantity=Decimal("50"),
        trade_price=Decimal("40"),
        cash_delta=Decimal("-2000"),
    )
    notes = worsen_notes(
        measure_book(before_book),
        measure_book(after_book),
        symbol="601225.SH",
        industry="煤炭",
        cyclical=True,
        limits={"max_industry_weight": 0.25, "max_cyclical_weight": 0.15, "max_single_stock_weight": 0.50},
        findings_codes={"R02", "R03"},
    )
    assert any("加重行业超限" in n and "煤炭" in n for n in notes)
    assert any("加重周期仓超限" in n for n in notes)


def test_missing_price_and_unknown_industry_are_explicit():
    before_book = BookSnapshot(
        cash=Decimal("20000"),
        quantities={"600036.SH": Decimal("1000"), "999999.SZ": Decimal("100")},
        closes={"600036.SH": Decimal("40")},
        industries={"600036.SH": "银行", "999999.SZ": None},
    )
    after_book = apply_buy(
        before_book,
        symbol="999999.SZ",
        quantity=Decimal("100"),
        trade_price=Decimal("10"),
        cash_delta=Decimal("-1000"),
    )
    assert "999999.SZ" in after_book.provisional_symbols
    notes = worsen_notes(
        measure_book(before_book),
        measure_book(after_book),
        symbol="999999.SZ",
        industry=None,
        cyclical=False,
        limits={},
        findings_codes={"R10"},
    )
    assert any("行情不完整" in n for n in notes)

    priced_unknown = BookSnapshot(
        cash=Decimal("50000"),
        quantities={"999999.SZ": Decimal("1000")},
        closes={"999999.SZ": Decimal("10")},
        industries={"999999.SZ": None},
    )
    after_unknown = apply_buy(
        priced_unknown,
        symbol="999999.SZ",
        quantity=Decimal("100"),
        trade_price=Decimal("10"),
        cash_delta=Decimal("-1000"),
    )
    unknown_notes = worsen_notes(
        measure_book(priced_unknown),
        measure_book(after_unknown),
        symbol="999999.SZ",
        industry=None,
        cyclical=False,
        limits={},
        findings_codes=set(),
    )
    assert any("行业分类缺失" in n for n in unknown_notes)


def test_empty_findings_still_states_recording_is_allowed():
    text = format_buy_risk_section([], [])
    assert "当前无组合风险提示" in text
    assert "不会因为上述提示拒绝登记" in text
