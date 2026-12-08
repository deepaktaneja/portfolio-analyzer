"""Unit tests for the automated monthly public holdings API retrieval.

Covers:
- ``_is_disclosure_stale`` (35-day staleness window).
- ``_fetch_from_public_holdings_api`` (URL, 15s timeout, alias-key
  normalisation, persistence with ``source = SOURCE_API``).
- staleness-aware ``fetch_scheme_allocations`` (stale cached records
  are re-fetched; fresh cached records are reused; ``force_refresh``
  bypasses the cache).
- Arbitrage / Debt schemes are strictly 100% Debt and never trigger
  the public holdings API.
"""
from __future__ import annotations

import json
from datetime import date, timedelta

import httpx

from src.mf import lookthrough as lt

FRESH_DATE = (date.today() - timedelta(days=1)).isoformat()


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self.payload = payload
        self.status_code = status_code
        self.text = json.dumps(payload) if payload is not None else ""

    def json(self):
        return self.payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


def patch_httpx_get(monkeypatch, payload, status_code=200):
    """Patch httpx.get to serve *payload* (or error) for any URL."""
    calls: list[dict] = []

    def fake_get(url, timeout=None, **kwargs):
        calls.append({"url": url, "timeout": timeout})
        return FakeResponse(payload, status_code=status_code)

    monkeypatch.setattr(httpx, "get", fake_get)
    return calls


def patch_meta(monkeypatch, mapping: dict):
    import mf.data

    monkeypatch.setattr(
        mf.data, "get_fund_metadata_map", lambda session=None: mapping
    )


PUBLIC_PAYLOAD = {
    "scheme_code": "P1",
    "as_of_date": "2026-05-31",
    "holdings": [
        {"isin": "INE1", "name": "HDFC Bank", "sector": "IT", "pct_to_nav": 60.0},
        {"stock_isin": "INE2", "stock_name": "Some Debt Fund", "sector": "Debt", "weight": 40.0},
    ],
}


def test_is_disclosure_stale_variants():
    assert lt._is_disclosure_stale(None) is True
    assert lt._is_disclosure_stale("") is True
    assert lt._is_disclosure_stale("not-a-date") is True
    assert lt._is_disclosure_stale("2020-01-01") is True
    assert lt._is_disclosure_stale("2020-01-01", max_age_days=100000) is False
    assert lt._is_disclosure_stale("2020-01-01", max_age_days=0) is True
    assert lt._is_disclosure_stale(FRESH_DATE) is False
    stale = (date.today() - timedelta(days=40)).isoformat()
    assert lt._is_disclosure_stale(stale) is True
    recent = (date.today() - timedelta(days=10)).isoformat()
    assert lt._is_disclosure_stale(recent) is False


# ---------------------------------------------------------------------------
# _fetch_from_public_holdings_api
# ---------------------------------------------------------------------------

def test_fetch_from_public_holdings_api_normalizes_aliases(tmp_path, monkeypatch):
    calls = patch_httpx_get(monkeypatch, PUBLIC_PAYLOAD)
    cache = lt.SchemeAllocationCache(db_path=str(tmp_path / "lt.sqlite3"))
    rec = lt._fetch_from_public_holdings_api("P1", cache=cache)
    assert rec is not None
    assert rec["scheme_code"] == "P1"
    assert rec["source"] == lt.SOURCE_API
    assert rec["as_of_date"] == "2026-05-31"
    assert len(rec["constituents"]) == 2
    h0 = rec["constituents"][0]
    assert h0["isin"] == "INE1"
    assert h0["stock_isin"] == "INE1"
    assert h0["name"] == "HDFC Bank"
    assert h0["stock_name"] == "HDFC Bank"
    assert h0["sector"] == "IT"
    assert h0["weight_pct"] == 60.0
    a = rec["allocation"]
    assert a["equity_pct"] == 60.0
    assert a["debt_pct"] == 40.0
    assert a["total_pct"] == 100.0
    assert all(v == 0.0 for v in a["market_cap"].values())
    # persisted with source = SOURCE_API
    loaded = cache.load_scheme("P1")
    assert loaded is not None
    assert loaded["source"] == lt.SOURCE_API
    assert loaded["allocation"]["equity_pct"] == 60.0
    # URL + 15s timeout
    assert calls[0]["url"] == "https://fund-holdings-browser.vercel.app/api/amfi/P1"
    assert calls[0]["timeout"] == 15


def test_fetch_from_public_holdings_api_http_error_returns_none(tmp_path, monkeypatch):
    patch_httpx_get(monkeypatch, {"detail": "nope"}, status_code=500)
    cache = lt.SchemeAllocationCache(db_path=str(tmp_path / "lt.sqlite3"))
    assert lt._fetch_from_public_holdings_api("P1", cache=cache) is None


def test_fetch_from_public_holdings_api_no_holdings_returns_none(tmp_path, monkeypatch):
    patch_httpx_get(monkeypatch, {"scheme_code": "P1", "holdings": []})
    cache = lt.SchemeAllocationCache(db_path=str(tmp_path / "lt.sqlite3"))
    assert lt._fetch_from_public_holdings_api("P1", cache=cache) is None


def test_fetch_from_public_holdings_api_debt_scheme_never_calls_api(monkeypatch, tmp_path):
    patch_meta(monkeypatch, {"D1": {"scheme_code": "D1", "scheme_name": "HDFC Corporate Bond Fund", "category": "Debt"}})

    def boom_get(url, timeout=None, **kwargs):
        raise AssertionError("public API must not be called for a Debt scheme")

    monkeypatch.setattr(httpx, "get", boom_get)
    cache = lt.SchemeAllocationCache(db_path=str(tmp_path / "lt.sqlite3"))
    assert lt._fetch_from_public_holdings_api("D1", cache=cache) is None


# ---------------------------------------------------------------------------
# fetch_scheme_allocations: staleness + Arbitrage/Debt exclusion
# ---------------------------------------------------------------------------

def _seed_cache_record(cache, scheme_code, as_of_date):
    rec = {
        "scheme_code": scheme_code,
        "as_of_date": as_of_date,
        "allocation": {
            "equity_pct": 100.0, "debt_pct": 0.0, "cash_other_pct": 0.0,
            "market_cap": {"Large Cap": 100.0, "Mid Cap": 0.0, "Small Cap": 0.0, "International": 0.0},
        },
        "constituents": [],
        "source": lt.SOURCE_AMFI,
    }
    cache.save_scheme(scheme_code, rec)
    return rec


def test_fetch_scheme_allocations_reuses_fresh_cache(tmp_path):
    cache = lt.SchemeAllocationCache(db_path=str(tmp_path / "lt.sqlite3"))
    _seed_cache_record(cache, "S1", FRESH_DATE)
    calls: list[str] = []

    def loader(code):
        calls.append(code)

    out = lt.fetch_scheme_allocations(["S1"], cache=cache, loader=loader)
    assert out["S1"] is not None
    assert out["S1"]["source"] == lt.SOURCE_AMFI
    assert calls == []
    assert cache.is_stale("S1") is False


def test_fetch_scheme_allocations_refetches_stale_cache_record(tmp_path, monkeypatch):
    cache = lt.SchemeAllocationCache(db_path=str(tmp_path / "lt.sqlite3"))
    _seed_cache_record(cache, "S1", "2020-01-01")
    assert cache.is_stale("S1") is True

    calls: list[str] = []

    def loader(code):
        calls.append(code)
        return {
            "scheme_code": code,
            "as_of_date": FRESH_DATE,
            "allocation": {
                "equity_pct": 100.0, "debt_pct": 0.0, "cash_other_pct": 0.0,
                "market_cap": {"Large Cap": 100.0, "Mid Cap": 0.0, "Small Cap": 0.0, "International": 0.0},
            },
            "constituents": [],
            "source": lt.SOURCE_AMFI,
        }

    # Public API returns nothing for this scheme -> loader is used.
    patch_httpx_get(monkeypatch, {"scheme_code": "S1", "holdings": []})

    out = lt.fetch_scheme_allocations(["S1"], cache=cache, loader=loader)
    assert calls == ["S1"]
    assert out["S1"] is not None
    assert out["S1"]["allocation"]["equity_pct"] == 100.0


def test_fetch_scheme_allocations_force_refresh_bypasses_cache(tmp_path, monkeypatch):
    cache = lt.SchemeAllocationCache(db_path=str(tmp_path / "lt.sqlite3"))
    _seed_cache_record(cache, "S1", FRESH_DATE)
    calls: list[str] = []

    def loader(code):
        calls.append(code)

    # Public API yields nothing for this scheme -> loader is used.
    patch_httpx_get(monkeypatch, {"scheme_code": "S1", "holdings": []})

    out = lt.fetch_scheme_allocations(["S1"], cache=cache, loader=loader, force_refresh=True)
    assert calls == ["S1"]
    assert out["S1"] is None


def test_arbitrage_and_debt_schemes_are_strictly_100_debt(tmp_path, monkeypatch):
    patch_meta(monkeypatch, {
        "D1": {"scheme_code": "D1", "scheme_name": "HDFC Corporate Bond Fund", "category": "Debt"},
        "A1": {"scheme_code": "A1", "scheme_name": "Arbitrage Fund", "category": "Arbitrage"},
    })

    def boom_get(url, timeout=None, **kwargs):
        raise AssertionError("public API must not be called for Arbitrage/Debt schemes")

    monkeypatch.setattr(httpx, "get", boom_get)

    loader_calls: list[str] = []

    def loader(code):
        loader_calls.append(code)

    cache = lt.SchemeAllocationCache(db_path=str(tmp_path / "lt.sqlite3"))
    out = lt.fetch_scheme_allocations(["D1", "A1"], cache=cache, loader=loader)
    for code in ("D1", "A1"):
        rec = out[code]
        assert rec is not None
        a = rec["allocation"]
        assert a["equity_pct"] == 0.0
        assert a["debt_pct"] == 100.0
        assert a["cash_other_pct"] == 0.0
        assert all(v == 0.0 for v in a["market_cap"].values())
        assert rec["constituents"] == []
    assert loader_calls == []
    assert cache.load_scheme("D1") is None


