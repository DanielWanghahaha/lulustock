from datetime import date, datetime, timedelta
from decimal import Decimal

from app.domain.price_adjust import (
    PriceBar,
    compute_price_stats,
    convert_threshold,
    infer_affine_adjust,
)
from app.providers.quotes import extract_kline_rows, merge_raw_and_adjusted, parse_kline_closes


def _bars_cash_dividend() -> list[PriceBar]:
    """模拟现金分红：除息前未复权减 0.98；除息日价格随分红下台阶，前复权连续。"""
    return [
        PriceBar(date(2026, 10, 21), Decimal("49.27"), Decimal("48.29")),
        PriceBar(date(2026, 10, 22), Decimal("49.94"), Decimal("48.96")),
        PriceBar(date(2026, 10, 23), Decimal("50.20"), Decimal("49.22")),
        PriceBar(date(2026, 10, 26), Decimal("49.22"), Decimal("49.22")),
        PriceBar(date(2026, 10, 27), Decimal("49.40"), Decimal("49.40")),
    ]


def test_parse_tencent_kline_uses_close_index():
    rows = [
        ["2026-12-18", "1510.000", "1516.440", "1520.000", "1508.000", "1000"],
        ["bad"],
        ["2026-12-21", "1517.170", "1500.930", "1526.500", "1492.100", "29174.000"],
    ]
    closes = parse_kline_closes(rows)
    assert closes[date(2026, 12, 18)] == 1516.44
    assert closes[date(2026, 12, 21)] == 1500.93


def test_extract_qfq_rows_falls_back_to_day_when_never_adjusted():
    node = {"day": [["2026-12-21", "120.000", "117.250", "120.000", "117.050", "1"]]}
    assert extract_kline_rows(node, "qfq") == node["day"]
    qfq_node = {"qfqday": [["2026-12-21", "1", "2", "3", "0.5", "1"]], "day": [["x"]]}
    assert extract_kline_rows(qfq_node, "qfq")[0][2] == "2"


def test_merge_keeps_unadjusted_close_and_qfq_analysis_price():
    fetched = datetime(2026, 12, 21, 8, 0, 0)
    quotes = merge_raw_and_adjusted(
        "601088.SH",
        {date(2026, 10, 23): 50.20, date(2026, 10, 26): 50.15},
        {date(2026, 10, 23): 49.22, date(2026, 10, 26): 50.15},
        source="tencent",
        fetched_at=fetched,
        source_url="https://example.test",
        begin=date(2026, 10, 1),
        end=date(2026, 10, 31),
    )
    assert quotes[0].close == 50.20
    assert quotes[0].adj_close == 49.22
    assert quotes[1].close == quotes[1].adj_close == 50.15


def test_cash_dividend_gap_is_removed_from_adjusted_return():
    bars = _bars_cash_dividend()
    raw_chg = float((bars[3].close / bars[2].close - 1) * 100)
    stats = compute_price_stats(bars, symbol="601088.SH")
    assert raw_chg < -1.5  # 未复权把 0.98 元分红当成下跌
    assert stats["last_close"] == 49.40
    assert stats["adjust_ready"] is True
    assert stats["price_basis"] == "qfq"
    adj_gap = float((bars[3].adj_close / bars[2].adj_close - 1) * 100)
    assert abs(adj_gap) < 0.01
    assert stats["high_250d"] == 49.40
    assert stats["low_250d"] == 48.29


def test_stats_use_adjusted_series_for_moving_average_and_range():
    start = date(2026, 1, 2)
    bars = []
    for i in range(60):
        raw = Decimal("100") - Decimal(i) * Decimal("0.1")
        adj = raw - Decimal("5") if i < 40 else raw
        bars.append(PriceBar(start + timedelta(days=i), raw, adj))
    stats = compute_price_stats(bars, symbol="600519.SH")
    adj_series = [b.adj_close for b in bars]
    assert stats["ma20"] == float(sum(adj_series[-20:]) / 20)
    assert stats["ma60"] == float(sum(adj_series[-60:]) / 60)
    assert stats["chg_20d_pct"] == float((adj_series[-1] / adj_series[-21] - 1) * 100)
    assert stats["last_close"] == float(bars[-1].close)
    assert stats["high_250d"] == float(max(adj_series))
    assert stats["low_250d"] == float(min(adj_series))


def test_missing_adjustments_fall_back_and_flag_unadjusted():
    bars = [
        PriceBar(date(2026, 12, 17), Decimal("10"), None),
        PriceBar(date(2026, 12, 18), Decimal("11"), None),
    ]
    stats = compute_price_stats(bars, symbol="000001.SZ")
    assert stats["adjust_ready"] is False
    assert stats["price_basis"] == "unadjusted_fallback"
    assert stats["last_close"] == 11.0
    assert stats["chg_20d_pct"] is None


def test_cash_dividend_low_alert_does_not_fire_after_ex_div_gap():
    bars = _bars_cash_dividend()
    # 用户在除息前按成交价 50.20 附近设下限 49.50；除息后现价 50.15，不应因 0.98 分红误触发。
    effective_low = convert_threshold(Decimal("49.50"), bars, date(2026, 10, 23))
    assert effective_low == Decimal("48.520000")
    latest_close = Decimal("49.40")
    assert latest_close > effective_low
    # 未复权口径下 49.40 已跌破原下限 49.50，但这只是分红缺口。
    assert latest_close <= Decimal("49.50")


def test_genuine_drop_still_triggers_converted_low_alert():
    bars = _bars_cash_dividend() + [
        PriceBar(date(2026, 10, 28), Decimal("48.40"), Decimal("48.40")),
    ]
    effective_low = convert_threshold(Decimal("49.50"), bars, date(2026, 10, 23))
    assert Decimal("48.40") <= effective_low


def test_split_threshold_scales_with_share_ratio():
    bars = [
        PriceBar(date(2026, 6, 1), Decimal("100"), Decimal("10")),
        PriceBar(date(2026, 6, 2), Decimal("80"), Decimal("8")),
        PriceBar(date(2026, 6, 3), Decimal("9.5"), Decimal("9.5")),
    ]
    transform = infer_affine_adjust(bars[:2])
    assert transform is not None
    assert transform.apply(Decimal("90")) == Decimal("9.000000")
    assert convert_threshold(Decimal("90"), bars, date(2026, 6, 2)) == Decimal("9.000000")


def test_threshold_unchanged_when_no_corporate_action_since_set_date():
    bars = [
        PriceBar(date(2026, 10, 26), Decimal("50.15"), Decimal("50.15")),
        PriceBar(date(2026, 10, 27), Decimal("50.40"), Decimal("50.40")),
    ]
    assert convert_threshold(Decimal("49.50"), bars, date(2026, 10, 26)) == Decimal("49.50")


def test_later_dividend_does_not_rewrite_alert_set_after_ex_div():
    bars = [
        PriceBar(date(2026, 10, 23), Decimal("50.20"), Decimal("49.22")),
        PriceBar(date(2026, 10, 26), Decimal("50.15"), Decimal("50.15")),
        PriceBar(date(2026, 12, 18), Decimal("50.30"), Decimal("50.30")),
        PriceBar(date(2026, 12, 21), Decimal("50.15"), Decimal("50.15")),
    ]
    assert convert_threshold(Decimal("49.50"), bars, date(2026, 12, 18)) == Decimal("49.50")


def test_only_corporate_actions_after_set_date_adjust_threshold():
    bars = [
        PriceBar(date(2026, 6, 1), Decimal("40.00"), Decimal("38.04")),  # 累计两次分红 0.98+0.98
        PriceBar(date(2026, 6, 2), Decimal("40.10"), Decimal("38.14")),
        PriceBar(date(2026, 10, 23), Decimal("50.20"), Decimal("49.22")),  # 仅剩最近一次 0.98
        PriceBar(date(2026, 10, 26), Decimal("49.22"), Decimal("49.22")),
    ]
    # 在 10-23 设定的下限只应扣最近一次分红，不能把 6 月那次也扣掉。
    assert convert_threshold(Decimal("49.50"), bars, date(2026, 10, 23)) == Decimal("48.520000")
    # 在 6-2 设定的下限要扣两次。
    assert convert_threshold(Decimal("39.50"), bars, date(2026, 6, 2)) == Decimal("37.540000")


def test_affine_handles_dividend_then_split():
    # 先分红 2 元，再 2 送 2：adj = 0.5 * raw - 1
    bars = [
        PriceBar(date(2026, 3, 2), Decimal("20"), Decimal("9")),
        PriceBar(date(2026, 3, 3), Decimal("22"), Decimal("10")),
        PriceBar(date(2026, 3, 4), Decimal("24"), Decimal("11")),
        PriceBar(date(2026, 3, 5), Decimal("10.5"), Decimal("10.5")),
    ]
    converted = convert_threshold(Decimal("18"), bars, date(2026, 3, 4))
    assert converted == Decimal("8.000000")
