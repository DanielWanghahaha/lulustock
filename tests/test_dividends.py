import asyncio
from datetime import date

from app.domain.dividends import (
    compute_dividend_metrics,
    dividend_screen_reject_reason,
    parse_dividend_event,
    parse_dividend_events,
    trailing_cash_per_share,
    years_paid_in_window,
)
from app.providers.dividends import fetch_dividend_history
from app.providers.fundamentals import parse_tencent_last_prices
from app.services.screening_service import (
    normalize_score,
    score_dividend_components,
    score_value_components,
    select_dividend_candidates,
)
from app.storage.models import Security
from decimal import Decimal


AS_OF = date(2026, 12, 21)


def _cmb_rows() -> list[dict]:
    """招商银行风格样本：PRETAX_BONUS_RMB 为每 10 股派息。"""
    return [
        {
            "REPORT_DATE": "2026-06-30 00:00:00",
            "EX_DIVIDEND_DATE": None,
            "PRETAX_BONUS_RMB": 10.43,
            "ASSIGN_PROGRESS": "董事会决议通过",
            "BASIC_EPS": 2.98,
        },
        {
            "REPORT_DATE": "2025-12-31 00:00:00",
            "EX_DIVIDEND_DATE": "2026-07-10 00:00:00",
            "PRETAX_BONUS_RMB": 10.03,
            "ASSIGN_PROGRESS": "实施分配",
            "BASIC_EPS": 5.7,
        },
        {
            "REPORT_DATE": "2025-06-30 00:00:00",
            "EX_DIVIDEND_DATE": "2026-01-16 00:00:00",
            "PRETAX_BONUS_RMB": 10.13,
            "ASSIGN_PROGRESS": "实施分配",
            "BASIC_EPS": 2.89,
        },
        {
            "REPORT_DATE": "2024-12-31 00:00:00",
            "EX_DIVIDEND_DATE": "2025-07-11 00:00:00",
            "PRETAX_BONUS_RMB": 20.0,
            "ASSIGN_PROGRESS": "实施分配",
            "BASIC_EPS": 5.66,
        },
        {
            "REPORT_DATE": "2023-12-31 00:00:00",
            "EX_DIVIDEND_DATE": "2024-07-11 00:00:00",
            "PRETAX_BONUS_RMB": 19.72,
            "ASSIGN_PROGRESS": "实施分配",
            "BASIC_EPS": 5.63,
        },
    ]


def test_pretax_bonus_is_per_ten_shares():
    event = parse_dividend_event(_cmb_rows()[1])
    assert event is not None
    assert event.implemented is True
    assert event.cash_per_10 == 10.03
    assert event.cash_per_share == 1.003


def test_unimplemented_plan_is_excluded_from_ttm_and_continuity():
    events = parse_dividend_events(_cmb_rows())
    pending = events[0]
    assert pending.implemented is False
    dps = trailing_cash_per_share(events, AS_OF)
    # 2026-07-10 1.003 + 2026-01-16 1.013；董事会预案 1.043 不计入
    assert dps == 2.016
    assert years_paid_in_window(events, AS_OF) == 3


def test_trailing_yield_uses_unadjusted_price():
    metrics = compute_dividend_metrics(_cmb_rows(), price=42.52, as_of=AS_OF)
    assert metrics.fetch_ok is True
    assert metrics.dps_ttm == 2.016
    assert metrics.dividend_yield_pct == round(2.016 / 42.52 * 100, 2)
    assert metrics.years_paid_3y == 3
    # 2025 年中期 1.013 + 年度 1.003，除以年报 EPS 5.7
    assert metrics.payout_ratio_pct == round(2.016 / 5.7 * 100, 2)
    assert dividend_screen_reject_reason(metrics) is None


def test_low_yield_or_sparse_history_is_rejected():
    cheap = compute_dividend_metrics(_cmb_rows(), price=120.0, as_of=AS_OF)
    assert cheap.dividend_yield_pct is not None and cheap.dividend_yield_pct < 3
    assert "股息率" in (dividend_screen_reject_reason(cheap) or "")

    sparse_rows = [
        {
            "REPORT_DATE": "2025-12-31 00:00:00",
            "EX_DIVIDEND_DATE": "2026-07-10 00:00:00",
            "PRETAX_BONUS_RMB": 20.0,
            "ASSIGN_PROGRESS": "实施分配",
            "BASIC_EPS": 2.0,
        }
    ]
    sparse = compute_dividend_metrics(sparse_rows, price=40.0, as_of=AS_OF)
    assert sparse.years_paid_3y == 1
    assert "现金分红" in (dividend_screen_reject_reason(sparse) or "")


def test_empty_history_is_successful_fetch_but_fails_screen():
    metrics = compute_dividend_metrics([], price=10.0, as_of=AS_OF)
    assert metrics.fetch_ok is True
    assert metrics.dps_ttm == 0
    assert metrics.dividend_yield_pct == 0
    assert dividend_screen_reject_reason(metrics) is not None


def test_fetch_failure_does_not_look_like_zero_yield():
    metrics = compute_dividend_metrics(None, price=10.0, as_of=AS_OF, fetch_ok=False)
    assert metrics.fetch_ok is False
    assert metrics.dividend_yield_pct is None
    assert dividend_screen_reject_reason(metrics) == "分红数据获取失败"


def test_payout_above_100_is_rejected():
    rows = [
        {
            "REPORT_DATE": "2025-12-31 00:00:00",
            "EX_DIVIDEND_DATE": "2026-06-01 00:00:00",
            "PRETAX_BONUS_RMB": 30.0,
            "ASSIGN_PROGRESS": "实施分配",
            "BASIC_EPS": 1.0,
        },
        {
            "REPORT_DATE": "2024-12-31 00:00:00",
            "EX_DIVIDEND_DATE": "2025-06-01 00:00:00",
            "PRETAX_BONUS_RMB": 30.0,
            "ASSIGN_PROGRESS": "实施分配",
            "BASIC_EPS": 1.0,
        },
    ]
    metrics = compute_dividend_metrics(rows, price=20.0, as_of=AS_OF)
    assert metrics.payout_ratio_pct == 300.0
    assert "支付率" in (dividend_screen_reject_reason(metrics) or "")


def test_parse_tencent_batch_prices():
    text = (
        'v_sh600036="1~招商银行~600036~42.52~42.78~";\n'
        'v_sz000001="51~平安银行~000001~11.77~11.70~";\n'
        'v_sh601088="1~中国神华~601088~50.15~50.99~";\n'
    )
    prices = parse_tencent_last_prices(text)
    assert prices["600036.SH"] == 42.52
    assert prices["000001.SZ"] == 11.77
    assert prices["601088.SH"] == 50.15


def test_governance_points_removed_and_scores_normalized():
    metrics = compute_dividend_metrics(_cmb_rows(), price=42.52, as_of=AS_OF)
    score, components = score_dividend_components(
        pb=1.0,
        profit_yoy=5.0,
        rev_yoy=3.0,
        ocf=1.2,
        metrics=metrics,
        dividend_data_used=True,
    )
    assert "治理(未评分)" not in components
    assert "股息率" in components
    assert 0 <= score <= 100

    value_score, value_components = score_value_components(
        pe=10.0, roe=20.0, profit_yoy=8.0, rev_yoy=6.0, ocf=1.0
    )
    assert "治理(未评分)" not in value_components
    # 质量25 + 现金流25 + 估值12.5 + 增长15 = 77.5，按旧满分 90 归一
    assert value_score == normalize_score(77.5, 90.0)
    assert value_score != 82.5  # 旧口径会再加固定治理 5 分且不归一


def test_degraded_dividend_score_does_not_add_governance():
    score, components = score_dividend_components(
        pb=1.0,
        profit_yoy=5.0,
        rev_yoy=3.0,
        ocf=1.2,
        metrics=None,
        dividend_data_used=False,
    )
    assert "治理(未评分)" not in components
    assert "分红可持续(代理)" in components
    # 代理30 + 现金流25 + 稳定20 + 估值7.5 = 82.5，按 90 归一，不再加治理 5 分
    assert score == normalize_score(82.5, 90.0)


def test_select_dividend_candidates_keeps_high_yield_and_skips_failures():
    good = Security(symbol="600036.SH", name="招商银行", market="SH", pe=Decimal("7"), pb=Decimal("1"), mktcap_yi=Decimal("900"))
    weak = Security(symbol="600000.SH", name="示例", market="SH", pe=Decimal("8"), pb=Decimal("0.8"), mktcap_yi=Decimal("800"))
    failed = Security(symbol="601000.SH", name="失败", market="SH", pe=Decimal("9"), pb=Decimal("0.9"), mktcap_yi=Decimal("700"))
    metrics = {
        "600036.SH": compute_dividend_metrics(_cmb_rows(), price=42.52, as_of=AS_OF),
        "600000.SH": compute_dividend_metrics(_cmb_rows(), price=120.0, as_of=AS_OF),
        "601000.SH": compute_dividend_metrics(None, price=10.0, as_of=AS_OF, fetch_ok=False),
    }
    selected, stats = select_dividend_candidates([good, weak, failed], metrics)
    assert [s.symbol for s in selected] == ["600036.SH"]
    assert stats == {"passed": 1, "rejected": 1, "fetch_failed": 1}


def test_bj_symbol_is_treated_as_fetch_failure():
    ok, rows = asyncio.run(fetch_dividend_history("430047.BJ"))
    assert ok is False
    assert rows == []
