"""Tests for personal (user-transaction) holding performance analytics."""
from __future__ import annotations

import datetime as dt

from src.mf import personal_performance as pp


def _tx(code, d, side, units=0, amount=0):
    return {"scheme_code": code, "trade_date": d, "side": side,
            "units": units, "amount": amount}


def _series(points):
    return [(dt.date.fromisoformat(d), v) for d, v in points]


S1_TXS = [
    _tx("S1", "2022-06-30", "SIP", 100, 1000000),
    _tx("S1", "2024-01-15", "SIP", 50, 500000),
    _tx("S1", "2025-03-01", "REDEMPTION", 20, 300000),
]

S1_SERIES = _series([
    ("2022-06-30", 10.0),
    ("2024-01-15", 12.0),
    ("2025-03-01", 14.0),
    ("2026-12-31", 20.0),
])


def test_parse_tx_and_txs_by_scheme():
    grouped = pp.txs_by_scheme(S1_TXS)
    assert set(grouped) == {"S1"}
    assert len(grouped["S1"]) == 3
    assert grouped["S1"][0]["date"] == dt.date(2022, 6, 30)
    assert grouped["S1"][0]["side"] == "SIP"
    assert pp.units_held_on(grouped["S1"], dt.date(2022, 12, 31)) == 100.0
    assert pp.units_held_on(grouped["S1"], dt.date(2024, 1, 1)) == 100.0
    assert pp.units_held_on(grouped["S1"], dt.date(2024, 1, 15)) == 150.0
    assert pp.units_held_on(grouped["S1"], dt.date(2025, 3, 1)) == 130.0


def test_nav_on_latest_observation_on_or_before():
    s = _series([("2024-01-01", 100.0), ("2024-06-01", 110.0), ("2025-01-01", 120.0)])
    assert pp.nav_on(s, dt.date(2024, 3, 1)) == 100.0
    assert pp.nav_on(s, dt.date(2024, 7, 1)) == 110.0
    assert pp.nav_on(s, dt.date(2023, 1, 1)) is None


def test_modified_dietz_known_value():
    d0 = dt.date(2024, 1, 1)
    dn = dt.date(2024, 12, 31)
    flows = [(d0, -1000.0), (dn, 1100.0)]
    m = pp.modified_dietz(flows, d0, dn)
    assert m is not None and abs(m - 0.10) < 1e-9


def test_personal_trailing_xirr_none_when_first_purchase_after_t0():
    # T = 2026-12-31, n = 7 -> T0 = 2019-12-31; first purchase 2022-06-30 > T0
    tx = [_tx("S1", "2022-06-30", "SIP", 100, 1000000)]
    s = _series([("2022-06-30", 10.0), ("2026-12-31", 20.0)])
    assert pp.personal_trailing_xirr(tx, s, 7) is None


def test_personal_trailing_xirr_one_year_available():
    out = pp.personal_trailing_xirr(S1_TXS, S1_SERIES, 1)
    assert out is not None
    assert -1.0 < out < 1000.0


def test_personal_calendar_year_returns_structure():
    out = pp.personal_calendar_year_returns(S1_TXS, S1_SERIES,
                                            years=[2021, 2022, 2023, 2024, 2025, 2026])
    assert set(out) == {"2021", "2022", "2023", "2024", "2025", "2026"}
    assert out["2021"] is None      # no holdings in 2021
    assert out["2022"] is not None  # partial year (first purchase mid-2022)
    assert out["2024"] is not None
    assert out["2026"] is not None


def test_unit_adjusted_series_points_where_units_held():
    pts = pp.unit_adjusted_series(S1_TXS, S1_SERIES)
    assert pts
    for d, v in pts:
        assert v > 0
    # values are units * nav at the observation dates
    d0, v0 = pts[0]
    assert d0 == dt.date(2022, 6, 30) and abs(v0 - 100 * 10.0) < 1e-6


def test_risk_metrics_keys_and_dd():
    s = [(dt.date(2024, 1, 1), 100.0), (dt.date(2024, 1, 2), 110.0),
         (dt.date(2024, 1, 3), 90.0), (dt.date(2024, 1, 4), 85.0),
         (dt.date(2024, 1, 5), 95.0)]
    res = pp.risk_metrics(s)
    for k in ("annualized_return", "volatility", "max_drawdown",
              "current_drawdown", "sharpe", "sortino"):
        assert k in res
    assert res["max_drawdown"] is not None
    assert res["max_drawdown"]["max_drawdown"] < 0
    assert res["max_drawdown"]["peak_date"] == "2024-01-02"
    assert res["max_drawdown"]["trough_date"] == "2024-01-04"
    assert res["current_drawdown"] is not None and res["current_drawdown"] < 0
    assert res["volatility"] is not None
    assert res["sharpe"] is not None
    assert res["sortino"] is not None


def test_risk_metrics_window_years_restriction():
    s = [(dt.date(2020, 1, 1), 100.0), (dt.date(2020, 3, 1), 110.0),
         (dt.date(2021, 1, 1), 90.0), (dt.date(2021, 7, 1), 85.0)]
    full = pp.risk_metrics(s)
    # window_years=1 keeps only the two 2021 points -> 1 return -> vol None
    win = pp.risk_metrics(s, window_years=1)
    assert win["annualized_return"] is not None
    assert win["volatility"] is None
    # full series has 3 returns -> vol computable
    assert full["volatility"] is not None
    assert full["annualized_return"] is not None


def test_normalise_nav_series_converts_iso_strings():
    raw = [("2024-01-01", 100.0), ("2024-06-01", 110.0), ("bad", 5.0), ("2024-01-01", 99.0)]
    s = pp.normalise_nav_series(raw)
    assert s[0][0] == dt.date(2024, 1, 1) and s[0][1] == 99.0
    assert len(s) == 2


def test_personal_since_inception_xirr_available():
    out = pp.personal_since_inception_xirr(S1_TXS, S1_SERIES)
    assert out is not None


def test_portfolio_calendar_year_returns_structure():
    txs_by = pp.txs_by_scheme(S1_TXS)
    series_by = {"S1": pp.normalise_nav_series(S1_SERIES)}
    out = pp.portfolio_calendar_year_returns(txs_by, series_by,
                                             years=[2021, 2022, 2024])
    assert out["2021"] is None
    assert out["2022"] is not None
    assert out["2024"] is not None


def test_personal_performance_summary_end_to_end():
    s = pp.personal_performance_summary(S1_TXS, {"S1": S1_SERIES})
    assert set(s["schemes"]) == {"S1"}
    sch = s["schemes"]["S1"]
    assert set(sch["trailing_xirr"]) == {"1y", "2y", "3y", "5y", "7y"}
    assert set(sch["calendar_year_returns"]) >= {"2022", "2024", "2026"}
    assert isinstance(sch["risk"], dict)
    port = s["portfolio"]
    assert set(port["trailing_xirr"]) == {"1y", "2y", "3y", "5y", "7y"}
    assert "2022" in port["calendar_year_returns"]
    assert isinstance(port["risk"], dict)



def test_portfolio_since_inception_xirr_available():
    txs_by = pp.txs_by_scheme(S1_TXS)
    series_by = {"S1": pp.normalise_nav_series(S1_SERIES)}
    out = pp.portfolio_since_inception_xirr(txs_by, series_by)
    assert out is not None


def test_summary_portfolio_since_inception_present():
    s = pp.personal_performance_summary(S1_TXS, {"S1": S1_SERIES})
    assert "since_inception_xirr" in s["portfolio"]
    assert isinstance(s["portfolio"]["since_inception_xirr"], float) or \
        s["portfolio"]["since_inception_xirr"] is None


def test_trailing_xirr_none_when_scheme_entered_after_t0():
    # T = 2026-12-31, n = 1 -> T0 = 2025-12-31; first purchase 2026-01-15 > T0
    tx = [_tx("S1", "2026-01-15", "SIP", 10, 1000)]
    s = _series([("2026-01-15", 100.0), ("2026-12-31", 120.0)])
    assert pp.personal_trailing_xirr(tx, s, 1) is None


def test_trailing_xirr_no_explosion_for_redemption_inside_window():
    # S1: the 2Y window contains a redemption spike; the window flows
    # must stay in unit-value terms (no >500% XIRR explosion).
    out = pp.personal_trailing_xirr(S1_TXS, S1_SERIES, 2)
    assert out is not None
    assert -500.0 < out < 500.0


def test_window_flows_t0_transactions_not_double_counted():
    tx = [
        _tx("S1", "2024-12-31", "SIP", 10, 1000),
        _tx("S1", "2025-06-30", "SIP", 5, 500),
    ]
    s = _series([("2024-12-31", 100.0), ("2025-06-30", 110.0),
                  ("2026-12-31", 120.0)])
    T0 = dt.date(2024, 12, 31)
    T = dt.date(2026, 12, 31)
    flows = pp.window_flows(tx, s, T0, T)
    # purchase on T0 belongs to the opening unit balance only
    assert (T0, -1000.0) in flows
    # purchase strictly inside (T0, T] is an intermediate unit-value flow
    assert (dt.date(2025, 6, 30), -5 * 110.0) in flows
    # terminal inflow: 15 units at the final NAV
    assert (T, 15 * 120.0) in flows
    assert len([f for f in flows if f[0] == T0]) == 1


def test_solve_window_xirr_rejects_short_window():
    tx = [_tx("S1", "2024-01-01", "SIP", 10, 1000)]
    s = _series([("2024-01-01", 100.0), ("2024-01-20", 110.0)])
    T0 = dt.date(2024, 1, 1)
    T = dt.date(2024, 1, 20)
    assert (T - T0).days < pp.MIN_HOLDING_DAYS
    assert pp.solve_window_xirr(tx, s, T0, T) is None


def test_daily_return_series_cashflow_adjustment():
    tx = [
        _tx("S1", "2024-01-01", "SIP", 10, 1000),
        _tx("S1", "2024-01-03", "REDEMPTION", 2, 180),
    ]
    s = _series([("2024-01-01", 100.0), ("2024-01-02", 110.0),
                  ("2024-01-03", 90.0), ("2024-01-04", 95.0)])
    rets = pp.daily_return_series(tx, s)
    assert rets
    # first day has no previous value -> no return
    assert rets[0][0] == dt.date(2024, 1, 2)
    # day 2: no cashflow -> r = 110/100 - 1 = 0.1
    assert abs(rets[0][1] - 0.1) < 1e-9
    # day 3: time-weighted NAV return is 90/110 - 1 (unaffected by redemption)
    exp = (90.0 / 110.0) - 1.0
    assert abs(rets[1][1] - exp) < 1e-9


def test_risk_metrics_from_returns_keys():
    s = [
        (dt.date(2024, 1, 1), 0.1),
        (dt.date(2024, 1, 2), -0.05),
        (dt.date(2024, 1, 3), -0.02),
        (dt.date(2024, 1, 4), 0.02),
    ]
    res = pp.risk_metrics_from_returns(s)
    for k in ("annualized_return", "volatility", "max_drawdown",
              "current_drawdown", "sharpe", "sortino"):
        assert k in res
    assert res["annualized_return"] is not None
    assert res["volatility"] is not None
    assert res["max_drawdown"] is not None and res["max_drawdown"]["max_drawdown"] < 0
    assert res["sharpe"] is not None
    assert res["sortino"] is not None


def test_summary_risk_uses_daily_return_series():
    s = pp.personal_performance_summary(S1_TXS, {"S1": S1_SERIES})
    risk = s["schemes"]["S1"]["risk"]
    for k in ("annualized_return", "volatility", "max_drawdown",
              "current_drawdown", "sharpe", "sortino"):
        assert k in risk
    assert risk["annualized_return"] is not None
    assert risk["max_drawdown"] is not None and risk["max_drawdown"]["max_drawdown"] <= 0


def test_personal_benchmark_xirr_matches_scheme_when_benchmark_equals_scheme():
    # When benchmark NAV equals scheme NAV, PME XIRR == scheme XIRR -> alpha == 0.
    txs = [
        _tx("S1", "2022-06-30", "SIP", 100, 100000),
        _tx("S1", "2024-01-15", "SIP", 50, 60000),
    ]
    series = _series([("2022-06-30", 1000.0), ("2024-01-15", 1200.0),
                      ("2026-12-31", 2000.0)])
    as_of = dt.date(2026, 12, 31)
    bm, alpha = pp.personal_benchmark_xirr_for_scheme(txs, series, series, as_of)
    scheme_xirr = pp.personal_since_inception_xirr(txs, series)
    assert bm is not None
    assert alpha is not None
    assert abs(bm - scheme_xirr) < 1e-9
    assert abs(alpha - 0.0) < 1e-9


def test_personal_benchmark_xirr_none_when_benchmark_missing():
    txs = [_tx("S1", "2022-06-30", "SIP", 100, 100000)]
    series = _series([("2022-06-30", 1000.0), ("2026-12-31", 2000.0)])
    as_of = dt.date(2026, 12, 31)
    # No benchmark series -> None (graceful fallback)
    assert pp.personal_benchmark_xirr(txs, [], as_of) is None
    bm, alpha = pp.personal_benchmark_xirr_for_scheme(txs, series, [], as_of)
    assert bm is None
    assert alpha is None


def test_personal_benchmark_xirr_computed_even_for_short_holding():
    # Benchmark XIRR is computed whenever there are txs + benchmark data,
    # regardless of holding period (consistent with personal_since_inception_xirr).
    txs = [_tx("S1", "2026-06-01", "SIP", 10, 1000)]
    series = _series([("2026-06-01", 1000.0), ("2026-08-01", 1100.0)])
    as_of = dt.date(2026, 8, 1)
    result = pp.personal_benchmark_xirr(txs, series, as_of)
    assert result is not None
    # Benchmark went from 1000 -> 1100 in 2 months: ~+10% over 61 days
    # Annualized: (1100/1000)^(365/61) - 1 ≈ 77%
    assert 70.0 < result < 85.0


def test_scheme_lot_unlock_profile_equity_vs_debt():
    as_of = dt.date(2026, 1, 1)
    nav = 1200.0
    # Equity lot bought 2025-06-01: 214 days held < 365 -> locked.
    eq_txs = [_tx("E1", "2025-06-01", "SIP", 100, 100000)]
    prof = pp.scheme_lot_unlock_profile(eq_txs, "E1", nav, as_of, "Large Cap")
    assert prof["ltcg_free_value"] == 0.0
    assert prof["ltcg_free_pct"] == 0.0
    assert prof["next_unlock_date"] == dt.date(2026, 6, 2)
    assert prof["next_unlock_value"] == 100 * nav
    # Same lot as Debt: threshold 730 -> locked, unlock 2027-06-02.
    prof_d = pp.scheme_lot_unlock_profile(eq_txs, "E1", nav, as_of, "Debt")
    assert prof_d["ltcg_free_value"] == 0.0
    assert prof_d["next_unlock_date"] == dt.date(2027, 6, 2)
    assert prof_d["next_unlock_value"] == 100 * nav
    # International also uses 730-day threshold.
    prof_i = pp.scheme_lot_unlock_profile(eq_txs, "E1", nav, as_of, "International")
    assert prof_i["next_unlock_date"] == dt.date(2027, 6, 2)


def test_scheme_lot_unlock_profile_old_equity_lot_fully_free():
    as_of = dt.date(2026, 1, 1)
    nav = 1200.0
    # Equity lot bought 2023-01-01: ~1096 days held > 365 -> fully free.
    old_txs = [_tx("E1", "2023-01-01", "SIP", 100, 100000)]
    prof = pp.scheme_lot_unlock_profile(old_txs, "E1", nav, as_of, "Large Cap")
    assert prof["ltcg_free_value"] == 100 * nav
    assert prof["ltcg_free_pct"] == 100.0
    assert prof["next_unlock_date"] is None
    assert prof["next_unlock_value"] is None


def test_scheme_lot_unlock_profile_mixed_free_and_locked():
    as_of = dt.date(2026, 1, 1)
    nav = 1000.0
    # One free lot (2023-01-01) + one locked lot (2025-06-01), equity.
    mixed_txs = [
        _tx("E1", "2023-01-01", "SIP", 100, 100000),
        _tx("E1", "2025-06-01", "SIP", 50, 60000),
    ]
    prof = pp.scheme_lot_unlock_profile(mixed_txs, "E1", nav, as_of, "Large Cap")
    # Free: 100 units * 1000 = 100000; locked: 50 units * 1000 = 50000
    assert prof["ltcg_free_value"] == 100000.0
    assert prof["ltcg_free_pct"] == 66.67
    assert prof["next_unlock_date"] == dt.date(2026, 6, 2)
    assert prof["next_unlock_value"] == 50000.0


def test_mf_ltcg_corpus_uses_person_and_as_of_scopes_and_matching_denominator():
    as_of = dt.date(2026, 1, 1)
    txs = [
        {**_tx("S1", "2023-01-01", "SIP", 100, 10000), "person_id": 1},
        {**_tx("S1", "2025-06-01", "SIP", 50, 6000), "person_id": 1},
        {**_tx("S1", "2023-01-01", "SIP", 200, 20000), "person_id": 2},
        {**_tx("S1", "2026-02-01", "SIP", 100, 12000), "person_id": 1},
    ]
    rows = [{
        "scheme_code": "S1",
        "units": 150,
        "nav": 100,
        "market_value": 15000,
        "bucket": "Large Cap",
    }]
    result = pp.compute_mf_ltcg_corpus(
        txs,
        rows,
        {"S1": _series([("2026-01-01", 100)])},
        person_id=1,
        include_closed=False,
        include_switches=True,
        as_of_date=as_of,
    )

    assert result["corpus"] == 10000.0
    assert result["denominator"] == 15000.0
    assert result["percent"] == 10000.0 / 15000.0 * 100.0
    assert result["corpus"] <= result["denominator"]


def test_mf_ltcg_corpus_uses_active_valuation_as_denominator():
    as_of = dt.date(2026, 1, 1)
    txs = [_tx("S1", "2023-01-01", "SIP", 100, 10000)]
    rows = [{
        "scheme_code": "S1",
        "units": 200,
        "nav": 100,
        "market_value": 30000,
        "bucket": "Large Cap",
    }]
    result = pp.compute_mf_ltcg_corpus(
        txs,
        rows,
        {"S1": _series([("2026-01-01", 100)])},
        person_id=None,
        include_closed=False,
        include_switches=True,
        as_of_date=as_of,
    )

    assert result["corpus"] == 15000.0
    assert result["denominator"] == 30000.0
    assert result["percent"] == 50.0


def test_mf_active_xirr_uses_valuation_active_schemes():
    as_of = dt.date(2026, 1, 1)
    txs = [
        _tx("ACTIVE", "2023-01-01", "SIP", 10, 1000),
        _tx("EXITED", "2023-01-01", "SIP", 20, 2000),
    ]
    rows = [
        {"scheme_code": "ACTIVE", "units": 10, "market_value": 1200},
        {"scheme_code": "EXITED", "units": 0, "market_value": 0},
    ]
    seen = []

    def calculator(transactions, navs, **kwargs):
        seen.append((transactions, navs, kwargs))
        return {"xirr": 0.1, "xirr_pct": 10.0}

    result = pp.compute_mf_active_xirr(
        txs,
        rows,
        {},
        person_id=None,
        include_closed=False,
        include_switches=True,
        as_of_date=as_of,
        xirr_calculator=calculator,
    )

    assert result["xirr"] == 0.1
    assert [tx["scheme_code"] for tx in seen[0][0]] == ["ACTIVE"]
    assert seen[0][2]["include_closed"] is False
    assert seen[0][2]["active_scheme_codes"] == {"ACTIVE"}
    assert seen[0][2]["total_value_override"] == 1200


def test_mf_xirr_can_use_valuation_active_scope_with_incomplete_units():
    as_of = dt.date(2026, 1, 1)
    txs = [
        _tx("ACTIVE", "2023-01-01", "SIP", 10, 1000),
        _tx("ACTIVE", "2024-01-01", "REDEMPTION", 10, 1100),
    ]
    result = pp.compute_mf_xirr(
        txs,
        {},
        person_id=None,
        include_closed=False,
        as_of_date=as_of,
        include_switches=True,
        include_charges=False,
        total_value_override=100,
        active_scheme_codes={"ACTIVE"},
    )

    assert [flow[2] for flow in result["cashflows_labeled"]] == [
        "buy", "sell", "terminal_value"
    ]


def test_mf_bucket_xirr_is_person_scoped_and_passes_shared_flags():
    as_of = dt.date(2026, 1, 1)
    txs = [
        {**_tx("S1", "2024-01-01", "SIP", 10, 1000), "person_id": 1},
        {**_tx("S1", "2024-01-01", "SIP", 20, 2000), "person_id": 2},
    ]
    rows = [{"scheme_code": "S1", "units": 10, "market_value": 1200}]
    seen = []

    def calculator(transactions, navs, **kwargs):
        seen.append((transactions, navs, kwargs))
        return {"xirr": 0.1}

    equity_xirr, debt_xirr = pp.compute_mf_bucket_xirrs(
        txs,
        rows,
        {"funds": [{"scheme_code": "S1", "equity_pct": 100}]},
        {"S1": _series([("2024-01-01", 100), ("2026-01-01", 120)])},
        person_id=1,
        include_closed=False,
        include_switches=False,
        as_of_date=as_of,
        xirr_calculator=calculator,
    )

    assert equity_xirr == pp.annualize_pct(0.1)
    assert debt_xirr is None
    assert len(seen) == 1
    assert [tx["person_id"] for tx in seen[0][0]] == [1]
    assert seen[0][2]["person_id"] == 1
    assert seen[0][2]["include_closed"] is False
    assert seen[0][2]["include_switches"] is False
    assert seen[0][2]["as_of_date"] == as_of


def test_mf_bucket_xirr_weights_mixed_fund_flows_and_terminal_value():
    as_of = dt.date(2026, 1, 1)
    txs = [_tx("MIXED", "2024-01-01", "SIP", 10, 1000)]
    rows = [{"scheme_code": "MIXED", "units": 10, "market_value": 2000}]
    lookthrough = {
        "funds": [{
            "scheme_code": "MIXED",
            "allocation": {"equity_pct": 70.0, "debt_pct": 30.0},
        }]
    }
    seen = []

    def calculator(transactions, navs, **kwargs):
        seen.append((transactions, navs, kwargs))
        return {"xirr": 0.1}

    equity_xirr, debt_xirr = pp.compute_mf_bucket_xirrs(
        txs,
        rows,
        lookthrough,
        {"MIXED": _series([("2024-01-01", 100), ("2026-01-01", 200)])},
        person_id=None,
        include_closed=False,
        include_switches=True,
        as_of_date=as_of,
        xirr_calculator=calculator,
    )

    assert equity_xirr == pp.annualize_pct(0.1)
    assert debt_xirr == pp.annualize_pct(0.1)
    assert len(seen) == 2
    assert [call[0][0]["amount"] for call in seen] == [700.0, 300.0]
    assert [call[2]["total_value_override"] for call in seen] == [1400.0, 600.0]


def _daily_series(start_date, end_date, daily_ret):
    """Daily NAV series with constant daily return."""
    out = []
    d = start_date
    nav = 100.0
    while d <= end_date:
        out.append((d, round(nav, 6)))
        nav *= (1 + daily_ret)
        d += dt.timedelta(days=1)
    return out


def test_scheme_rolling_returns_exact_constant_growth():
    # Constant daily growth -> every rolling window has identical CAGR,
    # so median == mean == min == max.
    series = _daily_series(dt.date(2020, 1, 1), dt.date(2024, 12, 31), 0.0005)
    res = pp.scheme_rolling_returns(series, window_years=3)
    assert res is not None
    assert res["windows"] >= 30
    expected = (1.0005 ** 365.25) - 1.0
    assert abs(res["median"] - expected) < 1e-6
    assert abs(res["mean"] - expected) < 1e-6
    assert abs(res["min"] - expected) < 1e-6
    assert abs(res["max"] - expected) < 1e-6


def test_scheme_rolling_returns_5y():
    series = _daily_series(dt.date(2020, 1, 1), dt.date(2025, 12, 31), 0.0005)
    res = pp.scheme_rolling_returns(series, window_years=5)
    assert res is not None
    assert res["windows"] >= 30
    expected = (1.0005 ** 365.25) - 1.0
    assert abs(res["median"] - expected) < 1e-6


def test_scheme_rolling_returns_none_insufficient_data():
    # Too few observations for a 3Y rolling window (need >=30 windows).
    series = _series([("2022-01-01", 100.0), ("2023-01-01", 110.0),
                      ("2024-01-01", 120.0)])
    assert pp.scheme_rolling_returns(series, window_years=3) is None


def test_scheme_rolling_returns_beat_benchmark_pct_one():
    # Scheme grows faster than benchmark every day -> beats in all windows.
    scheme = _daily_series(dt.date(2020, 1, 1), dt.date(2024, 12, 31), 0.0005)
    bench = _daily_series(dt.date(2020, 1, 1), dt.date(2024, 12, 31), 0.0003)
    res = pp.scheme_rolling_returns(scheme, window_years=3,
                                    benchmark_series=bench)
    assert res is not None
    assert res["beat_benchmark_pct"] is not None
    assert abs(res["beat_benchmark_pct"] - 1.0) < 1e-9


def test_scheme_rolling_returns_beat_benchmark_none_when_no_benchmark():
    series = _daily_series(dt.date(2020, 1, 1), dt.date(2024, 12, 31), 0.0005)
    res = pp.scheme_rolling_returns(series, window_years=3,
                                    benchmark_series=None)
    assert res is not None
    assert res["windows"] >= 30
    assert res["beat_benchmark_pct"] is None


def test_summary_rolling_keys_present():
    series = _daily_series(dt.date(2020, 1, 1), dt.date(2024, 12, 31), 0.0005)
    s = pp.personal_performance_summary([], {"S1": series}, codes=["S1"])
    sch = s["schemes"]["S1"]
    assert "rolling_3y" in sch
    assert "rolling_5y" in sch
    r3 = sch["rolling_3y"]
    assert r3 is not None
    assert set(r3) == {"median", "mean", "min", "max", "windows",
                       "beat_benchmark_pct"}
    assert r3["windows"] >= 30

