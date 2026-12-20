"""Portfolio and Mutual Funds pages must use identical MF analytics."""
from __future__ import annotations

from datetime import date

import pytest

from app import mf_ui
from src.mf import personal_performance as pp

AS_OF = date(2026, 1, 1)


def _profile_data():
    transactions = [
        {"person_id": 1, "scheme_code": "A", "trade_date": "2023-01-01",
         "side": "SIP", "units": 100, "amount": 1000},
        {"person_id": 1, "scheme_code": "C1", "trade_date": "2024-01-01",
         "side": "SIP", "units": 10, "amount": 1000},
        {"person_id": 1, "scheme_code": "C1", "trade_date": "2025-01-01",
         "side": "REDEMPTION", "units": 10, "amount": 1200},
        {"person_id": 2, "scheme_code": "B", "trade_date": "2023-01-01",
         "side": "SIP", "units": 50, "amount": 1000},
        {"person_id": 2, "scheme_code": "C2", "trade_date": "2024-01-01",
         "side": "SIP", "units": 10, "amount": 1000},
        {"person_id": 2, "scheme_code": "C2", "trade_date": "2025-01-01",
         "side": "REDEMPTION", "units": 10, "amount": 1200},
    ]
    rows = [
        {"person_id": 1, "scheme_code": "A", "units": 100, "nav": 20,
         "market_value": 2000, "cost": 1000, "bucket": "Large Cap"},
        {"person_id": 2, "scheme_code": "B", "units": 50, "nav": 40,
         "market_value": 2000, "cost": 1000, "bucket": "Debt"},
    ]
    navs = {
        "A": [(date(2023, 1, 1), 10), (AS_OF, 20)],
        "B": [(date(2023, 1, 1), 20), (AS_OF, 40)],
    }
    return transactions, rows, navs


@pytest.mark.parametrize(
    ("profile_name", "person_id"),
    [("All", None), ("Reema", 1), ("Deepak", 2)],
)
def test_portfolio_and_mf_page_xirr_and_corpus_parity(
    profile_name, person_id, monkeypatch
):
    transactions, all_rows, all_navs = _profile_data()
    scoped_rows = [
        row for row in all_rows
        if person_id is None or row["person_id"] == person_id
    ]
    scoped_transactions = [
        tx for tx in transactions
        if person_id is None or tx["person_id"] == person_id
    ]
    codes = {row["scheme_code"] for row in scoped_rows}
    navs = {code: all_navs[code] for code in codes}
    monkeypatch.setattr(mf_ui, "_mf_cache_inputs", lambda *_args, **_kwargs: (1, 2, ()))

    flags = {
        "person_id": person_id,
        "include_closed": True,
        "include_switches": True,
    }
    portfolio_summary = pp.compute_canonical_mf_summary(
        rows=scoped_rows,
        mf_txs=scoped_transactions,
        nav_series_loader=lambda _codes, _isins: navs,
        as_of_date=AS_OF,
        total_cost_override=sum(row["cost"] for row in scoped_rows),
        total_mv_override=sum(row["market_value"] for row in scoped_rows),
        xirr_calculator=pp.compute_mf_xirr,
        **flags,
    )
    mf_page_metrics = mf_ui.cached_mf_kpi_analytics(
        scoped_transactions,
        scoped_rows,
        {"funds": []},
        navs,
        as_of_date=AS_OF,
        **flags,
    )

    assert portfolio_summary["xirr"] == pytest.approx(
        mf_page_metrics["active_xirr"]["xirr_pct"]
    ), profile_name
    assert portfolio_summary["ltcg_free_corpus"] == pytest.approx(
        mf_page_metrics["corpus"]
    ), profile_name
    assert portfolio_summary["ltcg_eligible_market_value"] == pytest.approx(
        mf_page_metrics["denominator"]
    ), profile_name
    assert portfolio_summary["ltcg_free_corpus"] <= (
        portfolio_summary["ltcg_eligible_market_value"]
    )


@pytest.mark.parametrize(
    ("profile_name", "person_id"),
    [("All", None), ("Reema", 1), ("Deepak", 2)],
)
def test_portfolio_and_mf_page_snapshot_and_lookthrough_parity(
    profile_name, person_id, monkeypatch
):
    from types import SimpleNamespace

    from app.pages import holdings_research as mf_page
    from app.pages import portfolio as portfolio_page

    transactions, all_rows, all_navs = _profile_data()
    scope_rows = [
        row for row in all_rows
        if person_id is None or row["person_id"] == person_id
    ]
    scope_txs = [
        tx for tx in transactions
        if person_id is None or tx["person_id"] == person_id
    ]
    scope_codes = {row["scheme_code"] for row in scope_rows}
    navs = {code: all_navs[code] for code in scope_codes}
    mf_context = {
        "has_mf_data": True,
        "total_value": sum(row["market_value"] for row in scope_rows),
        "scheme_rows": [
            {
                "scheme_code": row["scheme_code"],
                "current_value": row["market_value"],
                "category": row["bucket"],
                "scheme_name": row["scheme_code"],
            }
            for row in scope_rows
        ],
    }

    def scheme_rows(ctx, **_kwargs):
        selected_id = ctx.filters.person_id
        rows = [
            row for row in all_rows
            if selected_id is None or row["person_id"] == selected_id
        ]
        txs = [
            tx for tx in transactions
            if selected_id is None or tx["person_id"] == selected_id
        ]
        total_cost = sum(row["cost"] for row in rows)
        total_value = sum(row["market_value"] for row in rows)
        for row in rows:
            row["weight_mv"] = row["market_value"] / total_value * 100
            row["weight_cost"] = row["cost"] / total_cost * 100
        return rows, {}, {}, total_cost, total_value, txs

    def lookthrough(ctx):
        selected_id = ctx.filters.person_id
        rows = [
            row for row in all_rows
            if selected_id is None or row["person_id"] == selected_id
        ]
        return {
            "funds": [
                {
                    "scheme_code": row["scheme_code"],
                    "equity_pct": 70.0,
                    "debt_pct": 30.0,
                    "cash_other_pct": 0.0,
                    "large_cap_pct": 40.0,
                    "mid_cap_pct": 20.0,
                    "small_cap_pct": 10.0,
                    "international_pct": 0.0,
                }
                for row in rows
            ]
        }

    ctx = SimpleNamespace(
        xirr_db_path="data/xirr.sqlite3",
        filters=SimpleNamespace(
            person_id=person_id,
            person_name=profile_name,
            end_date=AS_OF,
        ),
    )
    monkeypatch.setattr(portfolio_page, "_mf_scope", lambda _ctx: (
        mf_context, {}, scope_txs, "data/mf"
    ))
    monkeypatch.setattr(mf_page, "_scheme_rows", scheme_rows)
    monkeypatch.setattr(mf_page, "_compute_lookthrough", lookthrough)
    monkeypatch.setattr(
        mf_page,
        "_load_nav_series_map",
        lambda codes, _isins, **_kwargs: {
            code: all_navs[code] for code in codes if code in all_navs
        },
    )
    monkeypatch.setattr(
        mf_ui, "_mf_cache_inputs", lambda *_args, **_kwargs: (1, 2, ())
    )

    flags = {
        "include_closed": True,
        "include_switches": True,
        "as_of_date": AS_OF,
    }
    portfolio_summary = mf_page._legacy_summary_values(ctx, **flags)
    mf_rows, _, _, mf_cost, mf_value, mf_txs = mf_page._scheme_rows(ctx, **flags)
    mf_lookthrough = mf_page._compute_lookthrough(ctx)
    mf_kpis = mf_ui.cached_mf_kpi_analytics(
        mf_txs,
        mf_rows,
        mf_lookthrough,
        navs,
        person_id=person_id,
        **flags,
    )

    portfolio_split = portfolio_page._mf_set1_buckets_for_overview(
        ctx, mf_context
    )
    page3_weighted = mf_page._weighted_bucket_allocations(
        mf_lookthrough["funds"], mf_rows, "market_value"
    )
    page3_split = mf_page._set1_pie_series(page3_weighted)
    portfolio_total = sum(portfolio_split.values())
    page3_total = sum(page3_split.values())

    assert portfolio_summary["mf_val"] == pytest.approx(mf_value), profile_name
    assert portfolio_summary["mf_inv"] == pytest.approx(mf_cost), profile_name
    assert portfolio_summary["ltcg_free_percent"] <= 100.0, profile_name
    assert mf_kpis["percent"] <= 100.0, profile_name
    assert portfolio_total == pytest.approx(mf_value), profile_name
    assert page3_total == pytest.approx(100.0), profile_name
    for bucket, amount in portfolio_split.items():
        if amount > 0:
            assert amount / portfolio_total * 100 == pytest.approx(
                page3_split[bucket]
            ), profile_name
