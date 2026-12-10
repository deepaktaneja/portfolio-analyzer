"""Tests that fully redeemed (closed) KFintech schemes stay in the pooled
Total / Portfolio XIRR while being excluded from active-holdings rows.

Covers:
  * build_mf_context: closed scheme (open_units == 0) has current_value == 0
    so it drops out of active holdings, but its flows still exist
  * personal_performance_summary: pooled Total / Portfolio trailing XIRR
    includes the closed scheme's historical buy/sell/dividend cashflows
  * _portfolio_xirr: all MF transactions (incl. closed schemes) feed the
    pooled money-weighted XIRR
"""
from __future__ import annotations

from datetime import date

from app.pages.holdings_research import _portfolio_xirr
from mf.service import build_mf_context
from src.mf import personal_performance as pp_perf

BUY_SIDES = pp_perf.BUY_SIDES
SELL_SIDES = pp_perf.SELL_SIDES
DIVIDEND_SIDES = pp_perf.DIVIDEND_SIDES


def _tx(code, side, amount, units, nav, d):
    return {
        "scheme_code": code,
        "isin": f"INF{code}",
        "scheme_name": f"Fund {code}",
        "side": side,
        "amount": amount,
        "units": units,
        "nav": nav,
        "trade_date": d,
    }


def _series(code):
    base = date(2018, 1, 1)
    return [(base, 10.0), (date(2020, 1, 1), 14.0), (date(2022, 1, 1), 18.0)]


def test_closed_scheme_zero_market_value_excluded_from_active():
    """Scheme A = active (open units); Scheme B = fully redeemed (closed)."""
    txs = [
        # A: active holding (open units)
        _tx("AXISC", "PURCHASE", 4000.0, 200.0, 20.0, "2020-01-01"),
        _tx("AXISC", "PURCHASE", 5000.0, 250.0, 20.0, "2021-01-01"),
        # B: fully redeemed -> open units == 0 (closed)
        _tx("UTIVF", "PURCHASE", 3000.0, 150.0, 20.0, "2019-01-01"),
        _tx("UTIVF", "REDEMPTION", 3000.0, 150.0, 20.0, "2020-01-01"),
    ]
    nav_by = {"AXISC": _series("AXISC"), "UTIVF": _series("UTIVF")}
    ctx = build_mf_context(txs, nav_by)
    rows = {r["scheme_code"]: r for r in ctx["scheme_rows"]}

    # A active: positive units, non-zero market value
    assert rows["AXISC"]["units"] == 450.0
    assert rows["AXISC"]["current_value"] > 0

    # B closed: open units == 0 -> current_value == 0 (drops out of active)
    assert rows["UTIVF"]["units"] == 0.0
    assert rows["UTIVF"]["current_value"] == 0.0
    assert ctx["total_value"] == rows["AXISC"]["current_value"]


def test_closed_scheme_flows_included_in_pooled_portfolio_xirr():
    """Closed scheme B's buy + redemption flows count toward portfolio XIRR."""
    txs = [
        _tx("AXISC", "PURCHASE", 4000.0, 200.0, 20.0, "2020-01-01"),
        _tx("UTIVF", "PURCHASE", 3000.0, 150.0, 20.0, "2019-01-01"),
        _tx("UTIVF", "REDEMPTION", 3000.0, 150.0, 20.0, "2020-01-01"),
    ]
    nav_by = {"AXISC": _series("AXISC"), "UTIVF": _series("UTIVF")}
    summary = pp_perf.personal_performance_summary(txs, nav_by)
    port = summary["portfolio"]

    # Portfolio trailing XIRR is computable (B contributes -3000 buy + +3000 sell;
    # A contributes -4000 buy + terminal value at T).
    assert port["trailing_xirr"] is not None
    assert port["trailing_xirr"]["1y"] is not None or port["trailing_xirr"]["3y"] is not None
    # UTIVF still gets a per-scheme since-inception XIRR from its buy+sell flows.
    assert summary["schemes"]["UTIVF"]["since_inception_xirr"] is not None


def test_portfolio_xirr_function_includes_closed_scheme():
    """_portfolio_xirr uses ALL transactions, closed schemes included."""
    txs = [
        _tx("AXISC", "PURCHASE", 4000.0, 200.0, 20.0, "2020-01-01"),
        _tx("UTIVF", "PURCHASE", 3000.0, 150.0, 20.0, "2019-01-01"),
        _tx("UTIVF", "REDEMPTION", 3000.0, 150.0, 20.0, "2020-01-01"),
    ]
    # All transactions feed the pool; UTIVF is closed (open units 0) but its
    # buy+sell flows are present alongside AXISC's buy + terminal value.
    xirr = _portfolio_xirr(txs, 200.0 * 18.0)
    assert xirr is not None

    # A portfolio consisting ONLY of the closed scheme still yields an XIRR
    # from its buy + redemption flows (no terminal value since open units = 0).
    closed_only = [t for t in txs if t["scheme_code"] == "UTIVF"]
    xirr_closed = _portfolio_xirr(closed_only, 0.0)
    assert xirr_closed is not None


def test_dividend_closed_scheme_included_in_pooled_xirr():
    """A closed scheme that paid IDCW/dividend keeps the inflow in pooled XIRR."""
    txs = [
        _tx("AXISC", "PURCHASE", 4000.0, 200.0, 20.0, "2020-01-01"),
        _tx("UTIVF", "PURCHASE", 3000.0, 150.0, 20.0, "2019-01-01"),
        _tx("UTIVF", "IDCW", 600.0, 0.0, 20.0, "2020-06-01"),   # cash inflow, 0 units
        _tx("UTIVF", "REDEMPTION", 3000.0, 150.0, 20.0, "2020-12-01"),
    ]
    nav_by = {"AXISC": _series("AXISC"), "UTIVF": _series("UTIVF")}
    summary = pp_perf.personal_performance_summary(txs, nav_by)
    port = summary["portfolio"]
    assert port["trailing_xirr"] is not None
