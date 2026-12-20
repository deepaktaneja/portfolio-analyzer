from __future__ import annotations

import inspect
from datetime import date
from types import SimpleNamespace

from app.mf_ui import cached_mf_kpi_analytics, get_canonical_consolidated_xirr
from mf.service import _is_closed_from_tx_balances
from src.mf.personal_performance import compute_mf_xirr
from src.xirr import compute_xirr


def _tx(person_id, code, day, side, amount, units, **extra):
    return {
        "person_id": person_id,
        "scheme_code": code,
        "trade_date": day,
        "side": side,
        "amount": amount,
        "units": units,
        **extra,
    }


def _nav(*points):
    return [(date.fromisoformat(day), value) for day, value in points]


def _xirr(txs, navs, *, person_id=None, include_closed=True, include_switches=True, include_charges=False):
    return compute_mf_xirr(
        txs,
        navs,
        person_id=person_id,
        include_closed=include_closed,
        as_of_date="2022-12-31",
        include_switches=include_switches,
        include_charges=include_charges,
    )


def test_all_people_and_single_person_scopes_use_the_requested_transactions():
    txs = [
        _tx(1, "FUND", "2020-01-01", "PURCHASE", 1000, 100),
        _tx(2, "FUND", "2021-01-01", "PURCHASE", 2000, 200),
    ]
    navs = {"FUND": _nav(("2020-01-01", 10), ("2022-12-30", 12))}

    all_people = _xirr(txs, navs)
    person_one = _xirr(txs, navs, person_id=1)

    assert all_people["xirr"] is not None
    assert person_one["xirr"] is not None
    assert len(all_people["cashflows"]) == 3
    assert len(person_one["cashflows"]) == 2
    assert all_people["cashflows"][-1][1] == 3600
    assert person_one["cashflows"][-1][1] == 1200
    assert all_people["nav_as_of_date"] == "2022-12-30"


def test_closed_scope_includes_or_excludes_redeemed_scheme_cashflows():
    txs = [
        _tx(1, "ACTIVE", "2020-01-01", "PURCHASE", 1000, 100),
        _tx(1, "CLOSED", "2020-01-01", "PURCHASE", 500, 50),
        _tx(1, "CLOSED", "2021-01-01", "REDEMPTION", 600, 50),
    ]
    navs = {
        "ACTIVE": _nav(("2020-01-01", 10), ("2022-12-30", 12)),
        "CLOSED": _nav(("2020-01-01", 10), ("2022-12-30", 10)),
    }

    pooled = _xirr(txs, navs, include_closed=True)
    active_only = _xirr(txs, navs, include_closed=False)

    assert pooled["cashflows"] != active_only["cashflows"]
    assert sum(amount for _, amount in pooled["cashflows"]) == 300
    assert sum(amount for _, amount in active_only["cashflows"]) == 200


def test_switch_and_stp_cashflows_are_optional_but_still_change_units():
    txs = [
        _tx(1, "SOURCE", "2020-01-01", "PURCHASE", 1000, 100),
        _tx(1, "SOURCE", "2021-01-01", "STP_OUT", 400, 40),
        _tx(1, "DEST", "2021-01-01", "SWITCH_IN", 400, 40),
    ]
    navs = {
        "SOURCE": _nav(("2020-01-01", 10), ("2022-12-30", 12)),
        "DEST": _nav(("2021-01-01", 10), ("2022-12-30", 11)),
    }

    with_switches = _xirr(txs, navs, include_switches=True)
    without_switches = _xirr(txs, navs, include_switches=False)

    assert len(with_switches["cashflows"]) == 4
    assert len(without_switches["cashflows"]) == 2
    assert without_switches["cashflows"] == [
        ("2020-01-01", -1000.0),
        ("2022-12-31", 1160.0),
    ]
    assert without_switches["cashflows"][-1][1] == 1160


def test_idcw_reinvestment_adds_units_without_becoming_new_external_investment():
    txs = [
        _tx(1, "FUND", "2020-01-01", "PURCHASE", 1000, 100),
        _tx(1, "FUND", "2021-01-01", "IDCW_REINVEST", 100, 10),
    ]
    navs = {"FUND": _nav(("2020-01-01", 10), ("2022-12-30", 12))}

    result = _xirr(txs, navs)

    assert result["cashflows"] == [
        ("2020-01-01", -1000.0),
        ("2022-12-31", 1320.0),
    ]


def test_closed_balance_falls_back_to_name_only_when_code_is_missing():
    name_key = "HDFCMIDCAP"

    assert not _is_closed_from_tx_balances(
        "118989",
        name_key,
        {"118989": 58018.0},
        {name_key: 0.0},
    )
    assert _is_closed_from_tx_balances(
        "118989",
        name_key,
        {},
        {name_key: 0.0},
    )


def test_charges_are_added_to_buy_outflows_when_requested():
    txs = [
        _tx(1, "FUND", "2020-01-01", "PURCHASE", 1000, 100, charges=10),
    ]
    navs = {"FUND": _nav(("2020-01-01", 10), ("2022-12-30", 12))}

    without_charges = _xirr(txs, navs)
    with_charges = _xirr(txs, navs, include_charges=True)

    assert without_charges["cashflows"][0][1] == -1000
    assert with_charges["cashflows"][0][1] == -1010


def test_paired_switch_out_switch_in_recycling_does_not_inflate_external_flows():
    """Paired SWITCH_OUT → SWITCH_IN recycling must not count as external
    inflow/outflow.  Only _MF_IN (SIP/PURCHASE/…) and _MF_OUT (REDEMPTION/
    SWP/…) are external flows; switches are internal recycled capital."""
    from app.pages.portfolio import _MF_IN, _MF_OUT

    internal_in_sides = {"SWITCH_IN", "STP_IN", "MERGER_IN"}
    internal_out_sides = {"SWITCH_OUT", "STP_OUT", "MERGER_OUT"}

    # A switch-out of ₹1L from SOURCE and a matching switch-in of ₹1L into DEST.
    txs = [
        _tx(1, "SOURCE", "2020-01-01", "PURCHASE", 100000, 1000),
        _tx(1, "SOURCE", "2021-06-01", "SWITCH_OUT", 100000, 500),
        _tx(1, "DEST", "2021-06-01", "SWITCH_IN", 100000, 500),
    ]

    # Classify each transaction exactly as holdings_research.py does.
    ext_in = 0.0
    ext_out = 0.0
    int_in = 0.0
    int_out = 0.0
    for t in txs:
        side = str(t["side"] or "").strip().upper()
        amt = abs(float(t["amount"] or 0))
        if side in _MF_IN:
            ext_in += amt
        elif side in _MF_OUT:
            ext_out += amt
        if side in internal_in_sides:
            int_in += amt
        elif side in internal_out_sides:
            int_out += amt

    # External flows: only the PURCHASE counts (₹100K in, ₹0 out).
    assert ext_in == 100000.0, f"external inflow {ext_in} should be only the PURCHASE"
    assert ext_out == 0.0, f"external outflow {ext_out} should be zero (switch-out is internal)"
    # Internal recycled capital: switch-out and switch-in tracked separately.
    assert int_in == 100000.0, f"internal inflow {int_in} should capture the SWITCH_IN"
    assert int_out == 100000.0, f"internal outflow {int_out} should capture the SWITCH_OUT"
    # Net external flow is just the original purchase; recycled capital nets to zero.
    assert ext_in - ext_out == 100000.0


def test_unmatched_merger_in_out_rows_are_internal_not_external_flows():
    """Unmatched MERGER_IN / MERGER_OUT rows are internal recycled capital,
    never external inflow/outflow.  Only _MF_IN / _MF_OUT are external flows."""
    from app.pages.portfolio import _MF_IN, _MF_OUT

    internal_in_sides = {"SWITCH_IN", "STP_IN", "MERGER_IN"}
    internal_out_sides = {"SWITCH_OUT", "STP_OUT", "MERGER_OUT"}

    # SOURCE fully merges out (unmatched MERGER_OUT, no MERGER_IN back into it);
    # DEST receives an unmatched MERGER_IN with no matching MERGER_OUT.
    txs = [
        _tx(1, "SOURCE", "2020-01-01", "PURCHASE", 100000, 1000),
        _tx(1, "SOURCE", "2021-06-01", "MERGER_OUT", 100000, 1000),
        _tx(1, "DEST", "2021-06-01", "MERGER_IN", 100000, 1000),
    ]

    ext_in = 0.0
    ext_out = 0.0
    int_in = 0.0
    int_out = 0.0
    for t in txs:
        side = str(t["side"] or "").strip().upper()
        amt = abs(float(t["amount"] or 0))  # sign-normalized magnitude
        if side in _MF_IN:
            ext_in += amt
        elif side in _MF_OUT:
            ext_out += amt
        if side in internal_in_sides:
            int_in += amt
        elif side in internal_out_sides:
            int_out += amt

    # External flows: only the original PURCHASE counts; unmatched mergers are
    # still internal recycled capital, never external inflow/outflow.
    assert ext_in == 100000.0, f"external inflow {ext_in} should be only the PURCHASE"
    assert ext_out == 0.0, f"external outflow {ext_out} should be zero (merger-out is internal)"
    assert int_in == 100000.0, f"internal inflow {int_in} should capture the MERGER_IN"
    assert int_out == 100000.0, f"internal outflow {int_out} should capture the MERGER_OUT"
    assert ext_in - ext_out == 100000.0


def test_negative_redemption_amount_does_not_flip_flow_direction():
    """A REDEMPTION row with a negative raw amount must still be treated as an
    external outflow (side classification, not raw sign, determines direction)."""
    from app.pages.portfolio import _MF_IN, _MF_OUT

    internal_out_sides = {"SWITCH_OUT", "STP_OUT", "MERGER_OUT"}

    # Deepak-style: 84 REDEMPTION rows with negative raw amounts.
    txs = [
        _tx(1, "FUND", "2024-03-01", "REDEMPTION", -50000, 500),   # negative raw amount
        _tx(1, "FUND", "2024-06-01", "SWITCH_OUT", -200000, 2000), # negative raw amount
        _tx(1, "FUND", "2024-07-01", "PURCHASE", 300000, 3000),    # positive raw amount
    ]

    ext_in = 0.0
    ext_out = 0.0
    int_out = 0.0
    for t in txs:
        side = str(t["side"] or "").strip().upper()
        amt = abs(float(t["amount"] or 0))  # sign-normalized magnitude
        if side in _MF_IN:
            ext_in += amt
        elif side in _MF_OUT:
            ext_out += amt
        if side in internal_out_sides:
            int_out += amt

    assert ext_in == 300000.0, f"external inflow {ext_in}"
    assert ext_out == 50000.0, f"external outflow {ext_out} (negative redemption must not flip sign)"
    assert int_out == 200000.0, f"internal outflow {int_out} (negative switch-out must not flip sign)"


def test_consolidated_since_inception_xirr_uses_combined_cashflows():
    ctx = SimpleNamespace(
        filters=SimpleNamespace(
            show_equity=True,
            show_mf=True,
            asset_type="All",
        )
    )
    equity_flows = [
        ("2020-01-01", -100.0),
        ("2022-01-01", 121.0),
    ]
    mf_flows = [
        ("2020-01-01", -100.0),
        ("2022-01-01", 144.0),
    ]

    result = get_canonical_consolidated_xirr(
        ctx,
        equity_xirr=0.10,
        mf_xirr=0.20,
        equity_val=100.0,
        mf_val=100.0,
        equity_flows=equity_flows,
        mf_flows=mf_flows,
        since_inception=True,
    )

    assert result == compute_xirr(equity_flows + mf_flows)
    assert result != 0.15


def test_cached_mf_kpi_analytics_defaults_include_closed_true_switches_false():
    """cached_mf_kpi_analytics must default to include_closed=True,
    include_switches=False so Section 1 MF XIRR uses full external history
    and excludes internal switch/STP/merger recycled capital."""
    sig = inspect.signature(cached_mf_kpi_analytics)
    assert sig.parameters["include_closed"].default is True
    assert sig.parameters["include_switches"].default is False

    # Behaviour: switches must not appear as external flows when defaults
    # are used.  A PURCHASE + paired SWITCH_OUT/SWITCH_IN should yield only
    # the PURCHASE as external inflow.
    txs = [
        _tx(1, "FUND", "2020-01-01", "PURCHASE", 100000, 1000),
        _tx(1, "FUND", "2021-06-01", "SWITCH_OUT", 50000, 500),
        _tx(1, "FUND", "2021-06-01", "SWITCH_IN", 50000, 500),
    ]
    rows = [
        {"scheme_code": "FUND", "units": 500.0, "market_value": 60000.0, "bucket": "Large Cap"},
    ]
    navs = {"FUND": _nav(("2020-01-01", 10.0), ("2022-12-30", 12.0))}

    result = cached_mf_kpi_analytics(
        txs, rows, {}, navs,
        person_id=1,
        as_of_date="2022-12-31",
    )

    cf = result["active_xirr"]["cashflows"]
    # Only the PURCHASE (₹-100K) and terminal value should be external flows.
    in_flows = [a for _, a in cf if a > 0]
    out_flows = [a for _, a in cf if a < 0]
    assert sum(out_flows) == -100000.0, f"external outflows {out_flows} should be only the PURCHASE"
    assert abs(sum(in_flows) - 60000.0) < 1e-6, f"terminal inflow should be ₹60,000 got {sum(in_flows)}"
    assert len(cf) == 2, f"expected 2 cashflows (purchase + terminal) got {len(cf)}"
