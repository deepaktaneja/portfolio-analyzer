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
    assert m is not None and abs(m - 1.2) < 1e-9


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
    for k in ("annualized_return", "annualized_volatility", "max_drawdown",
              "current_drawdown", "sharpe", "sortino"):
        assert k in res
    assert res["max_drawdown"] is not None
    assert res["max_drawdown"]["max_drawdown"] < 0
    assert res["max_drawdown"]["peak_date"] == "2024-01-02"
    assert res["max_drawdown"]["trough_date"] == "2024-01-04"
    assert res["current_drawdown"] is not None and res["current_drawdown"] < 0
    assert res["annualized_volatility"] is not None
    assert res["sharpe"] is not None
    assert res["sortino"] is not None


def test_risk_metrics_window_years_restriction():
    s = [(dt.date(2020, 1, 1), 100.0), (dt.date(2020, 3, 1), 110.0),
         (dt.date(2021, 1, 1), 90.0), (dt.date(2021, 7, 1), 85.0)]
    full = pp.risk_metrics(s)
    # window_years=1 keeps only the two 2021 points -> 1 return -> vol None
    win = pp.risk_metrics(s, window_years=1)
    assert win["annualized_return"] is not None
    assert win["annualized_volatility"] is None
    # full series has 3 returns -> vol computable
    assert full["annualized_volatility"] is not None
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

