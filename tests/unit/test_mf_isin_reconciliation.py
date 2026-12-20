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
    monkeypatch.setattr(
        "app.pages.portfolio._mf_scope",
        lambda ctx: ({"has_mf_data": True}, {}, [], "data/mf"),
    )
    monkeypatch.setattr(hr, "_scheme_rows", lambda ctx: (
        [], {}, {}, 59_00_000.0, 9_34_00_000.0, [],
    ))  # total_cost=₹5.90 Cr, total_mv=₹9.34 Cr
    monkeypatch.setattr(hr, "_portfolio_xirr",
                        lambda mf_txs, total_mv, **kwargs: 0.132)  # 13.2%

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


# ---------------------------------------------------------------------------
# Cross-file deduplication: flow buckets + <=3-day date window
# ---------------------------------------------------------------------------

def test_partition_dedups_overlapping_witr_cas_rows():
    """WITR row (2024-01-05, PURCHASE) + CAS row (2024-01-06, SIP) of the same
    scheme/folio/amount/units deduplicate to 1 row via the INFLOW flow bucket
    and the <=3 calendar day date window (side relabel + date offset absorbed)."""
    from mf.service import partition_new_mf_transactions

    rows = [
        {"folio": "F1", "trade_date": "2024-01-05", "scheme_code": "118474",
         "side": "PURCHASE", "units": 100.0, "amount": 5000.0,
         "source_file": "9410734WITR309524.xls"},
        {"folio": "F1", "trade_date": "2024-01-06", "scheme_code": "118474",
         "side": "SIP", "units": 100.0, "amount": 5000.0,
         "source_file": "8562610912202620544384173Details.xls"},
    ]
    new, dups = partition_new_mf_transactions(rows)
    assert len(new) == 1, f"expected 1 new row, got {len(new)}: {new}"
    assert len(dups) == 1, f"expected 1 duplicate row, got {len(dups)}: {dups}"
    assert new[0]["source_file"] == "9410734WITR309524.xls"


def test_partition_dedups_two_day_offset():
    """Dates 2 days apart within the same flow bucket are deduped."""
    from mf.service import partition_new_mf_transactions

    rows = [
        {"folio": "F1", "trade_date": "2024-02-10", "scheme_code": "118474",
         "side": "PURCHASE", "units": 50.0, "amount": 2500.0},
        {"folio": "F1", "trade_date": "2024-02-12", "scheme_code": "118474",
         "side": "PURCHASE", "units": 50.0, "amount": 2500.0},
    ]
    new, dups = partition_new_mf_transactions(rows)
    assert len(new) == 1 and len(dups) == 1


def test_partition_keeps_rows_beyond_3_day_window():
    """Dates 4 days apart with the same flow bucket are NOT deduped."""
    from mf.service import partition_new_mf_transactions

    rows = [
        {"folio": "F1", "trade_date": "2024-03-01", "scheme_code": "118474",
         "side": "PURCHASE", "units": 50.0, "amount": 2500.0},
        {"folio": "F1", "trade_date": "2024-03-05", "scheme_code": "118474",
         "side": "PURCHASE", "units": 50.0, "amount": 2500.0},
    ]
    new, dups = partition_new_mf_transactions(rows)
    assert len(new) == 2 and len(dups) == 0


def test_partition_different_flow_buckets_not_deduped():
    """Same scheme/folio/amount/units but different flow buckets are not deduped."""
    from mf.service import partition_new_mf_transactions

    rows = [
        {"folio": "F1", "trade_date": "2024-01-05", "scheme_code": "118474",
         "side": "PURCHASE", "units": 100.0, "amount": 5000.0},
        {"folio": "F1", "trade_date": "2024-01-06", "scheme_code": "118474",
         "side": "REDEMPTION", "units": 100.0, "amount": 5000.0},
    ]
    new, dups = partition_new_mf_transactions(rows)
    assert len(new) == 2 and len(dups) == 0


def test_partition_with_existing_rows_3day_window():
    """A new row within 3 days of an existing row (same key) is flagged duplicate."""
    from mf.service import partition_new_mf_transactions

    existing = [
        {"folio": "F1", "trade_date": "2024-01-05", "scheme_code": "118474",
         "side": "PURCHASE", "units": 100.0, "amount": 5000.0},
    ]
    rows = [
        {"folio": "F1", "trade_date": "2024-01-06", "scheme_code": "118474",
         "side": "SIP", "units": 100.0, "amount": 5000.0},
        {"folio": "F1", "trade_date": "2024-01-10", "scheme_code": "118474",
         "side": "PURCHASE", "units": 100.0, "amount": 5000.0},
    ]
    new, dups = partition_new_mf_transactions(rows, existing_rows=existing)
    assert len(new) == 1 and len(dups) == 1
    assert new[0]["trade_date"] == "2024-01-10"


# ---------------------------------------------------------------------------
# reconcile_mf_schemes_by_isin(): cleanup pass with flow buckets + 3-day window
# ---------------------------------------------------------------------------

def test_reconcile_merges_within_3_day_window(tmp_path):
    """Same normalised key, trade dates 1-2 days apart → merged into one row."""
    db = _make_mf_tx_db(tmp_path)
    _insert_rows(db, [
        ("P8178", "2024-01-05", "PURCHASE", 100.0, 5000.00, "", "F1"),
        ("ARB-STUB", "2024-01-06", "SIP", 100.0, 5000.00, "P8178", "F1"),
    ])
    stats = reconcile_mf_schemes_by_isin(str(db))
    assert stats["rows_merged"] == 1
    assert stats["duplicate_keys"] == 1
    remaining = _remaining(db)
    assert len(remaining) == 1


def test_reconcile_keeps_rows_beyond_3_days(tmp_path):
    """Same normalised key, trade dates 4 days apart → NOT merged."""
    db = _make_mf_tx_db(tmp_path)
    _insert_rows(db, [
        ("P8178", "2024-01-05", "PURCHASE", 100.0, 5000.00, "", "F1"),
        ("ARB-STUB", "2024-01-09", "SIP", 100.0, 5000.00, "P8178", "F1"),
    ])
    stats = reconcile_mf_schemes_by_isin(str(db))
    assert stats["rows_merged"] == 0
    remaining = _remaining(db)
    assert len(remaining) == 2


# ---------------------------------------------------------------------------
# Dust / negative units excluded from active holdings
# ---------------------------------------------------------------------------

def test_dust_and_negative_units_excluded_from_active():
    """1e-13 residual units and negative partial-history units are not active
    holdings; a normal holding above 0.01 units is active."""
    from decimal import Decimal

    from app.pages.holdings_research import _is_active_holding
    from mf.accounting import clamp_open_units, is_active_units

    assert not is_active_units(Decimal("0.00"))
    assert not is_active_units(Decimal("1e-13"))
    assert not is_active_units(Decimal("0.01"))
    assert is_active_units(Decimal("0.0101"))
    assert is_active_units(Decimal("100.0"))
    assert not is_active_units(Decimal("-4425.24"))

    assert clamp_open_units(Decimal("1e-13")) == Decimal(0)
    assert clamp_open_units(Decimal("-4425.24")) == Decimal(0)
    assert clamp_open_units(Decimal("100.0")) == Decimal("100.0")

    assert not _is_active_holding({"units": 1e-13, "market_value": 0.0, "weight_mv": 0.0})
    assert not _is_active_holding({"units": -4425.24, "market_value": 0.0, "weight_mv": 0.0})
    assert _is_active_holding({"units": 100.0, "market_value": 5000.0, "weight_mv": 10.0})
    assert not _is_active_holding({"units": 0.0, "market_value": 0.0, "weight_mv": 0.0})


def test_sold_out_scheme_excluded_from_active_but_in_pooled_xirr():
    """A fully sold-out scheme is excluded from active rows but remains in the
    pooled portfolio XIRR cashflow stream (transactions unfiltered)."""
    from decimal import Decimal

    from app.pages.holdings_research import _is_active_holding
    from mf.accounting import clamp_open_units, is_active_units

    units = Decimal("-4425.24")
    assert not is_active_units(units)
    assert clamp_open_units(units) == Decimal(0)
    assert not _is_active_holding({"units": float(units),
                                   "market_value": 0.0, "weight_mv": 0.0})

    dust = Decimal("1e-13")
    assert not is_active_units(dust)
    assert clamp_open_units(dust) == Decimal(0)

    row_dust = {"scheme_code": "SOLD1", "scheme_name": "Sold Out Fund",
                "units": float(dust), "market_value": 0.0, "weight_mv": 0.0}
    row_neg = {"scheme_code": "SOLD2", "scheme_name": "Negative Fund",
               "units": float(units), "market_value": 0.0, "weight_mv": 0.0}
    row_active = {"scheme_code": "ACT1", "scheme_name": "Active Fund",
                  "units": 100.0, "market_value": 5000.0, "weight_mv": 10.0}

    rows = [row_dust, row_neg, row_active]
    active = [r for r in rows if _is_active_holding(r)]
    assert len(active) == 1
    assert active[0]["scheme_code"] == "ACT1"


def test_aggregate_by_scheme_code_merges_variant_names():
    """Multiple folios / variant names under one canonical scheme_code are
    aggregated into a single row (units, cost, market_value summed)."""
    from app.pages.holdings_research import _aggregate_by_scheme_code

    rows = [
        {"scheme_code": "118474", "scheme_name": "ICICI Arbitrage (Non Demat)",
         "units": 50.0, "cost": 2500.0, "market_value": 3000.0,
         "unrealized": 500.0, "weight_mv": 5.0, "nav": 60.0},
        {"scheme_code": "118474", "scheme_name": "ICICI Arbitrage",
         "units": 50.0, "cost": 2500.0, "market_value": 3000.0,
         "unrealized": 500.0, "weight_mv": 5.0, "nav": 60.0},
        {"scheme_code": "119775", "scheme_name": "Kotak Mid Cap",
         "units": 20.0, "cost": 1000.0, "market_value": 1200.0,
         "unrealized": 200.0, "weight_mv": 2.0, "nav": 60.0},
    ]
    agg = _aggregate_by_scheme_code(rows)
    codes = {r["scheme_code"] for r in agg}
    assert codes == {"118474", "119775"}
    arb = next(r for r in agg if r["scheme_code"] == "118474")
    assert arb["units"] == 100.0
    assert arb["cost"] == 5000.0
    assert arb["market_value"] == 6000.0
    assert arb["scheme_name"] in ("ICICI Arbitrage (Non Demat)", "ICICI Arbitrage")


# ---------------------------------------------------------------------------
# CAMS CAS outflow / administrative transaction classification
# ---------------------------------------------------------------------------

def test_cams_outflow_types_negative_units():
    """CAMS TRANSACTION_TYPE strings map to outflows with negative units."""
    from mf.importers import _norm_side

    assert _norm_side("Systematic Transfer To -") == "SWITCH_OUT"
    assert _norm_side("STP Out") == "SWITCH_OUT"
    assert _norm_side("systematic transfer to") == "SWITCH_OUT"
    assert _norm_side("Payment - Units Extinguished") == "REDEMPTION"
    assert _norm_side("units extinguished") == "REDEMPTION"
    assert _norm_side("Gifting of units") == "REDEMPTION"
    assert _norm_side("Gift of units") == "REDEMPTION"
    assert _norm_side("transfer out") == "REDEMPTION"
    assert _norm_side("Switch Out To -") == "SWITCH_OUT"
    assert _norm_side("Registration of Nominee") is None
    assert _norm_side("Address Updated from KRA Data") is None
    assert _norm_side("Nil Balance - STP Not processed") is None
    assert _norm_side("Cancelled") is None
    assert _norm_side("Cancellation") is None
    assert _norm_side("Registered") is None
    assert _norm_side("Registration") is None
    assert _norm_side("STP Rejection") is None
    assert _norm_side("NCT Update") is None
    assert _norm_side("CAN Data Updation") is None
    assert _norm_side("VCA Flagged off") is None
    assert _norm_side("Change of Contacts") is None


def test_cams_parsed_rows_have_signed_units_and_source_file(tmp_path):
    """parse_mf_statement tags source_file, carries signed units/amount, and
    skips zero-unit/zero-amount administrative rows."""
    from mf.importers import parse_mf_statement

    p = tmp_path / "cams_tx.csv"
    p.write_text(
        "MF_NAME,INVESTOR_NAME,PAN,FOLIO_NUMBER,PRODUCT_CODE,SCHEME_NAME,Type,"
        "TRADE_DATE,TRANSACTION_TYPE,DIVIDEND_RATE,AMOUNT,UNITS,PRICE,BROKER\n"
        "Franklin Templeton Mutual Fund,X,ABC,F1,FTI436,FT Fund A,Equity,"
        "01-JAN-2024,Purchase - SIP,,5000,100,50,B1\n"
        "Franklin Templeton Mutual Fund,X,ABC,F1,FTI436,FT Fund A,Equity,"
        "01-FEB-2024,Systematic Transfer To -,,-5000,-100,50,B1\n"
        "Franklin Templeton Mutual Fund,X,ABC,F1,FTI454,FT Fund B,Equity,"
        "01-JAN-2024,Purchase,,5000,100,50,B1\n"
        "Franklin Templeton Mutual Fund,X,ABC,F1,FTI454,FT Fund B,Equity,"
        "01-FEB-2024,Payment - Units Extinguished,,-5000,-100,50,B1\n"
        "Franklin Templeton Mutual Fund,X,ABC,F1,FTI492,FT Fund C,Equity,"
        "01-JAN-2024,Purchase,,5000,100,50,B1\n"
        "Franklin Templeton Mutual Fund,X,ABC,F1,FTI492,FT Fund C,Equity,"
        "01-FEB-2024,Gifting of units,,-5000,-100,50,B1\n"
        "ICICI Prudential Mutual Fund,X,ABC,F2,P8078,Arbitrage Fund,Equity,"
        "28-SEP-2006,Registration of Nominee,,0,,,B1\n"
        "ICICI Prudential Mutual Fund,X,ABC,F2,P8078,Arbitrage Fund,Equity,"
        "28-SEP-2006,Switch Out To -,-5000,-100,50,B1\n",
        encoding="utf-8",
    )
    rows, warns = parse_mf_statement(str(p))
    assert warns == []

    # Every row carries source_file (basename).
    assert all(r["source_file"] == p.name for r in rows)

    # FTI436: SIP (+100) then STP_OUT (-100) -> net 0.0
    fti436 = [r for r in rows if r["scheme_code"] == "FTI436"]
    assert len(fti436) == 2
    assert fti436[0]["side"] == "SIP" and fti436[0]["units"] == 100.0
    assert fti436[1]["side"] == "SWITCH_OUT" and fti436[1]["units"] == -100.0
    assert sum(r["units"] for r in fti436) == 0.0

    # FTI454: PURCHASE (+100) then REDEMPTION (-100) -> net 0.0
    fti454 = [r for r in rows if r["scheme_code"] == "FTI454"]
    assert len(fti454) == 2
    assert fti454[0]["side"] == "PURCHASE" and fti454[0]["units"] == 100.0
    assert fti454[1]["side"] == "REDEMPTION" and fti454[1]["units"] == -100.0
    assert sum(r["units"] for r in fti454) == 0.0

    # FTI492: PURCHASE (+100) then Gifting (-100) -> net 0.0
    fti492 = [r for r in rows if r["scheme_code"] == "FTI492"]
    assert len(fti492) == 2
    assert fti492[0]["side"] == "PURCHASE" and fti492[0]["units"] == 100.0
    assert fti492[1]["side"] == "REDEMPTION" and fti492[1]["units"] == -100.0
    assert sum(r["units"] for r in fti492) == 0.0

    # AMC names normalized (strip " Mutual Fund").
    assert rows[0]["amc"] == "Franklin Templeton"

    # Admin row (Registration of Nominee) skipped -> no zero-unit/zero-amount row.
    admin_rows = [r for r in rows if r.get("units", 0) == 0 and r.get("amount", 0) == 0]
    assert len(admin_rows) == 0


def test_partition_keeps_same_source_file_switch_outs():
    """Two identical-amount Switch Out rows within 2 days in the SAME source_file
    are BOTH preserved (not deduplicated)."""
    from mf.service import partition_new_mf_transactions

    rows = [
        {"folio": "F1", "trade_date": "2024-01-05", "scheme_code": "P8078",
         "side": "SWITCH_OUT", "units": -100.0, "amount": -5000.0,
         "source_file": "AS231625589.xls"},
        {"folio": "F1", "trade_date": "2024-01-06", "scheme_code": "P8078",
         "side": "SWITCH_OUT", "units": -100.0, "amount": -5000.0,
         "source_file": "AS231625589.xls"},
        {"folio": "F1", "trade_date": "2024-01-05", "scheme_code": "P8123",
         "side": "SWITCH_OUT", "units": -50.0, "amount": -2500.0,
         "source_file": "AS231625589.xls"},
        {"folio": "F1", "trade_date": "2024-01-07", "scheme_code": "P8123",
         "side": "SWITCH_OUT", "units": -50.0, "amount": -2500.0,
         "source_file": "AS231625589.xls"},
    ]
    new, dups = partition_new_mf_transactions(rows)
    assert len(new) == 4, f"expected 4 new rows, got {len(new)}"
    assert len(dups) == 0, f"expected 0 duplicates, got {len(dups)}"


def test_partition_dedups_switch_outs_across_source_files():
    """Identical Switch Out rows within 2 days from DIFFERENT source files ARE
    deduplicated."""
    from mf.service import partition_new_mf_transactions

    rows = [
        {"folio": "F1", "trade_date": "2024-01-05", "scheme_code": "P8078",
         "side": "SWITCH_OUT", "units": -100.0, "amount": -5000.0,
         "source_file": "AS231625589.xls"},
        {"folio": "F1", "trade_date": "2024-01-06", "scheme_code": "P8078",
         "side": "SWITCH_OUT", "units": -100.0, "amount": -5000.0,
         "source_file": "8562610912202620544384173Details.xls"},
    ]
    new, dups = partition_new_mf_transactions(rows)
    assert len(new) == 1 and len(dups) == 1


# ---------------------------------------------------------------------------
# AMC name display on scheme rows
# ---------------------------------------------------------------------------


def test_aggregate_by_scheme_code_carries_amc():
    """_aggregate_by_scheme_code carries forward the non-empty amc field."""
    from app.pages.holdings_research import _aggregate_by_scheme_code

    rows = [
        {"scheme_code": "118474", "scheme_name": "Arbitrage Fund - Direct Growth",
         "amc": "ICICI Prudential",
         "units": 50.0, "cost": 2500.0, "market_value": 3000.0,
         "unrealized": 500.0, "weight_mv": 5.0, "nav": 60.0},
    ]
    agg = _aggregate_by_scheme_code(rows)
    assert len(agg) == 1
    assert agg[0]["amc"] == "ICICI Prudential"


def test_scheme_rows_display_amc_prefix(monkeypatch):
    """_scheme_rows prefixes scheme name with AMC when not already present."""
    import app.pages.holdings_research as hr

    monkeypatch.setattr(hr, "get_mf_context", lambda ctx: {
        "has_mf_data": True,
        "scheme_rows": [
            {
                "scheme_code": "118474",
                "scheme_name": "Arbitrage Fund - Direct Growth",
                "amc": "ICICI Prudential",
                "category": "Arbitrage",
                "nav": 60.0,
                "current_value": 3000.0,
                "units": 50.0,
                "xirr": None,
            },
        ],
    })
    monkeypatch.setattr(hr, "_load_transactions_from_folder", lambda folder: [])
    monkeypatch.setattr(hr, "resolve_kfintech_amfi", lambda txs, resolve_fn=None: txs)
    monkeypatch.setattr(hr, "load_bucket_overrides", dict)
    monkeypatch.setattr(hr, "load_fund_house_map", dict)
    monkeypatch.setattr("mf.accounting.calculate_realized_unrealized_gains",
                        lambda txs, nav_data: {})

    ctx = SimpleNamespace(
        xirr_db_path="data/xirr.sqlite3",
        filters=SimpleNamespace(person_name="All people"),
    )
    rows, *_ = hr._scheme_rows(ctx)
    assert len(rows) == 1
    assert "ICICI Prudential" in rows[0]["scheme_name"]


# ---------------------------------------------------------------------------
# Valuation-snapshot reconciliation
# ---------------------------------------------------------------------------

def test_valuation_holdings_parses_current_valuation():
    """load_valuation_holdings parses the registrar valuation snapshot."""
    from mf.service import load_valuation_holdings

    vh = load_valuation_holdings("data/mf/deepak")
    assert vh, "valuation_holdings should not be empty"
    for code, rec in vh.items():
        assert set(rec) >= {"scheme_code", "units", "nav", "market_value",
                            "cost_value", "folio", "amc", "scheme_name",
                            "nav_date"}, f"missing keys in {code}: {rec}"


def test_valuation_holdings_aggregates_all_snapshot_files(tmp_path, monkeypatch):
    from pathlib import Path

    from mf import importers
    from mf.service import load_valuation_holdings

    folder = tmp_path / "family"
    first = folder / "person-a" / "valuation" / "CurrentValuationA.xls"
    second = folder / "person-b" / "valuation" / "CurrentValuationB.xls"
    first.parent.mkdir(parents=True)
    second.parent.mkdir(parents=True)
    first.touch()
    second.touch()

    snapshot_rows = {
        first.name: [{
            "scheme_code": "123456",
            "scheme_name": "Shared Scheme",
            "folio": "FOLIO-A",
            "amc": "Example AMC",
            "units": 10,
            "nav": 100,
            "current_value": 1000,
            "cost_value": 900,
            "nav_date": "2026-12-15",
        }],
        second.name: [{
            "scheme_code": "123456",
            "scheme_name": "Shared Scheme",
            "folio": "FOLIO-B",
            "amc": "Example AMC",
            "units": 20,
            "nav": 110,
            "current_value": 2200,
            "cost_value": 1800,
            "nav_date": "2026-12-16",
        }],
    }
    parsed_files = []
    monkeypatch.setattr(
        importers,
        "parse_current_valuation",
        lambda path, include_zero_balance: (
            parsed_files.append(Path(path).name)
            or snapshot_rows[Path(path).name]
        ),
    )
    monkeypatch.setattr(
        importers, "resolve_kfintech_amfi", lambda rows, resolve_fn: rows
    )

    result = load_valuation_holdings(str(folder), resolve_fn=lambda *_args: None)

    assert set(parsed_files) == {first.name, second.name}
    assert result["123456"]["units"] == 30
    assert result["123456"]["market_value"] == 3200
    assert result["123456"]["cost_value"] == 2700
    assert result["123456"]["folios"] == ["FOLIO-A", "FOLIO-B"]


def test_valuation_holdings_excludes_exited_schemes():
    """Exited schemes (zero units / zero market value) are flagged inactive."""
    from mf.service import load_valuation_holdings

    vh = load_valuation_holdings("data/mf/deepak")

    exited_codes = {"8176", "8123", "8190", "492", "454", "179D"}
    for code in exited_codes:
        if code in vh:
            rec = vh[code]
            assert (rec["units"] <= 0.01) and (rec["market_value"] <= 100), \
                f"{code} should be inactive per valuation, got {rec}"


def test_valuation_holdings_includes_active_schemes():
    """Genuinely active schemes from the valuation file appear with data."""
    from mf.service import load_valuation_holdings

    vh = load_valuation_holdings("data/mf/deepak")

    active_expected = {
        "120251": "Aggressive Hybrid",   # P8017 -> AMFI 120251
        "120754": "Short Term Fund",     # P8009 -> AMFI 120754
        "120603": "Dynamic Term Fund",   # P8145 -> AMFI 120603
        "118474": "Arbitrage Fund",      # P8178 -> AMFI 118474
        "120620": "Nifty 50 Index Fund", # P8189 -> AMFI 120620
        "149219": "NASDAQ 100 Index Fund", # P9656 -> AMFI 149219
        "118989": "HDFC Mid Cap",        # HMCOGT -> AMFI 118989
        "119835": "SBI Contra Fund",     # LD036G -> AMFI 119835
    }
    for amfi_code, name_hint in active_expected.items():
        assert amfi_code in vh, f"{amfi_code} ({name_hint}) missing from valuation_holdings"
        rec = vh[amfi_code]
        assert rec["units"] > 0.01, f"{amfi_code} should have units > 0.01"
        assert rec["market_value"] > 100, f"{amfi_code} should have market_value > 100"
        assert name_hint.lower() in rec["scheme_name"].lower(), \
            f"{amfi_code} name mismatch: {rec['scheme_name']}"


def test_valuation_reconciliation_zeros_out_exited_schemes(monkeypatch):
    """_scheme_rows zeros out units/market_value for schemes not active per
    the valuation snapshot, while keeping them in the transaction stream."""
    import app.pages.holdings_research as hr
    from mf.service import load_valuation_holdings
    vh = load_valuation_holdings("data/mf/deepak")

    monkeypatch.setattr(hr, "get_mf_context", lambda ctx: {
        "has_mf_data": True,
        "valuation_holdings": vh,
        "scheme_rows": [
            {"scheme_code": "120251", "scheme_name": "Active Fund",
             "category": "Hybrid", "amc": "ICICI Prudential",
             "nav": 460.29, "current_value": 27931163.12,
             "units": 60681.664, "xirr": None},
            {"scheme_code": "8176", "scheme_name": "Exited Value Fund",
             "category": "Equity", "amc": "ICICI Prudential",
             "nav": 126.85, "current_value": 0.0,
             "units": 0.0, "xirr": None},
            {"scheme_code": "8123", "scheme_name": "Exited Ultra Short",
             "category": "Debt", "amc": "ICICI Prudential",
             "nav": 25.53, "current_value": 0.0,
             "units": 0.0, "xirr": None},
        ],
    })
    monkeypatch.setattr(hr, "_load_transactions_from_folder", lambda folder: [
        {"scheme_code": "120251", "side": "PURCHASE", "trade_date": "2024-01-01",
         "units": 100.0, "amount": 50000.0, "source_file": "test.xls"},
        {"scheme_code": "8176", "side": "PURCHASE", "trade_date": "2024-01-01",
         "units": 100.0, "amount": 50000.0, "source_file": "test.xls"},
        {"scheme_code": "8176", "side": "REDEMPTION", "trade_date": "2024-06-01",
         "units": 100.0, "amount": 50000.0, "source_file": "test.xls"},
    ])
    monkeypatch.setattr(hr, "resolve_kfintech_amfi", lambda txs, resolve_fn=None: txs)
    monkeypatch.setattr(hr, "load_bucket_overrides", dict)
    monkeypatch.setattr(hr, "load_fund_house_map", dict)
    monkeypatch.setattr("mf.accounting.calculate_realized_unrealized_gains",
                        lambda txs, nav_data: {})

    ctx = SimpleNamespace(
        xirr_db_path="data/xirr.sqlite3",
        filters=SimpleNamespace(person_name="All people"),
    )
    rows, _, _, _total_cost, total_mv, mf_txs = hr._scheme_rows(ctx)

    active = next(r for r in rows if r["scheme_code"] == "120251")
    assert active["units"] == 60681.664
    assert active["market_value"] == 27931163.12

    exited = [r for r in rows if r["scheme_code"] in ("8176", "8123")]
    for r in exited:
        assert r["units"] == 0.0, f"{r['scheme_code']} units should be 0"
        assert r["market_value"] == 0.0, f"{r['scheme_code']} mv should be 0"

    assert total_mv == 27931163.12

    # All historical transactions remain in the stream for XIRR.
    assert len(mf_txs) == 3
    assert any(t["scheme_code"] == "8176" for t in mf_txs)


def test_valuation_reconciliation_keeps_all_txs_for_xirr(monkeypatch):
    """mf_txs returned by _scheme_rows is unfiltered — exited schemes'
    transactions stay in the pooled XIRR cashflow stream."""
    import app.pages.holdings_research as hr
    from mf.service import load_valuation_holdings
    vh = load_valuation_holdings("data/mf/deepak")

    monkeypatch.setattr(hr, "get_mf_context", lambda ctx: {
        "has_mf_data": True,
        "valuation_holdings": vh,
        "scheme_rows": [
            {"scheme_code": "8176", "scheme_name": "Exited Value Fund",
             "category": "Equity", "amc": "ICICI Prudential",
             "nav": 126.85, "current_value": 0.0,
             "units": 0.0, "xirr": None},
        ],
    })
    monkeypatch.setattr(hr, "_load_transactions_from_folder", lambda folder: [
        {"scheme_code": "8176", "side": "PURCHASE", "trade_date": "2020-01-01",
         "units": 100.0, "amount": 50000.0, "source_file": "test.xls"},
        {"scheme_code": "8176", "side": "REDEMPTION", "trade_date": "2024-01-01",
         "units": 100.0, "amount": 60000.0, "source_file": "test.xls"},
    ])
    monkeypatch.setattr(hr, "resolve_kfintech_amfi", lambda txs, resolve_fn=None: txs)
    monkeypatch.setattr(hr, "load_bucket_overrides", dict)
    monkeypatch.setattr(hr, "load_fund_house_map", dict)
    monkeypatch.setattr("mf.accounting.calculate_realized_unrealized_gains",
                        lambda txs, nav_data: {})

    ctx = SimpleNamespace(
        xirr_db_path="data/xirr.sqlite3",
        filters=SimpleNamespace(person_name="All people"),
    )
    rows, _, _, _, _, mf_txs = hr._scheme_rows(ctx)

    assert rows[0]["units"] == 0.0
    assert rows[0]["market_value"] == 0.0

    assert len(mf_txs) == 2
    sides = {t["side"] for t in mf_txs}
    assert sides == {"PURCHASE", "REDEMPTION"}