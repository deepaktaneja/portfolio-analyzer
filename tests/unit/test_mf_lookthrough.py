"""Unit tests for the MF look-through allocation engine (src/mf/lookthrough.py)."""
from __future__ import annotations

from datetime import date, timedelta

from src.mf import lookthrough as lt

FRESH_DATE = (date.today() - timedelta(days=1)).isoformat()


def test_holding_asset_class_keywords():
    assert lt.holding_asset_class({"sector": "Debt"}) == "Debt"
    assert lt.holding_asset_class({"sector": "IT"}) == "Equity"
    assert lt.holding_asset_class({"sector": "Cash"}) == "Cash/Other"
    assert lt.holding_asset_class({"stock_name": "HDFC Liquid Fund"}) == "Debt"
    assert lt.holding_asset_class(None) is None


def test_holding_market_cap_bucket_from_fields():
    assert lt.holding_market_cap_bucket({"market_cap": "Large Cap"}) == "Large Cap"
    assert lt.holding_market_cap_bucket({"market_cap_bucket": "Mid Cap"}) == "Mid Cap"
    assert lt.holding_market_cap_bucket({"amfi_rank": 5}) == "Large Cap"
    assert lt.holding_market_cap_bucket({"amfi_rank": 100}) == "Large Cap"
    assert lt.holding_market_cap_bucket({"amfi_rank": 250}) == "Mid Cap"
    assert lt.holding_market_cap_bucket({"amfi_rank": 500}) == "Small Cap"
    assert lt.holding_market_cap_bucket({"sector": "IT"}) is None


def test_scheme_allocation_hybrid_split():
    holdings = [
        {"stock_isin": "INE1", "weight_pct": 60, "sector": "IT", "market_cap": "Large Cap"},
        {"stock_isin": "INE2", "weight_pct": 40, "sector": "Debt"},
    ]
    a = lt.scheme_allocation_from_holdings(holdings)
    assert a["equity_pct"] == 60.0
    assert a["debt_pct"] == 40.0
    assert a["cash_other_pct"] == 0.0
    assert a["market_cap"]["Large Cap"] == 60.0
    assert a["total_pct"] == 100.0


def test_scheme_allocation_debt_fund_is_100_debt():
    holdings = [{"stock_isin": "INE1", "weight_pct": 100, "sector": "Debt"}]
    a = lt.scheme_allocation_from_holdings(holdings)
    assert a["debt_pct"] == 100.0
    assert a["equity_pct"] == 0.0
    assert a["market_cap"]["Large Cap"] == 0.0


def test_scheme_allocation_cash_other():
    holdings = [
        {"stock_isin": "INE1", "weight_pct": 30, "sector": "Cash"},
        {"stock_isin": "INE2", "weight_pct": 70, "sector": "IT"},
    ]
    a = lt.scheme_allocation_from_holdings(holdings)
    assert a["cash_other_pct"] == 30.0
    assert a["equity_pct"] == 70.0


def test_compute_look_through_totals():
    funds = [
        {"scheme_code": "A", "allocation": {"equity_pct": 60.0, "debt_pct": 40.0, "cash_other_pct": 0.0},
         "market_cap": {"Large Cap": 60.0, "Mid Cap": 0.0, "Small Cap": 0.0, "International": 0.0}},
        {"scheme_code": "B", "allocation": {"equity_pct": 0.0, "debt_pct": 100.0, "cash_other_pct": 0.0},
         "market_cap": {"Large Cap": 0.0, "Mid Cap": 0.0, "Small Cap": 0.0, "International": 0.0}},
    ]
    res = lt.compute_look_through(funds)
    assert res["total"]["equity_pct"] == 30.0
    assert res["total"]["debt_pct"] == 70.0
    assert res["total"]["large_cap_pct"] == 30.0
    assert len(res["funds"]) == 2


def test_compute_look_through_flags_missing():
    funds = [{"scheme_code": "X", "allocation": None}]
    res = lt.compute_look_through(funds)
    assert res["missing"] == ["X"]
    assert res["funds"] == []


def test_lookthrough_market_cap_aggregation_mid_cap_contra():
    funds = [
        {"scheme_code": "M", "allocation": {"equity_pct": 100.0, "debt_pct": 0.0, "cash_other_pct": 0.0},
         "market_cap": {"Large Cap": 0.0, "Mid Cap": 100.0, "Small Cap": 0.0, "International": 0.0}},
        {"scheme_code": "C", "allocation": {"equity_pct": 100.0, "debt_pct": 0.0, "cash_other_pct": 0.0},
         "market_cap": {"Large Cap": 70.0, "Mid Cap": 0.0, "Small Cap": 30.0, "International": 0.0}},
    ]
    res = lt.compute_look_through(funds)
    assert res["total"]["mid_cap_pct"] == 50.0
    assert res["total"]["small_cap_pct"] == 15.0
    assert res["total"]["large_cap_pct"] == 35.0


def test_cache_roundtrip(tmp_path):
    cache = lt.SchemeAllocationCache(db_path=str(tmp_path / "lt.sqlite3"))
    holdings = [
        {"stock_isin": "INE1", "weight_pct": 60, "sector": "IT", "market_cap": "Large Cap"},
        {"stock_isin": "INE2", "weight_pct": 40, "sector": "Debt"},
    ]
    rec = {
        "scheme_code": "P1",
        "as_of_date": "2024-01-31",
        "allocation": lt.scheme_allocation_from_holdings(holdings),
        "constituents": holdings,
    }
    cache.save_scheme("P1", rec)
    loaded = cache.load_scheme("P1")
    assert loaded is not None
    assert loaded["allocation"]["equity_pct"] == 60.0
    assert loaded["allocation"]["debt_pct"] == 40.0
    assert loaded["allocation"]["cash_other_pct"] == 0.0
    assert len(loaded["constituents"]) == 2
    assert loaded["constituents"][0]["symbol"] == "INE1"


def test_cache_migrates_legacy_allocation_table(tmp_path):
    import sqlite3

    db_path = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "CREATE TABLE mf_scheme_allocation ("
            "scheme_code TEXT NOT NULL, as_of_date TEXT, equity_pct REAL, "
            "debt_pct REAL, PRIMARY KEY (scheme_code, as_of_date))"
        )
        conn.execute(
            "INSERT INTO mf_scheme_allocation "
            "(scheme_code, as_of_date, equity_pct, debt_pct) VALUES (?, ?, ?, ?)",
            ("LEGACY", "2026-01-31", 70.0, 28.0),
        )

    cache = lt.SchemeAllocationCache(db_path=str(db_path))
    loaded = cache.load_scheme("LEGACY")
    cache.close()

    assert loaded is not None
    assert loaded["allocation"]["cash_other_pct"] == 2.0
    assert loaded["source"] == lt.SOURCE_AMFI


def test_fetch_scheme_allocations_with_loader(tmp_path, monkeypatch):
    import httpx

    calls: list[str] = []

    def loader(code):
        calls.append(code)
        if code != "A":
            return None
        holdings = [
            {"stock_isin": "INE1", "weight_pct": 100, "sector": "Debt"},
        ]
        return {
            "scheme_code": code,
            "as_of_date": FRESH_DATE,
            "allocation": lt.scheme_allocation_from_holdings(holdings),
            "constituents": holdings,
        }

    class _ErrResponse:
        status_code = 404
        text = "not found"

        def json(self):
            return {"detail": "not found"}

        def raise_for_status(self):
            raise RuntimeError("HTTP 404")

    monkeypatch.setattr(httpx, "get", lambda url, timeout=None, **kwargs: _ErrResponse())

    cache = lt.SchemeAllocationCache(db_path=str(tmp_path / "lt2.sqlite3"))
    out = lt.fetch_scheme_allocations(["A", "B"], cache=cache, loader=loader)
    assert out["A"] is not None
    assert out["A"]["allocation"]["debt_pct"] == 100.0
    assert out["B"] is None
    out2 = lt.fetch_scheme_allocations(["A"], cache=cache, loader=loader)
    assert out2["A"] is not None
    assert calls.count("A") == 1


def test_scheme_allocation_from_category_debt_fund_is_100_debt():
    a = lt.scheme_allocation_from_category("Debt Scheme - Corporate Bond Fund", None)
    assert a is not None
    assert a["equity_pct"] == 0.0
    assert a["debt_pct"] == 100.0
    assert a["total_pct"] == 100.0
    assert all(v == 0.0 for v in a["market_cap"].values())


def test_scheme_allocation_from_category_hybrid_aggressive_split():
    a = lt.scheme_allocation_from_category(
        "Hybrid Scheme - Aggressive Hybrid Fund", None
    )
    assert a is not None
    assert a["equity_pct"] == 70.0
    assert a["debt_pct"] == 30.0
    # Hybrid cap split is scaled by equity_pct (70% -> 35/21/14)
    assert a["market_cap"]["Large Cap"] == 35.0
    assert a["market_cap"]["Mid Cap"] == 21.0
    assert a["market_cap"]["Small Cap"] == 14.0
    assert a["market_cap"]["International"] == 0.0
    assert round(sum(a["market_cap"].values()), 2) == 70.0


def test_scheme_allocation_from_category_hybrid_conservative_is_low_equity():
    a = lt.scheme_allocation_from_category(None, "Conservative Hybrid Fund")
    assert a is not None
    assert a["equity_pct"] == 30.0
    assert a["debt_pct"] == 70.0


def test_scheme_allocation_from_category_hybrid_keyword_names():
    a = lt.scheme_allocation_from_category(None, "HDFC Balanced Advantage Fund")
    assert a is not None
    assert a["equity_pct"] == 60.0
    assert a["debt_pct"] == 40.0
    b = lt.scheme_allocation_from_category(None, "Arbitrage Fund")
    assert b is not None
    # Arbitrage funds are always treated as 100% Debt (never equity / cap look-through).
    assert b["equity_pct"] == 0.0
    assert b["debt_pct"] == 100.0
    assert all(v == 0.0 for v in b["market_cap"].values())


def test_scheme_allocation_from_category_multi_cap_contra_flexi_get_realistic_split():
    for cat, name in (
        ("Equity Scheme - Flexi Cap Fund", None),
        ("Equity Scheme - Contra Fund", None),
        (None, "SBI Flexi Cap Fund"),
        (None, "Focused Equity Fund"),
    ):
        a = lt.scheme_allocation_from_category(cat, name)
        assert a is not None, (cat, name)
        assert a["equity_pct"] == 100.0
        assert a["debt_pct"] == 0.0
        # realistic spread, not 100% Large Cap
        assert a["market_cap"]["Large Cap"] == 50.0
        assert a["market_cap"]["Mid Cap"] == 30.0
        assert a["market_cap"]["Small Cap"] == 20.0
        assert a["market_cap"]["International"] == 0.0


def test_scheme_allocation_from_category_pinned_cap_class():
    a = lt.scheme_allocation_from_category("Equity Scheme - Mid Cap Fund", None)
    assert a is not None
    assert a["market_cap"]["Mid Cap"] == 100.0
    assert a["market_cap"]["Large Cap"] == 0.0
    b = lt.scheme_allocation_from_category(None, "SBI Large Cap Fund")
    assert b is not None
    assert b["market_cap"]["Large Cap"] == 100.0


def test_scheme_allocation_from_category_international():
    a = lt.scheme_allocation_from_category(None, "NASDAQ 100 Index Fund")
    assert a is not None
    assert a["equity_pct"] == 100.0
    assert a["market_cap"]["International"] == 100.0


def test_scheme_allocation_from_category_unknown_returns_none():
    assert lt.scheme_allocation_from_category(None, "Mystery Fund") is None
    assert lt.scheme_allocation_from_category(None, None) is None


def test_scheme_allocation_from_category_domestic_nifty_index_is_full_large_cap():
    # Domestic Nifty index funds are 100% Large Cap; US/NASDAQ index
    # funds remain International.
    a = lt.scheme_allocation_from_category(None, "Nifty 50 Index Fund-DP Growth")
    assert a is not None
    assert a["equity_pct"] == 100.0
    assert a["debt_pct"] == 0.0
    assert a["market_cap"]["Large Cap"] == 100.0
    assert a["market_cap"]["Mid Cap"] == 0.0
    assert a["market_cap"]["Small Cap"] == 0.0
    assert a["market_cap"]["International"] == 0.0
    b = lt.scheme_allocation_from_category(None, "NASDAQ 100 Index Fund")
    assert b is not None
    assert b["market_cap"]["International"] == 100.0
    assert b["market_cap"]["Large Cap"] == 0.0


def test_scheme_allocation_from_category_term_short_duration_funds_are_100_debt():
    for name in (
        "Short Term Fund - DP Growth-(formerly ICICI Prudential Short Term Plan)",
        "Dynamic Term Fund - DP Growth-(formerly ICICI Prudential Long Term Plan)",
        "Ultra Short Term Fund DP Growth-(formerly ICICI Prudential Regular Income Fund)",
        "Medium Term Fund - DP Growth-(formerly ICICI Prudential Corporate Bond Fund)",
    ):
        a = lt.scheme_allocation_from_category(None, name)
        assert a is not None, name
        assert a["equity_pct"] == 0.0
        assert a["debt_pct"] == 100.0
        assert all(v == 0.0 for v in a["market_cap"].values())
