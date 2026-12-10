"""Tests for KFintech ISIN -> AMFI scheme-code resolution and NAV backfill.

Covers:
  * resolve_kfintech_amfi replacing scheme_code with a resolved 6-digit AMFI code
  * MFDataService.resolve_amfi_code via the local amfi_code_map table
  * build_mf_context falling back to the last-transaction NAV so an active
    KFintech scheme still gets a non-zero Market Value when its cache is stale
  * personal_performance_summary counting a live (open-units) scheme toward the
    pooled Total / Portfolio trailing XIRR
  * MFDataService.backfill_nav_for_schemes populating mf_nav_cache offline-safe
"""
from __future__ import annotations

import sqlite3
from datetime import date

from mf.data import MFDataService, _lookup_amfi_code_map
from mf.importers import resolve_kfintech_amfi
from mf.service import build_mf_context
from src.mf import personal_performance as pp_perf

BUY_SIDES = pp_perf.BUY_SIDES
SELL_SIDES = pp_perf.SELL_SIDES
DIVIDEND_SIDES = pp_perf.DIVIDEND_SIDES


def _tx(code, isin, name, side, amount, units, nav, d):
    return {
        "scheme_code": code,
        "isin": isin,
        "scheme_name": name,
        "side": side,
        "amount": amount,
        "units": units,
        "nav": nav,
        "trade_date": d,
    }


def test_resolve_kfintech_amfi_replaces_code():
    rows = [
        _tx("P8017", "INF109K01234", "ICICI Prudential Bluechip Fund", "PURCHASE",
            4000.0, 79.505, 50.31, "24-Aug-2012"),
    ]
    out = resolve_kfintech_amfi(
        rows,
        resolve_fn=lambda isin, name: "120251" if isin else None,
    )
    assert len(out) == 1
    assert out[0]["scheme_code"] == "120251"      # resolved to AMFI code
    assert out[0]["_resolved_from"] == "P8017"    # original preserved
    assert out[0]["isin"] == "INF109K01234"


def test_resolve_kfintech_amfi_no_resolver_keeps_code():
    rows = [_tx("SCDP", "INF903J01454", "Sundaram Small Cap Fund", "PURCHASE",
                3000.0, 226.021, 13.2731, "27-DEC-2010")]
    out = resolve_kfintech_amfi(rows, resolve_fn=None)
    assert out[0]["scheme_code"] == "SCDP"
    assert "_resolved_from" not in out[0]


def test_lookup_amfi_code_map_by_scheme_name(tmp_path, monkeypatch):
    db = tmp_path / "mf_lookthrough.sqlite3"
    con = sqlite3.connect(str(db))
    con.execute(
        "CREATE TABLE amfi_code_map (code TEXT, amfi_code TEXT PRIMARY KEY, "
        "scheme_name TEXT, cached_at TEXT)"
    )
    con.execute(
        "INSERT INTO amfi_code_map VALUES ('P8017', '120251', 'ICICI Prudential "
        "Bluechip Fund - Growth', '2026-01-01')"
    )
    con.execute(
        "INSERT INTO amfi_code_map VALUES ('SCDP', '149219', 'Sundaram Small Cap "
        "Fund - Growth', '2026-01-01')"
    )
    con.commit()
    con.close()
    monkeypatch.setattr("mf.data._AMFI_CODE_MAP_DB", str(db))

    assert _lookup_amfi_code_map(None, "ICICI Prudential Bluechip Fund - Growth") == "120251"
    # case-insensitive contains match
    assert _lookup_amfi_code_map(None, "sundaram small cap") == "149219"
    # exact code match via isin==code path
    assert _lookup_amfi_code_map("P8017", None) == "120251"
    # unresolvable -> None


def test_resolve_amfi_code_service_prefers_local_map(tmp_path, monkeypatch):
    db = tmp_path / "mf_lookthrough.sqlite3"
    con = sqlite3.connect(str(db))
    con.execute(
        "CREATE TABLE amfi_code_map (code TEXT, amfi_code TEXT PRIMARY KEY, "
        "scheme_name TEXT, cached_at TEXT)"
    )
    con.execute(
        "INSERT INTO amfi_code_map VALUES ('P8017', '120251', 'ICICI Prudential "
        "Bluechip Fund', '2026-01-01')"
    )
    con.commit()
    con.close()
    monkeypatch.setattr("mf.data._AMFI_CODE_MAP_DB", str(db))

    svc = MFDataService(provider="mfapi")
    # Network search is monkeypatched to fail; local map must still resolve.
    monkeypatch.setattr(svc, "_search_scheme_by_isin", lambda isin: None)
    assert svc.resolve_amfi_code("INF109K01234", "ICICI Prudential Bluechip Fund") == "120251"
    assert svc.resolve_amfi_code(None, "ICICI Prudential Bluechip Fund") == "120251"
    assert svc.resolve_amfi_code("INF0000000000", "Unknown Fund") is None


def test_backfill_nav_for_schemes_populates_cache(tmp_path, monkeypatch):
    analytics_db = tmp_path / "mf_analytics.sqlite3"
    from sqlalchemy.orm import sessionmaker

    import models.mf_analytics as man
    engine = man.get_mf_analytics_engine(f"sqlite:///{analytics_db}")
    session = sessionmaker(bind=engine)()

    svc = MFDataService(provider="mfapi", session=session)
    fetched = []

    class FakeProvider:
        name = "mfapi"

        def get_nav_history(self, scheme_code):
            fetched.append(scheme_code)
            return [("2026-01-01", 10.0), ("2026-06-01", 12.5)]

        def get_scheme_details(self, scheme_code):
            return {}

    svc._provider = FakeProvider()

    # Nothing cached yet -> backfill fetches and stores.
    out = svc.backfill_nav_for_schemes(["120251"])
    assert out == {"120251": 12.5}
    assert fetched == ["120251"]
    assert svc.cached_nav_history("120251") == [("2026-01-01", 10.0), ("2026-06-01", 12.5)]

    # Already cached -> backfill is a no-op.
    fetched.clear()
    out2 = svc.backfill_nav_for_schemes(["120251"])
    assert out2 == {}
    assert fetched == []


def test_build_mf_context_nav_fallback_gives_nonzero_market_value():
    """Active KFintech scheme with stale cache falls back to last tx NAV."""
    txs = [
        _tx("P8017", "INF109K01234", "ICICI Prudential Bluechip Fund", "PURCHASE",
            4000.0, 79.505, 50.31, "24-Aug-2012"),
        _tx("P8017", "INF109K01234", "ICICI Prudential Bluechip Fund", "PURCHASE",
            5000.0, 99.380, 50.31, "01-Jan-2013"),
    ]
    ctx = build_mf_context(txs, {})
    assert ctx["scheme_rows"]
    rows = {r["scheme_code"]: r for r in ctx["scheme_rows"]}
    assert "P8017" in rows
    r = rows["P8017"]
    assert r["units"] == 178.885
    assert r["nav"] == 50.31                 # fallback NAV from last tx
    assert r["nav_status"] == "fallback"
    assert r["current_value"] > 0             # non-zero Market Value
    assert r["current_value"] == round(178.885 * 50.31, 2)


def test_personal_performance_portfolio_includes_live_scheme():
    """A scheme with open units and a NAV series counts toward pooled XIRR."""
    base = date(2020, 1, 1)
    series = [
        (base, 10.0),
        (date(2021, 1, 1), 12.0),
        (date(2022, 1, 1), 15.0),
        (date(2023, 1, 1), 18.0),
    ]
    txs = [
        _tx("P8017", "INF109K01234", "ICICI Prudential Bluechip Fund", "PURCHASE",
            4000.0, 400.0, 10.0, "2020-01-01"),
    ]
    summary = pp_perf.personal_performance_summary(
        txs, {"P8017": series})
    assert "P8017" in summary["schemes"]
    sch = summary["schemes"]["P8017"]
    assert sch["since_inception_xirr"] is not None
    port = summary["portfolio"]
    assert port["trailing_xirr"] is not None
    # 3Y / 5Y trailing present (window >= 365 days from first purchase)
    assert port["trailing_xirr"]["3y"] is not None

    assert _lookup_amfi_code_map("INF0000000000", "Unknown Fund X") is None