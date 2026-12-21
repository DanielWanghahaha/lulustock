from datetime import date, datetime
from decimal import Decimal

from app.domain.performance import (
    ExternalFlow,
    NavSnapshot,
    build_unit_nav_series,
    current_drawdown,
    cumulative_return,
    external_flow_amount,
    max_drawdown,
    period_return,
)
from app.storage.models import TradeDirection


def _snap(day: int, nav: str, complete: bool = True, hour: int = 16) -> NavSnapshot:
    d = date(2026, 12, day)
    return NavSnapshot(
        trade_date=d,
        nav=Decimal(nav),
        complete=complete,
        computed_at=datetime(2026, 12, day, hour, 0, 0),
    )


def _flow(day: int, amount: str, hour: int = 10) -> ExternalFlow:
    return ExternalFlow(
        amount=Decimal(amount),
        created_at=datetime(2026, 12, day, hour, 0, 0),
        trade_date=date(2026, 12, day),
    )


def test_deposit_does_not_inflate_return():
    snaps = [_snap(1, "100"), _snap(2, "200")]
    flows = [_flow(2, "100")]
    series = build_unit_nav_series(snaps, flows)
    assert series[0].unit_nav == Decimal("1")
    assert series[1].unit_nav == Decimal("1")
    assert period_return(series) == Decimal("0.0000")
    # 账户净值翻倍，但那是入金，不是投资收益
    assert series[1].nav / series[0].nav - 1 == Decimal("1")


def test_withdrawal_does_not_create_false_drawdown():
    snaps = [_snap(1, "100"), _snap(2, "60")]
    flows = [_flow(2, "-40")]
    series = build_unit_nav_series(snaps, flows)
    assert series[1].unit_nav == Decimal("1")
    assert current_drawdown(series) == Decimal("0.0000")
    raw_dd = (Decimal("100") - Decimal("60")) / Decimal("100")
    assert raw_dd == Decimal("0.4")


def test_deposit_does_not_hide_existing_drawdown():
    snaps = [_snap(1, "100"), _snap(2, "90"), _snap(3, "110")]
    flows = [_flow(3, "20")]
    series = build_unit_nav_series(snaps, flows)
    assert series[1].unit_nav == Decimal("0.9")
    assert abs(series[2].unit_nav - Decimal("0.9")) < Decimal("0.0000000001")
    assert current_drawdown(series) == Decimal("0.1000")


def test_investment_loss_after_deposit_is_measured_on_unit_nav():
    snaps = [_snap(1, "100"), _snap(2, "200"), _snap(3, "180")]
    flows = [_flow(2, "100")]
    series = build_unit_nav_series(snaps, flows)
    assert series[1].unit_nav == Decimal("1")
    assert series[2].unit_nav == Decimal("0.9")
    assert period_return(series) == Decimal("-0.1000")
    assert current_drawdown(series) == Decimal("0.1000")


def test_dividend_counts_as_investment_return():
    snaps = [_snap(1, "100"), _snap(2, "105")]
    # 分红不是外部现金流
    series = build_unit_nav_series(snaps, [])
    assert series[1].unit_nav == Decimal("1.05")
    assert period_return(series) == Decimal("0.0500")
    assert external_flow_amount(TradeDirection.dividend, cash_delta=Decimal("5")) == Decimal("0")


def test_incomplete_snapshot_is_skipped_but_gap_flow_still_adjusts_units():
    snaps = [
        _snap(1, "100"),
        _snap(2, "50", complete=False),  # 过期行情导致市值被低估
        _snap(3, "210"),
    ]
    flows = [_flow(2, "100")]
    series = build_unit_nav_series(snaps, flows)
    assert [p.trade_date.day for p in series] == [1, 3]
    assert series[1].net_external_flow == Decimal("100")
    # 210 / (100 + 100) = 1.05，中间不完整快照不进入序列
    assert series[1].unit_nav == Decimal("1.05")
    assert period_return(series) == Decimal("0.0500")


def test_seed_after_inception_is_external_in_kind_flow():
    snaps = [_snap(1, "100"), _snap(2, "180")]
    flows = [_flow(2, "80")]  # 追加导入市值 80，行情本身未变
    series = build_unit_nav_series(snaps, flows)
    assert series[1].unit_nav == Decimal("1")
    assert external_flow_amount(
        TradeDirection.seed,
        gross_amount=Decimal("70"),
        quantity=Decimal("10"),
        price=Decimal("7"),
        seed_market_value=Decimal("80"),
    ) == Decimal("80")


def test_buy_sell_are_not_external_flows():
    assert external_flow_amount(TradeDirection.buy, cash_delta=Decimal("-1000")) == Decimal("0")
    assert external_flow_amount(TradeDirection.sell, cash_delta=Decimal("1000")) == Decimal("0")
    assert external_flow_amount(TradeDirection.deposit, cash_delta=Decimal("500")) == Decimal("500")
    assert external_flow_amount(TradeDirection.withdraw, cash_delta=Decimal("-200")) == Decimal("-200")


def test_max_drawdown_uses_running_peak_on_unit_nav():
    snaps = [_snap(1, "100"), _snap(2, "80"), _snap(3, "120")]
    series = build_unit_nav_series(snaps, [])
    # 真实最大回撤是 100→80 的 20%，不是用区间最高 120 去除最低 80
    assert max_drawdown(series) == Decimal("0.2000")
    naive = (Decimal("120") - Decimal("80")) / Decimal("120")
    assert naive > Decimal("0.20")


def test_full_withdrawal_restarts_unit_nav_on_new_capital():
    snaps = [_snap(1, "100"), _snap(2, "0"), _snap(3, "50")]
    flows = [_flow(2, "-100"), _flow(3, "50")]
    series = build_unit_nav_series(snaps, flows)
    assert [p.trade_date.day for p in series] == [1, 3]
    assert series[-1].unit_nav == Decimal("1")
    assert cumulative_return(series) == Decimal("0.0000")


def test_inception_flows_are_already_in_first_nav():
    snaps = [_snap(1, "100"), _snap(2, "110")]
    flows = [_flow(1, "100", hour=9)]  # 首个快照之前的入金已体现在起始净值
    series = build_unit_nav_series(snaps, flows)
    assert series[0].units == Decimal("100")
    assert series[1].unit_nav == Decimal("1.1")
    assert period_return(series) == Decimal("0.1000")
