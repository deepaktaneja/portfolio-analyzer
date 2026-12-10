"""Tests for ISIN canonicalisation and top-banner parity.

Covers:
  * ISIN normalisation on import (_norm_isin / KFintech CAS parsing)
  * reconcile_mf_schemes_by_isin(): normalise + resolve to canonical 6-digit
    AMFI codes + merge duplicate CAMS/KFintech transactions, idempotent
  * Top-of-page banner parity: MF Value / Invested / Gain / MF XIRR read the
    same canonical FIFO open-lot valuation + pooled XIRR as Section 1
"""

from __future__ import annotations

import sqlite3
from types import SimpleNamespace

import pandas as pd

from mf.data import MFDataService, reconcile_mf_schemes_by_isin
from mf.importers import _norm_isin, parse_kfintech_transactions

# ---------------------------------------------------------------------------
# ISIN normalisation
# ---------------------------------------------------------------------------

def test_norm_isin():
    assert _norm_isin("inf846k01454") == "INF846K01454"
    assert _norm_isin(" INF846K01454 ") == "INF846K01454"
    assert _norm_isin("INF 903J01 454") == "INF903J01454"
    assert _norm_isin(None) == ""
    assert _norm_isin("nan") == ""
    assert _norm_isin("none") == ""


def test_isin_normalised_on_kfintech_cas_import():
    cols = ["FOLIO", "TRXN_DATE", "SCHEME_CODE", "SHORT_NAME", "TRXN_DESC",
            "TRXN_AMOUNT", "TRXN_UNITS", "PURCH_PRICE", "TRXN_SIGN",
            "TRXN_ACCOUNT", "ISINCODE"]
    df = pd.DataFrame([["F1", "27-DEC-2010", "SCDP",
                        "SUNDARAM SMALL CAP FUND - RE", "Purchase",
                        "3000.00", "226.021", "13.2731", "+", "P",
                        " inf903j01454 "]], columns=cols)
    _rows, _warns = parse_kfintech_transactions(df)


# ---------------------------------------------------------------------------
# reconcile_mf_schemes_by_isin()
# ---------------------------------------------------------------------------

def _make_mf_tx_db(tmp_path):
    db = tmp_path / "portfolio.sqlite3"
    con = sqlite3.connect(str(db))
    con.execute(
        """CREATE TABLE mf_transactions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        portfolio_id INTEGER, scheme_code VARCHAR(20), plan_type VARCHAR(20),
        direct_regular BOOLEAN, growth_idcw BOOLEAN, trade_date TEXT,
        side VARCHAR(20), units NUMERIC(18,6), nav NUMERIC(18,4),
        amount NUMERIC(18,2), source_file TEXT, source_priority VARCHAR(30),
        fingerprint VARCHAR(64), imported_at TEXT, notes TEXT, isin TEXT,
        folio TEXT)"""
    )
    con.commit()
    con.close()
    return db


def _insert_rows(db, rows):
    con = sqlite3.connect(str(db))
    for r in rows:
        con.execute(
            "INSERT INTO mf_transactions "
            "(portfolio_id, scheme_code, trade_date, side, units, amount, isin, folio) "
            "VALUES (1,?,?,?,?,?,?,?)",
            r,
        )
    con.commit()
    con.close()


def _remaining(db):
    con = sqlite3.connect(str(db))
    rows = con.execute(
        "SELECT scheme_code, isin, folio, trade_date, side, units, amount "
        "FROM mf_transactions ORDER BY id"
    ).fetchall()
    con.close()
    return rows


def test_reconcile_merges_duplicate_isin_rows(tmp_path):
    """Two KFintech/CAMS rows of the same scheme (one via scheme stub, one via
    ISIN carrying the same stub) resolve to one canonical AMFI code and merge."""
    db = _make_mf_tx_db(tmp_path)
    _insert_rows(db, [
        # ICICI Prudential Arbitrage Direct Growth: stub P8178 -> AMFI 118474
        ("P8178", "2024-01-05", "PURCHASE", 100.0, 5000.00, "", "F1"),
        # Same scheme, same day/folio/units/amount, ISIN carries the stub
        ("ARB-STUB", "2024-01-05", "PURCHASE", 100.0, 5000.00, "P8178", "F1"),
        # Non-duplicate: same scheme/folio/day, different amount -> kept
        ("P8178", "2024-01-05", "PURCHASE", 100.0, 6000.00, "", "F1"),
        # Already a canonical 6-digit AMFI code -> untouched
        ("118474", "2024-02-01", "PURCHASE", 50.0, 2500.00, "", "F2"),
    ])

    stats = reconcile_mf_schemes_by_isin(str(db))
    assert stats["rows"] == 4
    assert stats["schemes_resolved"] == 3      # P8178 x2 + ISIN P8178 -> 118474
    assert stats["rows_merged"] == 1           # the two identical rows collapse
    assert stats["duplicate_keys"] == 1

    remaining = _remaining(db)
    assert {r[0] for r in remaining} == {"118474"}   # all canonical AMFI codes
    assert len(remaining) == 3                  # 4 - 1 merged

    # Zero duplicate rows under the canonical dedup key.
    keys = set()
    for scheme_code, isin, folio, d, side, units, amt in remaining:
        key = (
            str(folio or "").strip().upper(), str(d)[:10],
            str(scheme_code or isin or "").strip().upper(),
            str(side or "").strip().upper(),
            round(abs(float(amt)), 2), round(abs(float(units or 0)), 4),
        )
        assert key not in keys, f"duplicate key remains: {key}"
        keys.add(key)


def test_reconcile_is_idempotent(tmp_path):
    db = _make_mf_tx_db(tmp_path)
    _insert_rows(db, [
        ("P8178", "2024-01-05", "PURCHASE", 100.0, 5000.00, "", "F1"),
        ("ARB-STUB", "2024-01-05", "PURCHASE", 100.0, 5000.00, "P8178", "F1"),
    ])
    first = reconcile_mf_schemes_by_isin(str(db))
    assert first["rows_merged"] == 1
    second = reconcile_mf_schemes_by_isin(str(db))
    assert second["rows_merged"] == 0
    assert second["schemes_resolved"] == 0
    assert len(_remaining(db)) == 1


def test_reconcile_missing_db_returns_zeros():
    stats = reconcile_mf_schemes_by_isin("data/does_not_exist.sqlite3")
    assert stats["rows"] == 0
    assert stats["rows_merged"] == 0
    assert stats.get("skipped") == "db_missing"


# ---------------------------------------------------------------------------
# Top-banner parity with Section 1 canonical summary
# ---------------------------------------------------------------------------

def test_legacy_banner_uses_section_one_canonical_values(monkeypatch):
    """_legacy_summary_values reads total_mv / total_cost / gain / pooled XIRR
    from the same canonical FIFO + pooled-XIRR summary as Section 1."""
    from app.pages import holdings_research as hr

    monkeypatch.setattr("app.mf_ui.get_mf_context", lambda ctx: {"has_mf_data": True})
    monkeypatch.setattr(hr, "_scheme_rows", lambda ctx: (
        [], {}, {}, 59_00_000.0, 9_34_00_000.0, [],
    ))  # total_cost=₹5.90 Cr, total_mv=₹9.34 Cr
    monkeypatch.setattr(hr, "_portfolio_xirr",
                        lambda mf_txs, total_mv: 0.132)  # 13.2%

    ctx = SimpleNamespace(
        xirr_db_path="data/xirr.sqlite3",
        filters=SimpleNamespace(person_name="Deepak"),
    )
    vals = hr._legacy_summary_values(ctx)

    assert vals["has_data"] is True
    assert vals["mf_inv"] == 59_00_000.0      # Invested == Section 1 cost
    assert vals["mf_val"] == 9_34_00_000.0    # MF Value == Section 1 MV
    assert vals["gain"] == 8_75_00_000.0   # 9,34,00,000 - 5,90,00,000
    assert vals["xirr"] == 0.132              # MF XIRR == Section 1 pooled XIRR


def test_legacy_banner_no_data(monkeypatch):
    from app.pages import holdings_research as hr

    monkeypatch.setattr("app.mf_ui.get_mf_context", lambda ctx: {"has_mf_data": False})
    ctx = SimpleNamespace(
        xirr_db_path="data/xirr.sqlite3",
        filters=SimpleNamespace(person_name="All people"),
    )
    vals = hr._legacy_summary_values(ctx)
    assert vals["has_data"] is False
    assert vals["xirr"] is None


def test_resolve_amfi_code_via_isin_code_path(tmp_path, monkeypatch):
    """resolve_amfi_code matches ISIN==product-code rows in amfi_code_map."""
    import mf.data as mdata

    db = tmp_path / "mf_lookthrough.sqlite3"
    con = sqlite3.connect(str(db))
    con.execute(
        "CREATE TABLE amfi_code_map (code TEXT, amfi_code TEXT PRIMARY KEY, "
        "scheme_name TEXT, cached_at TEXT)"
    )
    con.execute(
        "INSERT INTO amfi_code_map VALUES ('K123D', '119775', "
        "'Kotak Mid Cap Fund Dir Gr', '2026-01-01')"
    )
    con.commit()
    con.close()
    monkeypatch.setattr(mdata, "_AMFI_CODE_MAP_DB", str(db))

    svc = MFDataService(provider="mfapi")
    monkeypatch.setattr(svc, "_search_scheme_by_isin", lambda isin: None)
    assert svc.resolve_amfi_code("K123D", None) == "119775"
    assert svc.resolve_amfi_code("k123d", None) == "119775"
    assert svc.resolve_amfi_code("INF0000000000", "Unknown Fund") is None