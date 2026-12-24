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
    _active_holding_rows,
    _asset_split_headline,
    _bucket_flow_from_sips_stps,
    _bucket_pie_figure,
    _bucket_to_exposure,
    _build_tax_aware_rebalance_plan,
    _compute_stp_adjustments,
    _donut_fund_allocations,
    _normalize_plan_midpoints,
    _drawdown_series,
    _filter_transactions_by_codes,
    _format_inr,
    _format_inr_compact,
    _format_pct,
    _format_signed_inr,
    _indian_group,
    _is_active_holding,
    _is_donut_debt_holding,
    _load_donut_constituents,
    _lot_tax_category,
    _master_holdings_rows,
    _project_position_1yr,
    _rule_based_target_allocation,
    _set1_pie_series,
    _set2_pie_series,
    _unrealized_gain_headline,
    _weighted_bucket_allocations,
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
    assert classify_bucket(None, None, "Hybrid Fund", {}) == ("Hybrid", "metadata")


def test_classify_bucket_hybrid_keywords_map_to_hybrid_bucket():
    assert classify_bucket(None, None, "HDFC Balanced Advantage Fund", {}) == ("Hybrid", "metadata")
    assert classify_bucket(None, None, "Multi Asset Fund", {}) == ("Hybrid", "metadata")
    assert classify_bucket(None, None, "Arbitrage Fund", {}) == ("Arbitrage", "metadata")
    assert classify_bucket(None, None, "Equity Savings Fund", {}) == ("Hybrid", "metadata")


def test_classify_bucket_asset_allocation_fof_maps_to_hybrid():
    # Franklin Templeton Dynamic Asset Allocation FoF -> Hybrid (not unmapped).
    assert classify_bucket(
        None, None, "FT Dyn.Ass.Alloc. Acv FOF DP G", {}
    ) == ("Hybrid", "metadata")
    assert classify_bucket(
        None, None, "Dynamic Asset Allocation Fund - Direct Growth", {}
    ) == ("Hybrid", "metadata")


def test_classify_bucket_conservative_hybrid_maps_to_debt():
    assert classify_bucket(None, None, "Conservative Hybrid Fund", {}) == ("Debt", "metadata")


def test_classify_bucket_sebi_category_first():
    assert classify_bucket(
        None, "Hybrid Scheme - Aggressive Hybrid Fund", None, {}
    ) == ("Hybrid", "metadata")
    assert classify_bucket(
        None, "Hybrid Scheme - Conservative Hybrid Fund", None, {}
    ) == ("Debt", "metadata")
    assert classify_bucket(
        None, "Debt Scheme - Corporate Bond Fund", None, {}
    ) == ("Debt", "metadata")
    assert classify_bucket(
        None, "Equity Scheme - Mid Cap Fund", None, {}
    ) == ("Mid Cap", "metadata")
    assert classify_bucket(
        None, "Equity Scheme - Large Cap Fund", None, {}
    ) == ("Large Cap", "metadata")
    assert classify_bucket(
        None, "Equity Scheme - Small Cap Fund", None, {}
    ) == ("Small Cap", "metadata")


def test_classify_bucket_us_nasdaq_keywords():
    assert classify_bucket(None, None, "NASDAQ 100 Index Fund - DP-Growth", {}) == ("International", "metadata")
    assert classify_bucket(None, None, "FTI USBF Super Inst Plan - DP - Growth", {}) == ("International", "metadata")
    assert classify_bucket(None, None, "FTI USBF-DP Super Inst Plan-Seg. Portfolio1-Gr.", {}) == ("International", "metadata")


def test_classify_bucket_fallback():
    assert classify_bucket(None, None, None, {}) == (None, "unmapped")


def test_classify_bucket_unknown_scheme_is_unmapped_not_large_cap():
    # Truly unknown schemes must not be dumped into the "Large Cap" bucket.
    assert classify_bucket(None, None, "Mystery Fund", {}) == (None, "unmapped")


def test_classify_bucket_domestic_nifty_index_funds_are_large_cap():
    # "Nifty 50 Index Fund" is a domestic index fund (all in the Large Cap).
    assert classify_bucket(
        None, None, "Nifty 50 Index Fund-DP Growth", {}
    ) == ("Large Cap", "metadata")
    # US/NASDAQ index funds stay International (checked first).
    assert classify_bucket(
        None, None, "NASDAQ 100 Index Fund - DP-Growth", {}
    ) == ("International", "metadata")


def test_rule_based_target_allocation_sums_to_100():
    for age, risk, horizon in ((35, "Moderate", 7), (28, "Conservative", 3),
                               (45, "Aggressive", 20), (50, "Moderate", 5)):
        alloc = _rule_based_target_allocation(age, risk, horizon, 12.0)
        assert sorted(alloc) == sorted(BUCKETS)
        # Ranges should bracket 100%: sum of mins ≤ 100 ≤ sum of maxs
        min_sum = sum(v["min"] if isinstance(v, dict) else v for v in alloc.values())
        max_sum = sum(v["max"] if isinstance(v, dict) else v for v in alloc.values())
        assert min_sum <= 100.0 <= max_sum, f"min_sum={min_sum}, max_sum={max_sum}"
        assert all((v["min"] if isinstance(v, dict) else v) >= 0 for v in alloc.values())


def test_rule_based_target_allocation_horizon_effect():
    a = _rule_based_target_allocation(35, "Moderate", 7, 12.0)
    b = _rule_based_target_allocation(35, "Moderate", 3, 12.0)
    a_debt_mid = (a["Debt"]["min"] + a["Debt"]["max"]) / 2 if isinstance(a["Debt"], dict) else a["Debt"]
    b_debt_mid = (b["Debt"]["min"] + b["Debt"]["max"]) / 2 if isinstance(b["Debt"], dict) else b["Debt"]
    assert b_debt_mid > a_debt_mid  # shorter horizon -> less equity -> more debt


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


def test_set1_pie_series_equity_debt_cash_only():
    total = {
        "Equity": 77.18,
        "Debt": 22.82,
        "Cash": 0.0,
        "Large Cap": 25.59,
        "Mid Cap": 27.10,
        "Small Cap": 10.24,
        "International": 14.26,
    }
    s = _set1_pie_series(total)
    # Set 1 slices: Equity, Debt, Cash (only > 0%); International is
    # not a top-level slice (it is part of the Equity %).
    assert set(s) == {"Equity", "Debt"}
    assert s["Equity"] == 77.18
    assert s["Debt"] == 22.82


def test_set1_pie_series_skips_zero_and_none_total():
    assert _set1_pie_series(None) == {}
    total = {"Equity": 0.0, "Debt": 0.0, "Cash": 0.0,
             "Large Cap": 0.0, "Mid Cap": 0.0, "Small Cap": 0.0,
             "International": 0.0}
    assert _set1_pie_series(total) == {}


def test_set2_pie_series_normalized_to_equity_portion():
    # Sub-buckets sum to the Equity portion (40 + 30 + 5 + 5 = 80).
    total = {
        "Equity": 80.0,
        "Debt": 20.0,
        "Cash": 0.0,
        "Large Cap": 40.0,
        "Mid Cap": 30.0,
        "Small Cap": 5.0,
        "International": 5.0,
    }
    s = _set2_pie_series(total)
    assert set(s) == {"Large Cap", "Mid Cap", "Small Cap", "International"}
    assert round(sum(s.values()), 6) == 100.0
    # Normalized to the Equity portion: each value scaled by 100 / Equity.
    assert round(s["Large Cap"], 2) == 50.0
    assert round(s["Mid Cap"], 2) == 37.5
    assert round(s["Small Cap"], 2) == 6.25
    assert round(s["International"], 2) == 6.25


def test_set2_pie_series_skips_zero_values_and_none_total():
    assert _set2_pie_series(None) == {}
    total = {"Equity": 50.0, "Debt": 50.0, "Cash": 0.0,
             "Large Cap": 20.0, "Mid Cap": 30.0, "Small Cap": 0.0,
             "International": 0.0}
    s = _set2_pie_series(total)
    assert set(s) == {"Large Cap", "Mid Cap"}
    assert s["Large Cap"] == 40.0
    assert s["Mid Cap"] == 60.0


def test_donut_debt_classification_and_fund_definition_fallback():
    assert _is_donut_debt_holding({
        "isin": "IN0020240035",
        "name": "7.34% GOI MAT 220464",
        "weight_pct": 40.0,
    })
    assert _is_donut_debt_holding({
        "isin": "INE115A07QY1",
        "name": "LIC Housing Finance Ltd.",
        "weight_pct": 20.0,
    })
    assert not _is_donut_debt_holding({
        "isin": "INE040A01026",
        "name": "HDFC Bank Ltd.",
    })

    rows = [
        {
            "scheme_code": "123456",
            "scheme_name": "SBI Contra Fund",
            "category": "Equity Scheme - Contra Fund",
            "bucket": "Large Cap",
        },
        {
            "scheme_code": "149219",
            "scheme_name": "ICICI Prudential NASDAQ 100 Index Fund",
            "category": "International",
            "bucket": "International",
        },
        {
            "scheme_code": "999999",
            "scheme_name": "Mystery Fund",
            "category": None,
            "bucket": "Unmapped",
        },
        {
            "scheme_code": "MID",
            "scheme_name": "Mid Cap Fund",
            "category": "Equity Scheme - Mid Cap Fund",
            "bucket": "Mid Cap",
        },
        {
            "scheme_code": "SMALL",
            "scheme_name": "Small Cap Fund",
            "category": "Equity Scheme - Small Cap Fund",
            "bucket": "Small Cap",
        },
    ]
    fund_recs = [
        {
            "scheme_code": "123456",
            "equity_pct": 60.0,
            "debt_pct": 40.0,
            "source": "amfi_file",
        },
        {
            "scheme_code": "149219",
            "equity_pct": 40.0,
            "debt_pct": 60.0,
            "source": "category_estimate",
        },
    ]
    constituents = {
        "123456": [
            {
                "isin": "INE040A01026",
                "name": "Known mid cap",
                "market_cap_bucket": "Mid Cap",
                "weight_pct": 30.0,
            },
            {
                "isin": "IN9081A01010",
                "name": "Domestic equity with legacy International label",
                "market_cap_bucket": "International",
                "weight_pct": 20.0,
            },
            {
                "isin": "IN0020240035",
                "name": "7.34% GOI MAT 220464",
                "weight_pct": 40.0,
            },
        ],
    }

    allocations = _donut_fund_allocations(fund_recs, rows, constituents)
    by_code = {fund["scheme_code"]: fund for fund in allocations}

    contra = by_code["123456"]
    assert contra["debt_pct"] == 40.0
    assert contra["equity_pct"] == 60.0
    assert contra["large_cap_pct"] == 30.0
    assert contra["mid_cap_pct"] == 30.0
    assert contra["international_pct"] == 0.0

    nasdaq = by_code["149219"]
    assert nasdaq["debt_pct"] == 0.0
    assert nasdaq["equity_pct"] == 100.0
    assert nasdaq["international_pct"] == 100.0

    assert by_code["999999"]["large_cap_pct"] == 100.0
    assert by_code["999999"]["international_pct"] == 0.0
    assert by_code["MID"]["mid_cap_pct"] == 100.0
    assert by_code["SMALL"]["small_cap_pct"] == 100.0
    assert fund_recs[0]["equity_pct"] == 60.0


def test_load_donut_constituents_reads_cache_without_changing_analytics(tmp_path, monkeypatch):
    from src.mf import lookthrough as lt

    cache_path = tmp_path / "lookthrough.sqlite3"
    monkeypatch.setattr(lt, "DEFAULT_CACHE_DB", str(cache_path))
    cache = lt.SchemeAllocationCache()
    cache.save_scheme("S1", {
        "scheme_code": "S1",
        "as_of_date": "2026-12-20",
        "allocation": {
            "equity_pct": 100.0,
            "debt_pct": 0.0,
            "market_cap": {"Large Cap": 100.0},
        },
        "constituents": [{
            "stock_isin": "INE040A01026",
            "stock_name": "HDFC Bank Ltd.",
            "weight_pct": 100.0,
            "market_cap": "Large Cap",
        }],
        "source": lt.SOURCE_AMFI,
    })
    cache.close()
    fund_recs = [{"scheme_code": "S1", "source": lt.SOURCE_AMFI}]

    constituents = _load_donut_constituents(
        fund_recs, [{"scheme_code": "S1", "scheme_name": "Test Fund"}]
    )

    assert constituents["S1"][0]["isin"] == "INE040A01026"
    assert fund_recs == [{"scheme_code": "S1", "source": lt.SOURCE_AMFI}]


def test_nasdaq_cost_and_market_value_are_fully_international():
    rows = [
        {
            "scheme_code": "149219",
            "scheme_name": "ICICI Prudential NASDAQ 100 Index Fund",
            "category": "International",
            "bucket": "International",
            "cost": 80.0,
            "market_value": 120.0,
        },
        {
            "scheme_code": "DOMESTIC",
            "scheme_name": "Domestic Fund",
            "category": "Large Cap",
            "bucket": "Large Cap",
            "cost": 20.0,
            "market_value": 80.0,
        },
    ]
    funds = _donut_fund_allocations(
        [{"scheme_code": "149219", "debt_pct": 0.0, "source": "category_estimate"}],
        rows,
    )
    cost = _weighted_bucket_allocations(funds, rows, "cost")
    market_value = _weighted_bucket_allocations(funds, rows, "market_value")

    assert cost["International"] == 80.0
    assert cost["Large Cap"] == 20.0
    assert market_value["International"] == 60.0
    assert market_value["Large Cap"] == 40.0


def test_donut_equity_is_remainder_after_debt():
    rows = [{
        "scheme_code": "RESIDUAL",
        "scheme_name": "Mystery Fund",
        "category": None,
        "bucket": "Unmapped",
    }]
    fund_recs = [{
        "scheme_code": "RESIDUAL",
        "equity_pct": 60.0,
        "debt_pct": 30.0,
        "cash_other_pct": 10.0,
        "source": "amfi_file",
    }]

    [allocation] = _donut_fund_allocations(fund_recs, rows)

    assert allocation["debt_pct"] == 30.0
    assert allocation["equity_pct"] == 70.0
    assert allocation["cash_other_pct"] == 0.0
    assert allocation["large_cap_pct"] == 70.0


def test_api_donut_debt_uses_debt_constituents():
    rows = [{
        "scheme_code": "API",
        "scheme_name": "HDFC Flexi Cap Fund",
        "category": "Equity Scheme - Flexi Cap Fund",
        "bucket": "Large Cap",
    }]
    fund_recs = [{
        "scheme_code": "API",
        "equity_pct": 100.0,
        "debt_pct": 0.0,
        "source": "api_holdings",
    }]
    constituents = {
        "API": [
            {
                "isin": "IN0020240035",
                "name": "7.34% GOI MAT 220464",
                "weight_pct": 40.0,
            },
            {
                "isin": "INE040A01026",
                "name": "HDFC Bank Ltd.",
                "market_cap_bucket": "Mid Cap",
                "weight_pct": 60.0,
            },
        ],
    }

    [allocation] = _donut_fund_allocations(fund_recs, rows, constituents)

    assert allocation["debt_pct"] == 40.0
    assert allocation["equity_pct"] == 60.0
    assert allocation["mid_cap_pct"] == 60.0


def test_weighted_bucket_allocations_cost_and_market_value():
    rows = [
        {"scheme_code": "A", "cost": 100.0, "market_value": 50.0},
        {"scheme_code": "B", "cost": 100.0, "market_value": 150.0},
    ]
    fund_recs = [
        {"scheme_code": "A", "equity_pct": 50.0, "debt_pct": 50.0,
         "cash_other_pct": 0.0, "large_cap_pct": 0.0, "mid_cap_pct": 0.0,
         "small_cap_pct": 0.0, "international_pct": 0.0},
        {"scheme_code": "B", "equity_pct": 100.0, "debt_pct": 0.0,
         "cash_other_pct": 0.0, "large_cap_pct": 50.0, "mid_cap_pct": 50.0,
         "small_cap_pct": 0.0, "international_pct": 0.0},
    ]
    c = _weighted_bucket_allocations(fund_recs, rows, "cost")
    # Equal cost weights (0.5 / 0.5): Equity 75, Debt 25, Large 25, Mid 25.
    assert c["Equity"] == 75.0
    assert c["Debt"] == 25.0
    assert c["Cash"] == 0.0
    assert c["Large Cap"] == 25.0
    assert c["Mid Cap"] == 25.0
    assert c["Small Cap"] == 0.0
    assert c["International"] == 0.0
    m = _weighted_bucket_allocations(fund_recs, rows, "market_value")
    # MV weights: A = 50/200 = 0.25, B = 150/200 = 0.75.
    assert m["Equity"] == 87.5
    assert m["Debt"] == 12.5
    assert m["Large Cap"] == 37.5
    assert m["Mid Cap"] == 37.5


def test_weighted_bucket_allocations_include_zero_equity_funds():
    # A pure debt scheme (0% equity) must still contribute to Debt.
    rows = [
        {"scheme_code": "D", "cost": 100.0, "market_value": 100.0},
        {"scheme_code": "E", "cost": 100.0, "market_value": 100.0},
    ]
    fund_recs = [
        {"scheme_code": "D", "equity_pct": 0.0, "debt_pct": 100.0,
         "cash_other_pct": 0.0, "large_cap_pct": 0.0, "mid_cap_pct": 0.0,
         "small_cap_pct": 0.0, "international_pct": 0.0},
        {"scheme_code": "E", "equity_pct": 100.0, "debt_pct": 0.0,
         "cash_other_pct": 0.0, "large_cap_pct": 0.0, "mid_cap_pct": 0.0,
         "small_cap_pct": 0.0, "international_pct": 0.0},
    ]
    c = _weighted_bucket_allocations(fund_recs, rows, "cost")
    assert c["Equity"] == 50.0
    assert c["Debt"] == 50.0
    assert c["Cash"] == 0.0
    assert c["Large Cap"] == 0.0


def test_compute_lookthrough_uses_reconciled_market_value_weights(monkeypatch):
    from types import SimpleNamespace

    import app.pages.holdings_research as hr
    from src.mf import lookthrough

    rows = [
        {"scheme_code": "EQ", "scheme_name": "Equity Scheme",
         "units": 10, "market_value": 900, "weight_pct": 10},
        {"scheme_code": "DEBT", "scheme_name": "Debt Scheme",
         "units": 10, "market_value": 100, "weight_pct": 90},
    ]
    monkeypatch.setattr(
        hr, "get_mf_context",
        lambda _ctx: {"has_mf_data": True, "scheme_rows": rows},
    )
    monkeypatch.setattr(
        hr, "_scheme_rows",
        lambda _ctx: (rows, {}, {}, 1000, 1000, []),
    )
    monkeypatch.setattr(
        lookthrough, "import_monthly_disclosures_from_dir", lambda _path: None
    )
    monkeypatch.setattr(
        lookthrough,
        "fetch_scheme_allocations",
        lambda codes, scheme_names=None: {
            "EQ": {
                "allocation": {
                    "equity_pct": 100,
                    "debt_pct": 0,
                    "cash_other_pct": 0,
                    "market_cap": {},
                },
                "source": "test",
            },
            "DEBT": {
                "allocation": {
                    "equity_pct": 0,
                    "debt_pct": 100,
                    "cash_other_pct": 0,
                    "market_cap": {},
                },
                "source": "test",
            },
        },
    )

    result = hr._compute_lookthrough(SimpleNamespace())

    assert result["total"]["equity_pct"] == 90.0
    assert result["total"]["debt_pct"] == 10.0


# ---------------------------------------------------------------------------
# Formatting helpers (Indian Rupee / percent notation)
# ---------------------------------------------------------------------------

def test_indian_group():
    assert _indian_group(0) == "0"
    assert _indian_group(999) == "999"
    assert _indian_group(1000) == "1,000"
    assert _indian_group(100000) == "1,00,000"
    assert _indian_group(49858208) == "4,98,58,208"
    assert _indian_group(1234567) == "12,34,567"
    assert _indian_group(12345678) == "1,23,45,678"


def test_format_inr():
    assert _format_inr(49858208.34) == "₹4,98,58,208"
    assert _format_inr(-20597357.08) == "-₹2,05,97,357"
    assert _format_inr(None) == "—"
    assert _format_inr("abc") == "—"


def test_format_inr_compact():
    assert _format_inr_compact(49858208.34) == "₹4.99 Cr"
    assert _format_inr_compact(70455565.42) == "₹7.05 Cr"
    assert _format_inr_compact(None) == "N/A"


def test_format_pct():
    assert _format_pct(23.9) == "23.9%"
    assert _format_pct(23.95, digits=2) == "23.95%"
    assert _format_pct(None) == "—"


def test_format_signed_inr():
    assert _format_signed_inr(20597357.08) == "+₹2,05,97,357"
    assert _format_signed_inr(-5000) == "-₹5,000"
    assert _format_signed_inr(None) == "—"


# ---------------------------------------------------------------------------
# Look-Through rebalancing table + unified master holdings rows
# ---------------------------------------------------------------------------

def _lt_funds():
    return [
        {"scheme_code": "E1", "source": "amfi_file", "allocation": {
            "equity_pct": 80.0, "debt_pct": 0.0, "cash_other_pct": 0.0,
            "market_cap": {"Large Cap": 60.0, "Mid Cap": 20.0,
                           "Small Cap": 0.0, "International": 0.0}}},
        {"scheme_code": "D1", "source": "category_estimate", "allocation": {
            "equity_pct": 0.0, "debt_pct": 100.0, "cash_other_pct": 0.0,
            "market_cap": {"Large Cap": 0.0, "Mid Cap": 0.0,
                           "Small Cap": 0.0, "International": 0.0}}},
    ]


def test_lookthrough_split_text_and_master_rows():
    lt = {
        "funds": _lt_funds(),
        "total": {
            "equity_pct": 80.0, "debt_pct": 20.0, "cash_other_pct": 0.0,
            "large_cap_pct": 60.0, "mid_cap_pct": 20.0,
            "small_cap_pct": 0.0, "international_pct": 0.0,
        },
    }
    rows = [
        {"scheme_code": "E1", "scheme_name": "Equity Fund", "bucket": "Large Cap",
         "cost": 800.0, "market_value": 900.0, "unrealized": 100.0,
         "xirr_pct": 12.5},
        {"scheme_code": "D1", "scheme_name": "Arbitrage Fund - Direct Growth",
         "bucket": "Hybrid", "cost": 200.0, "market_value": 100.0,
         "unrealized": -100.0, "xirr_pct": 6.0},
    ]
    out = _master_holdings_rows(rows, 1000.0, 1000.0, lt, portfolio_xirr=11.0)
    assert out[-1]["Scheme"] == "Total / Portfolio Weighted Average"
    assert out[-1]["Cost (₹)"] == "₹1,000"
    assert out[-1]["Market Value (₹)"] == "₹1,000"
    assert out[-1]["Weight %"] == "100.00%"
    assert out[-1]["Look-Through Split"].startswith("Eq 80.0% | Debt 20.0%")
    # Scheme names are clean (no source badge).
    assert out[0]["Scheme"] == "Equity Fund"
    assert out[1]["Scheme"] == "Arbitrage Fund - Direct Growth"
    # Unrealized P&L formatting: +₹100 (+12.5%)
    assert out[0]["Unrealized P&L (₹ & %)"].startswith("+₹100")
    # Weight % (2 decimals)
    assert out[0]["Weight %"] == "90.00%"
    assert out[1]["Bucket"] == "Hybrid"


def test_classify_bucket_term_short_term_map_to_debt():
    assert classify_bucket(
        None, None,
        "Short Term Fund - DP Growth-(formerly ICICI Prudential Short Term Plan)",
        {}) == ("Debt", "metadata")
    assert classify_bucket(
        None, None,
        "Dynamic Term Fund - DP Growth-(formerly ICICI Prudential Long Term Plan)",
        {}) == ("Debt", "metadata")
    assert classify_bucket(None, None, "Ultra Short Term Fund DP Growth", {}) == ("Debt", "metadata")
    assert classify_bucket(None, None, "Medium Term Fund - DP Growth", {}) == ("Debt", "metadata")
    assert classify_bucket(None, None, "ABSL MIP II - Savings 5 Plan -Growth", {}) == ("Debt", "metadata")
    # Manual override still wins.
    assert classify_bucket(
        "P8009", None, "Short Term Fund - DP Growth", {"P8009": "Unmapped"}) == ("Unmapped", "override")


def test_unrealized_gain_headline_and_asset_split_headline():
    assert _unrealized_gain_headline(20597357.08) == "+₹2.06 Cr"
    assert _unrealized_gain_headline(-20597357.08) == "-₹2.06 Cr"
    assert _unrealized_gain_headline(None) == "—"
    lt = {"total": {"equity_pct": 73.6, "debt_pct": 26.4}}
    assert _asset_split_headline(lt) == "73.6% Eq / 26.4% Debt"
    assert _asset_split_headline(None) == "—"


def test_is_active_holding_requires_units_mv_and_weight():
    assert not _is_active_holding(
        {"scheme_code": "A", "units": 0, "market_value": 0, "weight_mv": 0})
    assert not _is_active_holding(
        {"scheme_code": "B", "units": 10, "market_value": 0, "weight_mv": 0})
    assert not _is_active_holding(
        {"scheme_code": "C", "units": 0, "market_value": 500, "weight_mv": 100})
    assert _is_active_holding(
        {"scheme_code": "D", "units": 10, "market_value": 500, "weight_mv": 100})


def test_active_holding_rows_exclude_sold_off_and_sort_by_weight_desc():
    rows = [
        {"scheme_code": "A", "units": 0, "market_value": 0, "weight_mv": 0},
        {"scheme_code": "B", "units": 10, "market_value": 500, "weight_mv": 30},
        {"scheme_code": "C", "units": 5, "market_value": 700, "weight_mv": 70},
        {"scheme_code": "D", "units": 3, "market_value": 0, "weight_mv": 0},
    ]
    out = _active_holding_rows(rows)
    assert [r["scheme_code"] for r in out] == ["C", "B"]


def test_filter_transactions_by_codes_keeps_known_and_orphan():
    txs = [{"scheme_code": "B", "side": "SIP"},
           {"scheme_code": "Z", "side": "SELL"},
           {"side": "X"}]
    kept = _filter_transactions_by_codes(txs, ["B"])
    assert [t.get("scheme_code") for t in kept] == ["B", None]


def test_bucket_flow_from_sips_stps_maps_sips_and_stps():
    bucket_by_code = {
        "L1": "Large Cap", "M1": "Mid Cap", "D1": "Debt",
        "A1": "Arbitrage", "H1": "Hybrid", "I1": "International",
    }
    sip_entries = [
        {"scheme_code": "L1", "amount": 1000.0},
        {"scheme_code": "M1", "amount": 2000.0},
        {"scheme_code": "H1", "amount": 1000.0},  # 65% Large / 35% Debt & Arbitrage
    ]
    stp_entries = [
        {"source_code": "D1", "dest_code": "L1", "amount": 500.0},  # Debt -> Large Cap
        {"source_code": "A1", "dest_code": "M1", "amount": 300.0},  # Arbitrage -> Mid Cap
    ]
    flow = _bucket_flow_from_sips_stps(sip_entries, stp_entries, bucket_by_code)
    # Large Cap: SIP 1000 + Hybrid 650 + STP dest 500
    assert flow["Large Cap"] == 2150.0
    # Mid Cap: SIP 2000 + STP dest 300
    assert flow["Mid Cap"] == 2300.0
    # Debt & Arbitrage: Hybrid 350 - STP source Debt 500 - STP source Arbitrage 300
    assert flow["Debt & Arbitrage"] == -450.0
    assert flow["International"] == 0.0
    assert flow["Small Cap"] == 0.0


def test_bucket_flow_from_sips_stps_ignores_unmapped_and_empty():
    assert _bucket_flow_from_sips_stps([], {}, {}) == {
        b: 0.0 for b in ("Large Cap", "Mid Cap", "Small Cap",
                         "International", "Debt & Arbitrage")
    }
    bucket_by_code = {"U1": None}
    flow = _bucket_flow_from_sips_stps(
        [{"scheme_code": "U1", "amount": 100.0}], [], bucket_by_code
    )
    assert all(v == 0.0 for v in flow.values())


def test_project_position_1yr_adds_twelve_months_of_flows():
    actual = {
        "Large Cap": 1000.0, "Mid Cap": 500.0, "Small Cap": 0.0,
        "International": 0.0, "Debt & Arbitrage": 500.0,
    }
    flow = {
        "Large Cap": 100.0, "Mid Cap": -50.0, "Small Cap": 0.0,
        "International": 0.0, "Debt & Arbitrage": 0.0,
    }
    proj = _project_position_1yr(actual, flow)
    assert proj["Large Cap"] == 1000.0 + 12 * 100.0  # 2200
    assert proj["Mid Cap"] == 500.0 + 12 * -50.0      # -100
    assert proj["Debt & Arbitrage"] == 500.0          # no flow -> unchanged


def test_build_tax_aware_rebalance_plan_uses_projected_position():
    rows = [
        {"scheme_code": "L1", "bucket": "Large Cap", "market_value": 1000.0,
         "cost": 800.0, "unrealized": 200.0},
    ]
    actual_exp_mv = {
        "Large Cap": 1000.0, "Mid Cap": 0.0, "Small Cap": 0.0,
        "International": 0.0, "Debt & Arbitrage": 0.0,
    }
    target_exp_pct = {
        "Large Cap": {"min": 50.0, "max": 50.0},
        "Mid Cap": {"min": 50.0, "max": 50.0},
        "Small Cap": {"min": 0.0, "max": 0.0},
        "International": {"min": 0.0, "max": 0.0},
        "Debt & Arbitrage": {"min": 0.0, "max": 0.0},
    }
    total_mf = 1000.0
    # Projected: Large Cap balloons to 2200 (overweight), Mid Cap stays 0 (underweight)
    projected_exp_mv = {
        "Large Cap": 2200.0, "Mid Cap": 0.0, "Small Cap": 0.0,
        "International": 0.0, "Debt & Arbitrage": 0.0,
    }

    rows_current, _sum_current, _harvest_current = _build_tax_aware_rebalance_plan(
        rows, actual_exp_mv, target_exp_pct, total_mf)
    rows_proj, _sum_proj, _harvest_proj = _build_tax_aware_rebalance_plan(
        rows, actual_exp_mv, target_exp_pct, total_mf,
        projected_exp_mv=projected_exp_mv,
        use_projected=True)

    cur_large = next(r for r in rows_current if r["Exposure Bucket"] == "Large Cap")
    proj_large = next(r for r in rows_proj if r["Exposure Bucket"] == "Large Cap")
    # Drift is measured against the projected (12-mo) position when supplied.
    assert proj_large["Planned / Target Basis ₹"] == 2200.0
    assert proj_large["Actual ₹ (Today)"] == 1000.0
    assert proj_large["Drift ₹ (vs Target)"] < cur_large["Drift ₹ (vs Target)"]
    # More overweight projected -> more tax-free sell.
    assert proj_large["Tax-Free Sell ₹"] > cur_large["Tax-Free Sell ₹"]


def test_build_tax_aware_rebalance_plan_skips_trades_when_projected_in_range():
    # Projected position already inside the target range -> no trades at all.
    rows = [
        {"scheme_code": "L1", "bucket": "Large Cap", "market_value": 500.0,
         "cost": 400.0, "unrealized": 100.0},
        {"scheme_code": "M1", "bucket": "Mid Cap", "market_value": 500.0,
         "cost": 400.0, "unrealized": 100.0},
    ]
    actual_exp_mv = {
        "Large Cap": 500.0, "Mid Cap": 500.0, "Small Cap": 0.0,
        "International": 0.0, "Debt & Arbitrage": 0.0,
    }
    target_exp_pct = {
        "Large Cap": {"min": 40.0, "max": 60.0},
        "Mid Cap": {"min": 40.0, "max": 60.0},
        "Small Cap": {"min": 0.0, "max": 0.0},
        "International": {"min": 0.0, "max": 0.0},
        "Debt & Arbitrage": {"min": 0.0, "max": 0.0},
    }
    total_mf = 1000.0
    # Projected equals actual: 50% Large / 50% Mid -> both inside range.
    projected_exp_mv = {
        "Large Cap": 500.0, "Mid Cap": 500.0, "Small Cap": 0.0,
        "International": 0.0, "Debt & Arbitrage": 0.0,
    }

    rows_plan, _sum_plan, _harvest_plan = _build_tax_aware_rebalance_plan(
        rows, actual_exp_mv, target_exp_pct, total_mf,
        projected_exp_mv=projected_exp_mv,
        use_projected=True,
    )
    for row in rows_plan:
        assert row["Action"] == "Within Range (No Trade)"
        assert row["Tax-Free Sell ₹"] == 0
        assert row["Buy via Harvest ₹"] == 0
        assert row["Fresh Buy / SIP ₹"] == 0
    assert _sum_plan["total_tax_free_sell"] == 0
    assert _sum_plan["total_fresh_buy"] == 0


def test_bucket_to_exposure_mapping():
    assert _bucket_to_exposure("Debt") == "Debt & Arbitrage"
    assert _bucket_to_exposure("Arbitrage") == "Debt & Arbitrage"
    assert _bucket_to_exposure("Hybrid") == "Large Cap"
    assert _bucket_to_exposure("Large Cap") == "Large Cap"
    assert _bucket_to_exposure("Mid Cap") == "Mid Cap"
    assert _bucket_to_exposure("International") == "International"


def test_compute_stp_adjustments_reduce_when_above_max():
    stp_entries = [
        {"source_code": "A1", "source": "HDFC Arbitrage", "dest_code": "L1", "dest": "HDFC Large Cap", "amount": 10000.0},
        {"source_code": "A2", "source": "ICICI Arbitrage", "dest_code": "L1", "dest": "ICICI Large Cap", "amount": 5000.0},
    ]
    rows = [
        {"scheme_code": "L1", "scheme_name": "HDFC Large Cap", "bucket": "Large Cap"},
    ]
    projected_exp_pct = {"Large Cap": 70.0, "Mid Cap": 10.0, "Small Cap": 0.0,
                         "International": 0.0, "Debt & Arbitrage": 20.0}
    target_ranges = {"Large Cap": {"min": 40.0, "max": 60.0},
                     "Mid Cap": {"min": 20.0, "max": 40.0},
                     "Small Cap": {"min": 0.0, "max": 0.0},
                     "International": {"min": 0.0, "max": 0.0},
                     "Debt & Arbitrage": {"min": 0.0, "max": 0.0}}
    proj_total = 100000.0

    adj = _compute_stp_adjustments(rows, stp_entries, projected_exp_pct, target_ranges, proj_total)
    assert len(adj) == 2  # one row per STP pair (2 different source funds)
    dest_funds = {a["Dest Fund"] for a in adj}
    assert dest_funds == {"HDFC Large Cap", "ICICI Large Cap"}
    for a in adj:
        assert a["Bucket"] == "Large Cap"
        # No forced stop: active STPs stay running.  Overweight buckets are
        # rebalanced by redirecting future SIP / lumpsum / harvesting to
        # underweight buckets, not by zeroing out the STP.
        assert a["Change STP ₹/mo"] == 0
        assert a["Recommended STP ₹/mo"] == a["Current STP ₹/mo"]
        assert a["Recommended STP ₹/yr"] == a["Recommended STP ₹/mo"] * 12
        assert "keep stp active" in a["Reason"].lower()


def test_compute_stp_adjustments_increase_when_below_min():
    stp_entries = [
        {"source_code": "D1", "source": "HDFC Debt", "dest_code": "M1", "dest": "HDFC Mid Cap", "amount": 5000.0},
    ]
    rows = [
        {"scheme_code": "M1", "scheme_name": "HDFC Mid Cap", "bucket": "Mid Cap"},
    ]
    projected_exp_pct = {"Large Cap": 50.0, "Mid Cap": 10.0, "Small Cap": 0.0,
                         "International": 0.0, "Debt & Arbitrage": 40.0}
    target_ranges = {"Large Cap": {"min": 40.0, "max": 60.0},
                     "Mid Cap": {"min": 25.0, "max": 45.0},
                     "Small Cap": {"min": 0.0, "max": 0.0},
                     "International": {"min": 0.0, "max": 0.0},
                     "Debt & Arbitrage": {"min": 0.0, "max": 0.0}}
    proj_total = 100000.0

    adj = _compute_stp_adjustments(rows, stp_entries, projected_exp_pct, target_ranges, proj_total)
    assert len(adj) == 1
    assert adj[0]["Bucket"] == "Mid Cap"
    assert adj[0]["Dest Fund"] == "HDFC Mid Cap"
    assert adj[0]["Change STP ₹/mo"] > 0  # increase
    assert adj[0]["Recommended STP ₹/mo"] > adj[0]["Current STP ₹/mo"]


def test_compute_stp_adjustments_no_change_when_in_range():
    stp_entries = [
        {"source_code": "D1", "source": "HDFC Debt", "dest_code": "L1", "dest": "HDFC Large Cap", "amount": 5000.0},
    ]
    rows = [{"scheme_code": "L1", "scheme_name": "HDFC Large Cap", "bucket": "Large Cap"}]
    projected_exp_pct = {"Large Cap": 50.0, "Mid Cap": 25.0, "Small Cap": 0.0,
                         "International": 0.0, "Debt & Arbitrage": 25.0}
    target_ranges = {"Large Cap": {"min": 40.0, "max": 60.0},
                     "Mid Cap": {"min": 20.0, "max": 40.0},
                     "Small Cap": {"min": 0.0, "max": 0.0},
                     "International": {"min": 0.0, "max": 0.0},
                     "Debt & Arbitrage": {"min": 0.0, "max": 0.0}}
    proj_total = 100000.0

    adj = _compute_stp_adjustments(rows, stp_entries, projected_exp_pct, target_ranges, proj_total)
    assert adj == []  # no adjustments needed when in range


def test_compute_stp_adjustments_empty_inputs():
    assert _compute_stp_adjustments([], [], {}, {}, 0.0) == []
    assert _compute_stp_adjustments(None, None, {}, {}, 0.0) == []


def test_compute_stp_adjustments_includes_annual_amounts():
    stp_entries = [
        {"source_code": "D1", "source": "HDFC Debt", "dest_code": "M1", "dest": "HDFC Mid Cap", "amount": 5000.0},
    ]
    rows = [{"scheme_code": "M1", "scheme_name": "HDFC Mid Cap", "bucket": "Mid Cap"}]
    projected_exp_pct = {"Large Cap": 50.0, "Mid Cap": 10.0, "Small Cap": 0.0,
                         "International": 0.0, "Debt & Arbitrage": 40.0}
    target_ranges = {"Large Cap": {"min": 40.0, "max": 60.0},
                     "Mid Cap": {"min": 25.0, "max": 45.0},
                     "Small Cap": {"min": 0.0, "max": 0.0},
                     "International": {"min": 0.0, "max": 0.0},
                     "Debt & Arbitrage": {"min": 0.0, "max": 0.0}}
    proj_total = 100000.0

    adj = _compute_stp_adjustments(rows, stp_entries, projected_exp_pct, target_ranges, proj_total)
    assert len(adj) == 1
    assert "Recommended STP ₹/yr" in adj[0]
    assert "Change STP ₹/yr" in adj[0]
    assert adj[0]["Recommended STP ₹/yr"] == adj[0]["Recommended STP ₹/mo"] * 12
    assert adj[0]["Change STP ₹/yr"] == adj[0]["Change STP ₹/mo"] * 12


def test_harvest_rows_aggregate_by_scheme():
    rows = [
        {"scheme_code": "SC1", "scheme_name": "HDFC Small Cap Fund", "bucket": "Small Cap",
         "market_value": 14000000.0, "cost": 10000000.0, "unrealized": 4000000.0},
    ]
    actual_exp_mv = {
        "Large Cap": 0.0, "Mid Cap": 0.0, "Small Cap": 14000000.0,
        "International": 0.0, "Debt & Arbitrage": 0.0,
    }
    target_exp_pct = {
        "Large Cap": {"min": 40.0, "max": 60.0},
        "Mid Cap": {"min": 20.0, "max": 40.0},
        "Small Cap": {"min": 5.0, "max": 10.0},
        "International": {"min": 0.0, "max": 0.0},
        "Debt & Arbitrage": {"min": 0.0, "max": 0.0},
    }
    total_mf = 14000000.0

    _rows_plan, _sum_plan, harvest_rows = _build_tax_aware_rebalance_plan(
        rows, actual_exp_mv, target_exp_pct, total_mf)

    # Each scheme should appear at most once
    schemes = [r["Scheme"] for r in harvest_rows]
    assert len(schemes) == len(set(schemes)), f"Duplicate schemes found: {schemes}"


def test_normalize_plan_midpoints_sums_to_100():
    ranges = {
        "Large Cap": {"min": 40.0, "max": 60.0},
        "Mid Cap": {"min": 20.0, "max": 40.0},
        "Small Cap": {"min": 0.0, "max": 0.0},
        "International": {"min": 0.0, "max": 0.0},
        "Debt & Arbitrage": {"min": 0.0, "max": 0.0},
    }
    mids = _normalize_plan_midpoints(ranges)
    assert round(sum(mids.values()), 2) == 100.0


def test_normalize_plan_midpoints_below_100_boosts_large_cap_first():
    # Midpoints sum to 90: Large Cap 30, Mid Cap 20, Small 20, Intl 0, Debt 20
    ranges = {
        "Large Cap": {"min": 30.0, "max": 60.0},
        "Mid Cap": {"min": 20.0, "max": 40.0},
        "Small Cap": {"min": 20.0, "max": 20.0},
        "International": {"min": 0.0, "max": 0.0},
        "Debt & Arbitrage": {"min": 20.0, "max": 20.0},
    }
    mids = _normalize_plan_midpoints(ranges)
    assert round(sum(mids.values()), 2) == 100.0
    # Gap of 10 goes to Large Cap first (has 30pp headroom to max 60)
    assert mids["Large Cap"] == 40.0
    assert mids["Mid Cap"] == 20.0
    assert mids["Small Cap"] == 20.0
    assert mids["International"] == 0.0
    assert mids["Debt & Arbitrage"] == 20.0


def test_normalize_plan_midpoints_below_100_spills_to_mid_cap():
    # Large Cap already at max (60), total is 95, gap of 5 spills to Mid Cap
    ranges = {
        "Large Cap": {"min": 60.0, "max": 60.0},
        "Mid Cap": {"min": 20.0, "max": 50.0},
        "Small Cap": {"min": 5.0, "max": 5.0},
        "International": {"min": 0.0, "max": 0.0},
        "Debt & Arbitrage": {"min": 10.0, "max": 10.0},
    }
    mids = _normalize_plan_midpoints(ranges)
    assert round(sum(mids.values()), 2) == 100.0
    # Large Cap stays at max (60), Mid Cap gets the +5 boost
    assert mids["Large Cap"] == 60.0
    assert mids["Mid Cap"] == 25.0


def test_normalize_plan_midpoints_above_100_cuts_mid_cap_first():
    # Midpoints sum to 110: Large Cap 50, Mid Cap 40, Small 10, Intl 0, Debt 10
    ranges = {
        "Large Cap": {"min": 40.0, "max": 60.0},
        "Mid Cap": {"min": 20.0, "max": 50.0},
        "Small Cap": {"min": 10.0, "max": 10.0},
        "International": {"min": 0.0, "max": 0.0},
        "Debt & Arbitrage": {"min": 10.0, "max": 10.0},
    }
    mids = _normalize_plan_midpoints(ranges)
    assert round(sum(mids.values()), 2) == 100.0
    # Gap of 10 comes from Mid Cap first (down to min 20)
    assert mids["Mid Cap"] == 30.0
    assert mids["Large Cap"] == 50.0


def test_normalize_plan_midpoints_above_100_spills_to_large_cap():
    # Mid Cap already at min (20), total is 105, gap of 5 comes from Large Cap
    ranges = {
        "Large Cap": {"min": 30.0, "max": 60.0},
        "Mid Cap": {"min": 20.0, "max": 20.0},
        "Small Cap": {"min": 25.0, "max": 25.0},
        "International": {"min": 0.0, "max": 0.0},
        "Debt & Arbitrage": {"min": 10.0, "max": 10.0},
    }
    mids = _normalize_plan_midpoints(ranges)
    assert round(sum(mids.values()), 2) == 100.0
    # Mid Cap stays at min (20), Large Cap takes the -5 cut
    assert mids["Mid Cap"] == 20.0
    assert mids["Large Cap"] == 45.0


def test_build_tax_aware_rebalance_plan_sells_most_overweight_bucket_first():
    # Small Cap is 40L overweight; Large Cap is 5L overweight.
    # Small Cap should get priority for the LTCG budget even if it has a
    # higher gain ratio (less tax-efficient) than Large Cap.
    rows = [
        {"scheme_code": "SC1", "bucket": "Small Cap", "market_value": 14000000.0,
         "cost": 10000000.0, "unrealized": 4000000.0},   # gain ratio 40%
        {"scheme_code": "LC1", "bucket": "Large Cap", "market_value": 10500000.0,
         "cost": 10000000.0, "unrealized": 500000.0},     # gain ratio ~4.8%
    ]
    actual_exp_mv = {
        "Large Cap": 10500000.0, "Mid Cap": 0.0, "Small Cap": 14000000.0,
        "International": 0.0, "Debt & Arbitrage": 0.0,
    }
    target_exp_pct = {
        "Large Cap": {"min": 40.0, "max": 60.0},
        "Mid Cap": {"min": 20.0, "max": 40.0},
        "Small Cap": {"min": 10.0, "max": 20.0},
        "International": {"min": 0.0, "max": 0.0},
        "Debt & Arbitrage": {"min": 0.0, "max": 0.0},
    }
    total_mf = 24500000.0

    rows_plan, _sum_plan, _harvest = _build_tax_aware_rebalance_plan(
        rows, actual_exp_mv, target_exp_pct, total_mf)

    actions = {r["Exposure Bucket"]: r for r in rows_plan}
    # Small Cap (drift ~ -9.55M) is far more overweight than Large Cap.
    # Small Cap should be processed first and get the LTCG budget.
    sc = actions["Small Cap"]
    lc = actions["Large Cap"]
    assert sc["Tax-Free Sell ₹"] > 0, "Small Cap should get tax-free sell"
    # Small Cap's sell should be >= Large Cap's sell (priority for most overweight)
    assert sc["Tax-Free Sell ₹"] >= lc["Tax-Free Sell ₹"], (
        f"Small Cap sell {sc['Tax-Free Sell ₹']} should be >= Large Cap sell {lc['Tax-Free Sell ₹']}"
    )


def test_build_tax_aware_rebalance_plan_trades_only_out_of_range_buckets():
    # Large Cap in range (no trade), Mid Cap out of range (still trades).
    # Percentages must sum to 100% across the two equity buckets.
    rows = [
        {"scheme_code": "L1", "bucket": "Large Cap", "market_value": 500.0,
         "cost": 400.0, "unrealized": 100.0},
        {"scheme_code": "M1", "bucket": "Mid Cap", "market_value": 500.0,
         "cost": 400.0, "unrealized": 100.0},
    ]
    actual_exp_mv = {
        "Large Cap": 500.0, "Mid Cap": 500.0, "Small Cap": 0.0,
        "International": 0.0, "Debt & Arbitrage": 0.0,
    }
    target_exp_pct = {
        "Large Cap": {"min": 40.0, "max": 60.0},
        "Mid Cap": {"min": 20.0, "max": 40.0},
        "Small Cap": {"min": 0.0, "max": 0.0},
        "International": {"min": 0.0, "max": 0.0},
        "Debt & Arbitrage": {"min": 0.0, "max": 0.0},
    }
    total_mf = 1000.0
    # Projected 50/50: Large Cap 50% -> in range 40-60 (no trade).
    #                  Mid Cap 50% -> above max 40% (overweight, trades).
    projected_exp_mv = {
        "Large Cap": 500.0, "Mid Cap": 500.0, "Small Cap": 0.0,
        "International": 0.0, "Debt & Arbitrage": 0.0,
    }

    rows_plan, _sum_plan, _harvest_plan = _build_tax_aware_rebalance_plan(
        rows, actual_exp_mv, target_exp_pct, total_mf,
        projected_exp_mv=projected_exp_mv,
        use_projected=True,
    )
    actions = {r["Exposure Bucket"]: r["Action"] for r in rows_plan}
    assert actions["Large Cap"] == "Within Range (No Trade)"
    assert actions["Mid Cap"].startswith("Sell")
    assert rows_plan[1]["Tax-Free Sell ₹"] > 0
