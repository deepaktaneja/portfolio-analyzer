"""Unit tests for the Mutual Funds Annual Review (page 3) helpers.

Covers: bucket classification, rule-based target allocation, lot tax
classification, FIFO lots, realized/unrealized gains (remaining cost), the
allocation backtester, and the drawdown series helper.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from app.pages.holdings_research import (
    BUCKETS,
    _bucket_pie_figure,
    _drawdown_series,
    _lot_tax_category,
    _rule_based_target_allocation,
    classify_bucket,
)
from mf.accounting import calculate_realized_unrealized_gains, get_scheme_fifo_lots
from mf.backtesting import backtest_allocation


def test_classify_bucket_override_wins():
    assert classify_bucket("H1", None, None, {"H1": "Debt"}) == ("Debt", "override")


def test_classify_bucket_metadata_keywords():
    assert classify_bucket(None, "International", None, {}) == ("International", "metadata")
    assert classify_bucket(None, "Debt", None, {}) == ("Debt", "metadata")
    assert classify_bucket(None, "Mid Cap Fund", None, {}) == ("Mid Cap", "metadata")
    assert classify_bucket(None, "Small Cap Fund", None, {}) == ("Small Cap", "metadata")
    assert classify_bucket(None, None, "Hybrid Fund", {}) == ("Debt", "metadata")


def test_classify_bucket_us_nasdaq_keywords():
    assert classify_bucket(None, None, "NASDAQ 100 Index Fund - DP-Growth", {}) == ("International", "metadata")
    assert classify_bucket(None, None, "FTI USBF Super Inst Plan - DP - Growth", {}) == ("International", "metadata")
    assert classify_bucket(None, None, "FTI USBF-DP Super Inst Plan-Seg. Portfolio1-Gr.", {}) == ("International", "metadata")


def test_classify_bucket_fallback():
    assert classify_bucket(None, None, None, {}) == ("Large Cap", "fallback")


def test_rule_based_target_allocation_sums_to_100():
    for age, risk, horizon in ((35, "Moderate", 7), (28, "Conservative", 3),
                               (45, "Aggressive", 20), (50, "Moderate", 5)):
        alloc = _rule_based_target_allocation(age, risk, horizon, 12.0)
        assert sorted(alloc) == sorted(BUCKETS)
        assert round(sum(alloc.values()), 1) == 100.0
        assert all(v >= 0 for v in alloc.values())


def test_rule_based_target_allocation_horizon_effect():
    a = _rule_based_target_allocation(35, "Moderate", 7, 12.0)
    b = _rule_based_target_allocation(35, "Moderate", 3, 12.0)
    assert b["Debt"] > a["Debt"]  # shorter horizon -> less equity -> more debt


def test_lot_tax_category_equity():
    desc, rate, warn = _lot_tax_category("Large Cap", date(2020, 1, 1), date(2025, 1, 1))
    assert desc.startswith("Equity LTCG") and rate == 0.125 and warn is True
    desc, rate, warn = _lot_tax_category("Large Cap", date(2025, 1, 1), date(2025, 6, 1))
    assert desc.startswith("Equity STCG") and rate == 0.20 and warn is True


def test_lot_tax_category_international():
    desc, rate, warn = _lot_tax_category("International", date(2015, 1, 1), date(2025, 1, 1))
    assert "12.5%" in desc and rate == 0.125 and warn is True
    desc, rate, warn = _lot_tax_category("International", date(2025, 1, 1), date(2025, 6, 1))
    assert rate is None and warn is True


def test_lot_tax_category_debt():
    desc, rate, warn = _lot_tax_category("Debt", date(2023, 5, 1), date(2025, 1, 1))
    assert "slab" in desc and rate is None and warn is True
    desc, rate, warn = _lot_tax_category("Debt", date(2020, 1, 1), date(2025, 1, 1))
    assert "indexation" in desc and rate is None and warn is False


def test_get_scheme_fifo_lots_partial_redemption():
    txs = [
        {"scheme_code": "S1", "trade_date": "2024-01-01", "side": "PURCHASE",
         "units": 100, "amount": 10000},
        {"scheme_code": "S1", "trade_date": "2024-06-01", "side": "REDEMPTION",
         "units": 40, "amount": 4000},
    ]
    lots = get_scheme_fifo_lots(txs, "S1", "2024-12-31")
    assert len(lots) == 1
    assert lots[0]["units"] == 60.0
    assert lots[0]["unit_cost"] == 100.0
    assert lots[0]["cost"] == 6000.0
    assert lots[0]["date"] == "2024-01-01"


def test_calculate_realized_unrealized_gains_has_remaining_cost():
    txs = [
        {"scheme_code": "S1", "trade_date": "2024-01-01", "side": "PURCHASE",
         "units": 100, "amount": 10000},
        {"scheme_code": "S1", "trade_date": "2024-06-01", "side": "REDEMPTION",
         "units": 40, "amount": 4000},
    ]
    g = calculate_realized_unrealized_gains(txs, {"S1": Decimal(120)})["S1"]
    assert g["remaining_cost"] == 6000.0


def test_backtest_allocation_kpis_and_curve():
    ser_a = [("2024-01-01", 100.0), ("2024-06-01", 110.0), ("2024-12-31", 130.0)]
    ser_b = [("2024-01-01", 50.0), ("2024-06-01", 55.0), ("2024-12-31", 60.0)]
    res = backtest_allocation({"A": ser_a, "B": ser_b}, {"A": 0.5, "B": 0.5},
                              "2024-01-01", "2024-12-31", rebalance="monthly")
    assert res["reason"] is None
    assert res["missing_series"] == []
    for k in ("cagr_pct", "max_drawdown_pct", "annualized_volatility_pct",
              "sharpe_ratio", "total_return_pct"):
        assert k in res["kpis"]
    assert len(res["curve"]) >= 2
    assert res["kpis"]["total_return_pct"] > 0


def test_backtest_allocation_missing_series():
    res = backtest_allocation({}, {"A": 1.0}, "2024-01-01", "2024-12-31")
    assert res["reason"] == "no_series"
    assert res["missing_series"] == ["A"]


def test_drawdown_series():
    curve = [("2024-01-01", 100.0), ("2024-02-01", 90.0), ("2024-03-01", 110.0)]
    dd = _drawdown_series(curve)
    assert dd[1][1] < 0  # trough after peak
    assert dd[2][1] >= 0  # recovers above the peak


def test_bucket_pie_figure_labels_and_values():
    fig = _bucket_pie_figure({"Large Cap": 60.0, "Debt": 40.0})
    trace = fig.data[0]
    assert list(trace.labels) == ["Large Cap", "Debt"]
    assert list(trace.values) == [60.0, 40.0]
