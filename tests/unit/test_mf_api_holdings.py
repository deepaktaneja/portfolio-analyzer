"""Unit tests for the MF Forecast holdings REST adapter (mf/portfolio.py).

The REST layer is mocked (httpx.get patched) with canned payloads for:
- an Aggressive Hybrid (~70/30 equity/debt, plus a cash sleeve),
- a Debt fund (100% debt),
- a Contra scheme (multi-cap holdings resolved via the local AMFI
  market-cap lookup by isin/ticker).
"""
from __future__ import annotations

import json
from datetime import date, timedelta

import httpx
import pytest

from mf import portfolio as pf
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


def patch_httpx(monkeypatch, routes: dict):
    """Patch httpx.get to serve *routes* (keyed by scheme_code)."""
    calls: list[dict] = []

    def fake_get(url, params=None, headers=None, timeout=None):
        code = (params or {}).get("scheme_code")
        calls.append({"url": url, "params": params, "headers": headers})
        payload = routes.get(code)
        if payload is None:
            return FakeResponse({"detail": "not found"}, status_code=404)
        return FakeResponse(payload)

    monkeypatch.setattr(httpx, "get", fake_get)
    return calls


AGG_HYBRID_PAYLOAD = {
    "scheme_code": "AGG1",
    "as_of_date": "2026-05-31",
    "asset_allocation": {"equity_pct": 70.0, "debt_pct": 28.0, "cash_pct": 2.0},
    "holdings": [
        {"stock_name": "HDFC Bank", "ticker": "HDFCBANK", "isin": "INE040A01034", "weight_pct": 8.5},
        {"stock_name": "HDFC Top 100 Fund", "ticker": "HDFCTOP100", "isin": "INE040A01035",
         "weight_pct": 40.0, "market_cap": "Large Cap"},
        {"stock_name": "Some Debt Fund", "ticker": "SDPF", "isin": "INE040A01036",
         "weight_pct": 21.5, "sector": "Debt"},
    ],
}

DEBT_FUND_PAYLOAD = {
    "scheme_code": "D1",
    "as_of_date": "2026-05-31",
    "asset_allocation": {"equity_pct": 0.0, "debt_pct": 100.0, "cash_pct": 0.0},
    "holdings": [
        {"stock_name": "HDFC Debt Fund", "ticker": "HDFCDD", "isin": "INE040A01040",
         "weight_pct": 100.0, "sector": "Debt"},
    ],
}

CONTRA_PAYLOAD = {
    "scheme_code": "C1",
    "as_of_date": "2026-05-31",
    "asset_allocation": {"equity_pct": 100.0, "debt_pct": 0.0, "cash_pct": 0.0},
    "holdings": [
        {"stock_name": "Tata Motors", "ticker": "TATAMOT", "isin": "INE100", "weight_pct": 50.0},
        {"stock_name": "Larsen & Toubro", "ticker": "LT", "isin": "INE101", "weight_pct": 30.0},
        {"stock_name": "Contra Small Cap Stock", "ticker": "SMLSML", "isin": "INE102", "weight_pct": 20.0},
    ],
}

CONTRA_LOOKUP = {"INE100": "Large Cap", "INE101": "Mid Cap", "INE102": "Small Cap"}

MID_CAP_PAYLOAD = {
    "scheme_code": "M1",
    "as_of_date": "2026-05-31",
    "asset_allocation": {"equity_pct": 100.0, "debt_pct": 0.0, "cash_pct": 0.0},
    "holdings": [
        {"stock_name": "Mid Cap Stock A", "ticker": "MCA", "isin": "INE200", "weight_pct": 60.0},
        {"stock_name": "Mid Cap Stock B", "ticker": "MCB", "isin": "INE201", "weight_pct": 40.0},
    ],
}

MID_CAP_LOOKUP = {"INE200": "Mid Cap", "INE201": "Mid Cap"}


@pytest.fixture(autouse=True)
def _reset_market_cap_lookup():
    yield
    lt.set_market_cap_lookup(None)


# ---------------------------------------------------------------------------
# Provider configuration / unconfigured behaviour
# ---------------------------------------------------------------------------

def test_unconfigured_provider_is_noop():
    p = pf.MFForecastHoldingsProvider()
    assert not p.is_configured
    assert pf.fetch_api_holdings(["X"]) == {}
    assert pf.refresh_scheme_holdings_from_api(["X"]) == {"api": 0, "requested": 1}


def test_provider_reads_env(monkeypatch):
    monkeypatch.setenv("MFFORECAST_API_KEY", "env-key")
    monkeypatch.setenv("MFFORECAST_API_URL", "https://example.test/api")
    p = pf.MFForecastHoldingsProvider()
    assert p.is_configured
    assert p.base_url == "https://example.test/api"
    p2 = pf.MFForecastHoldingsProvider(api_key="k", base_url="https://x.test")
    assert p2.base_url == "https://x.test"


# ---------------------------------------------------------------------------
# Payload normalization
# ---------------------------------------------------------------------------

def test_normalize_payload_aggressive_hybrid():
    rec = pf.normalize_api_holdings_payload("AGG1", AGG_HYBRID_PAYLOAD)
    assert rec is not None
    assert rec["scheme_code"] == "AGG1"
    assert rec["source"] == "api_holdings"
    assert rec["as_of_date"] == "2026-05-31"
    a = rec["allocation"]
    # API asset_allocation is authoritative: ~70/28/2 (debt sleeve kept).
    assert a["equity_pct"] == 70.0
    assert a["debt_pct"] == 28.0
    assert a["cash_other_pct"] == 2.0
    assert len(rec["constituents"]) == 3
    h0 = rec["constituents"][0]
    assert h0["stock_isin"] == "INE040A01034"
    assert h0["ticker"] == "HDFCBANK"
    assert h0["weight_pct"] == 8.5


def test_normalize_payload_debt_fund_is_100_debt():
    rec = pf.normalize_api_holdings_payload("D1", DEBT_FUND_PAYLOAD)
    assert rec is not None
    a = rec["allocation"]
    assert a["equity_pct"] == 0.0
    assert a["debt_pct"] == 100.0
    assert a["cash_other_pct"] == 0.0
    assert all(v == 0.0 for v in a["market_cap"].values())


def test_normalize_payload_none_for_empty():
    assert pf.normalize_api_holdings_payload("X", {"scheme_code": "X"}) is None


# ---------------------------------------------------------------------------
# Market-cap lookup resolution (isin / ticker) for API holdings
# ---------------------------------------------------------------------------

def test_contra_market_cap_via_lookup():
    lt.set_market_cap_lookup(CONTRA_LOOKUP)
    rec = pf.normalize_api_holdings_payload("C1", CONTRA_PAYLOAD)
    assert rec is not None
    mc = rec["allocation"]["market_cap"]
    assert mc["Large Cap"] == 50.0
    assert mc["Mid Cap"] == 30.0
    assert mc["Small Cap"] == 20.0
    assert rec["allocation"]["equity_pct"] == 100.0


def test_mid_cap_via_lookup():
    lt.set_market_cap_lookup(MID_CAP_LOOKUP)
    rec = pf.normalize_api_holdings_payload("M1", MID_CAP_PAYLOAD)
    assert rec is not None
    mc = rec["allocation"]["market_cap"]
    assert mc["Large Cap"] == 0.0
    assert mc["Mid Cap"] == 100.0
    assert mc["Small Cap"] == 0.0


def test_holding_market_cap_bucket_lookup_by_isin_and_ticker():
    lt.set_market_cap_lookup(CONTRA_LOOKUP)
    assert lt.holding_market_cap_bucket({"stock_isin": "INE100"}) == "Large Cap"
    assert lt.holding_market_cap_bucket({"ticker": "INE101"}) == "Mid Cap"
    assert lt.holding_market_cap_bucket({"stock_name": "Tata Motors"}) is None


# ---------------------------------------------------------------------------
# Provider fetch with mocked httpx
# ---------------------------------------------------------------------------

def test_provider_fetch_mocked(monkeypatch):
    routes = {"AGG1": AGG_HYBRID_PAYLOAD, "D1": DEBT_FUND_PAYLOAD}
    calls = patch_httpx(monkeypatch, routes)
    provider = pf.MFForecastHoldingsProvider(api_key="test-key")
    assert provider.is_configured
    rec = provider.fetch("AGG1")
    assert rec is not None
    assert rec["scheme_code"] == "AGG1"
    assert rec["source"] == "api_holdings"
    assert len(calls) == 1
    assert calls[0]["params"] == {"scheme_code": "AGG1"}
    assert calls[0]["headers"]["Authorization"] == "Bearer test-key"
    # Missing scheme -> provider returns None (404 swallowed).
    assert provider.fetch("MISSING") is None


# ---------------------------------------------------------------------------
# Persistence into the SchemeAllocationCache
# ---------------------------------------------------------------------------

def test_refresh_scheme_holdings_from_api_persists(tmp_path, monkeypatch):
    lt.set_market_cap_lookup(CONTRA_LOOKUP)
    routes = {"AGG1": AGG_HYBRID_PAYLOAD, "D1": DEBT_FUND_PAYLOAD, "C1": CONTRA_PAYLOAD}
    patch_httpx(monkeypatch, routes)
    provider = pf.MFForecastHoldingsProvider(api_key="k")
    cache = lt.SchemeAllocationCache(db_path=str(tmp_path / "lt.sqlite3"))
    res = pf.refresh_scheme_holdings_from_api(["AGG1", "D1", "C1"], cache=cache, provider=provider)
    assert res == {"api": 3, "requested": 3}
    loaded = cache.load_scheme("AGG1")
    assert loaded is not None
    assert loaded["source"] == lt.SOURCE_API
    assert loaded["allocation"]["equity_pct"] == 70.0
    assert loaded["allocation"]["debt_pct"] == 28.0
    assert loaded["allocation"]["cash_other_pct"] == 2.0
    debt = cache.load_scheme("D1")
    assert debt is not None
    assert debt["source"] == lt.SOURCE_API
    assert debt["allocation"]["debt_pct"] == 100.0
    contra = cache.load_scheme("C1")
    assert contra is not None
    assert contra["allocation"]["market_cap"]["Large Cap"] == 50.0
    assert contra["allocation"]["market_cap"]["Mid Cap"] == 30.0
    assert contra["allocation"]["market_cap"]["Small Cap"] == 20.0


def test_fetch_api_holdings_requires_configured_provider():
    assert pf.fetch_api_holdings(["AGG1"]) == {}


# ---------------------------------------------------------------------------
# Fallback priority: api_holdings > amfi_file > category_estimate
# ---------------------------------------------------------------------------

def test_cache_prefers_api_source_over_amfi(tmp_path):
    cache = lt.SchemeAllocationCache(db_path=str(tmp_path / "lt.sqlite3"))
    amfi_rec = {
        "scheme_code": "S1",
        "as_of_date": "2026-01-31",
        "allocation": {
            "equity_pct": 50.0, "debt_pct": 50.0, "cash_other_pct": 0.0,
            "market_cap": {"Large Cap": 50.0, "Mid Cap": 0.0, "Small Cap": 0.0, "International": 0.0},
        },
        "constituents": [
            {"stock_isin": "I1", "stock_name": "A", "weight_pct": 50.0, "market_cap": "Large Cap"},
            {"stock_isin": "I2", "stock_name": "B", "weight_pct": 50.0, "market_cap": "Debt"},
        ],
        "source": "amfi_file",
    }
    api_rec = {
        "scheme_code": "S1",
        "as_of_date": "2026-02-28",
        "allocation": {
            "equity_pct": 100.0, "debt_pct": 0.0, "cash_other_pct": 0.0,
            "market_cap": {"Large Cap": 100.0, "Mid Cap": 0.0, "Small Cap": 0.0, "International": 0.0},
        },
        "constituents": [
            {"stock_isin": "I9", "stock_name": "Z", "weight_pct": 100.0, "market_cap": "Large Cap"},
        ],
        "source": lt.SOURCE_API,
    }
    cache.save_scheme("S1", amfi_rec)
    cache.save_scheme("S1", api_rec)
    loaded = cache.load_scheme("S1")
    assert loaded is not None
    assert loaded["source"] == lt.SOURCE_API
    assert loaded["as_of_date"] == "2026-02-28"
    assert loaded["allocation"]["equity_pct"] == 100.0


def test_fetch_scheme_allocations_reads_cached_api(tmp_path):
    cache = lt.SchemeAllocationCache(db_path=str(tmp_path / "lt.sqlite3"))
    rec = {
        "scheme_code": "S1",
        "as_of_date": FRESH_DATE,
        "allocation": {
            "equity_pct": 70.0, "debt_pct": 30.0, "cash_other_pct": 0.0,
            "market_cap": {"Large Cap": 50.0, "Mid Cap": 30.0, "Small Cap": 20.0, "International": 0.0},
        },
        "constituents": [],
        "source": lt.SOURCE_API,
    }
    cache.save_scheme("S1", rec)
    out = lt.fetch_scheme_allocations(["S1"], cache=cache)
    assert out["S1"] is not None
    assert out["S1"]["source"] == lt.SOURCE_API
    assert out["S1"]["allocation"]["debt_pct"] == 30.0


