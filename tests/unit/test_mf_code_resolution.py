"""Unit tests for ICICI/AMC product-code -> AMFI resolution, zero-balance
row filtering, and compute_look_through explicit-weight semantics.
"""
from __future__ import annotations

import sqlite3
from datetime import date, timedelta

import httpx

from app.pages.holdings_research import _is_zero_balance_row
from src.mf import lookthrough as lt

FRESH_DATE = (date.today() - timedelta(days=1)).isoformat()


class _FakeJsonResponse:
    def __init__(self, payload):
        self.payload = payload

    def json(self):
        return self.payload

    def raise_for_status(self):
        pass


def test_is_amfi_scheme_code():
    assert lt._is_amfi_scheme_code("123456")
    assert lt._is_amfi_scheme_code(" 123456 ")
    assert not lt._is_amfi_scheme_code("B292G")
    assert not lt._is_amfi_scheme_code("292E")
    assert not lt._is_amfi_scheme_code("")


def test_is_zero_balance_row():
    assert _is_zero_balance_row({"scheme_code": "A", "units": 0.0, "current_value": 0.0})
    assert _is_zero_balance_row({"scheme_code": "B", "units": 0.0, "current_value": 100.0})
    assert _is_zero_balance_row({"scheme_code": "C", "units": 5.0, "current_value": 0.0})
    assert not _is_zero_balance_row({"scheme_code": "D", "units": 5.0, "current_value": 100.0})
    assert not _is_zero_balance_row({"scheme_code": "E"})


def test_compute_look_through_explicit_weights_skip_zero():
    funds = [
        {"scheme_code": "A",
         "allocation": {"equity_pct": 60.0, "debt_pct": 40.0, "cash_other_pct": 0.0},
         "market_cap": {"Large Cap": 60.0, "Mid Cap": 0.0, "Small Cap": 0.0, "International": 0.0}},
        {"scheme_code": "B",
         "allocation": {"equity_pct": 30.0, "debt_pct": 70.0, "cash_other_pct": 0.0},
         "market_cap": {"Large Cap": 0.0, "Mid Cap": 0.0, "Small Cap": 0.0, "International": 0.0}},
    ]
    # B has an explicit weight of 0 -> skipped (no equal-weight fallback).
    res = lt.compute_look_through(funds, weights={"A": 0.5, "B": 0.0})
    assert [f["scheme_code"] for f in res["funds"]] == ["A"]
    # B has no weight entry at all -> also skipped.
    res2 = lt.compute_look_through(funds, weights={"A": 0.5})
    assert [f["scheme_code"] for f in res2["funds"]] == ["A"]
    # All weights zero -> no funds.
    res3 = lt.compute_look_through(funds, weights={"A": 0.0, "B": 0.0})
    assert res3["funds"] == []


def test_resolve_amfi_scheme_code_passthrough_and_unknown(tmp_path):
    lt.set_amfi_code_map_db(str(tmp_path / "map.sqlite3"))
    assert lt.resolve_amfi_scheme_code("123456") == "123456"
    assert lt.resolve_amfi_scheme_code("ZZZ") == "ZZZ"


def test_resolve_amfi_scheme_code_uses_cache(tmp_path):
    db = str(tmp_path / "map.sqlite3")
    lt.set_amfi_code_map_db(db)
    lt._save_amfi_code_map("B292G", "123456", "ABSL Focused")
    assert lt.resolve_amfi_scheme_code("B292G") == "123456"
    con = sqlite3.connect(db)
    rows = con.execute("SELECT code, amfi_code FROM amfi_code_map").fetchall()
    con.close()
    assert rows == [("B292G", "123456")]


def test_resolve_amfi_scheme_code_via_search_api(monkeypatch, tmp_path):
    db = str(tmp_path / "map.sqlite3")
    lt.set_amfi_code_map_db(db)

    class FakeResp:
        def json(self):
            return [
                {"schemeCode": 118989,
                 "schemeName": "HDFC Mid Cap Fund - Direct Plan - Growth Option"},
                {"schemeCode": 130496,
                 "schemeName": "HDFC Large & Mid Cap Fund - Regular Plan - Growth Option"},
            ]

        def raise_for_status(self):
            pass

    monkeypatch.setattr(httpx, "get", lambda url, **kwargs: FakeResp())
    code = lt.resolve_amfi_scheme_code("HMCOGT", "HDFC Mid Cap Fund-DG")
    assert code == "118989"
    assert lt._load_amfi_code_map().get("HMCOGT") == "118989"


def test_fetch_scheme_allocations_bridges_product_code(monkeypatch, tmp_path):
    """A product code (B292G) is resolved to the AMFI code (123456) and
    the public holdings API is queried with the AMFI code."""
    db = str(tmp_path / "map.sqlite3")
    lt.set_amfi_code_map_db(db)
    lt._save_amfi_code_map("B292G", "123456", "ABSL Focused")

    calls: list[str] = []

    class FakeResp:
        def __init__(self, payload):
            self.payload = payload

        def json(self):
            return self.payload

        def raise_for_status(self):
            pass

    def fake_get(url, timeout=None, **kwargs):
        calls.append(url)
        if "/api/amfi/123456" in url:
            return FakeResp({
                "scheme_code": "123456",
                "as_of_date": FRESH_DATE,
                "holdings": [
                    {"isin": "INE1", "name": "HDFC Bank", "sector": "IT", "pct_to_nav": 100.0},
                ],
            })
        raise AssertionError(url)

    monkeypatch.setattr(httpx, "get", fake_get)
    cache = lt.SchemeAllocationCache(db_path=str(tmp_path / "lt.sqlite3"))
    out = lt.fetch_scheme_allocations(["B292G"], cache=cache)
    assert out["B292G"] is not None
    assert out["B292G"]["source"] == lt.SOURCE_API
    assert any("/api/amfi/123456" in c for c in calls), calls
