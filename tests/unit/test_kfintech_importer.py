"""Tests for KFintech Consolidated Account Statement import.

Covers auto-detection (_is_kfintech_cas_df / sheet inspection),
parse_kfintech_transactions mapping (Purchase / Sys. Investment /
Redemption / Switch In-Out / IDCW / NF skip / blank AMC_NAME inference),
folio cleaning, and idempotent re-upload deduplication.
"""
from __future__ import annotations

from pathlib import Path

import pandas as pd

from mf.importers import (
    _is_kfintech_cas,
    _is_kfintech_cas_df,
    _kf_date,
    _kf_folio_str,
    parse_kfintech_transactions,
    parse_mf_statement,
)
from mf.service import partition_new_mf_transactions

REAL_XLS = (
    Path(__file__).resolve().parents[2] / "data" / "mf" / "deepak"
    / "8562610912202620544384173Details.xls"
)

COLUMNS = [
    "EMAILPAN", "AMC_NAME", "FOLIO", "TRXN_DATE", "POSTED_DATE",
    "SCHEME_CODE", "SHORT_NAME", "TRXN_DESC", "TRXN_AMOUNT",
    "TRXN_UNITS", "PURCH_PRICE", "STT_TAX", "TAX", "TOTAL_TAX",
    "TRXN_MODE", "TRXN_SIGN", "TRXN_ACCOUNT", "STAMP_DUTY",
    "TRXN_CHARGE", "ISINCODE",
]


def _row(folio="501761697466", date="27-DEC-2010", scheme="SCDP",
         name="SUNDARAM SMALL CAP FUND - RE", desc="Purchase",
         amount="3000.00", units="226.021", nav="13.2731", amc="",
         sign="+", acct="P", isin="INF903J01454", stt="0.00",
         stamp="0.00", charge="0.00"):
    return [f"user{folio}@example.com", amc, str(folio), date, date,
            scheme, name, desc, amount, units, nav, stt, stt, stt,
            "N", sign, acct, stamp, charge, isin]


def _kf_dataframe(rows):
    return pd.DataFrame(rows, columns=COLUMNS)


def test_kfintech_cas_df_detection():
    header = pd.DataFrame([COLUMNS + ["EXTRA"]], columns=COLUMNS + ["EXTRA"])
    body = pd.DataFrame([_row()], columns=COLUMNS)
    assert _is_kfintech_cas_df(header) is True  # header row contains canonical set
    assert _is_kfintech_cas_df(body) is False   # data row is not a header
    assert _is_kfintech_cas_df(pd.DataFrame({"a": [1], "b": [2]})) is False
    assert _is_kfintech_cas_df(None) is False
    assert _kf_date("27-DEC-2010") == "2010-12-27"
    assert _kf_date("01-02-2020") == "2020-02-01"  # dayfirst fallback
    assert _kf_date(None) is None


def test_kf_folio_str():
    assert _kf_folio_str(501761697466.0) == "501761697466"  # strip trailing .0
    assert _kf_folio_str("0012345") == "0012345"            # keep leading zeros
    assert _kf_folio_str("12345.0") == "12345"
    assert _kf_folio_str(None) == ""
    assert _kf_folio_str(float("nan")) == ""


def test_parse_kfintech_transactions_all_types():
    df = _kf_dataframe([
        _row(desc="Purchase"),
        _row(date="01-APR-2021", scheme="120543", name="UTI NIFTY 50 INDEX FUND",
             desc="Sys. Investment (1/60)", amount="5000.00", units="110.45",
             nav="45.27", amc=""),
        _row(date="05-MAY-2021", scheme="120543", name="UTI NIFTY 50 INDEX FUND",
             desc="Redemption", amount="2000.00", units="44.12", nav="45.33",
             sign="-", acct="R"),
        _row(date="10-JUN-2021", scheme="SW1", name="AXIS FLEXI CAP FUND",
             desc="lateral shift in", sign="+", acct="SI"),
        _row(date="11-JUN-2021", scheme="SW1", name="AXIS FLEXI CAP FUND",
             desc="lateral shift out", sign="-", acct="SO", amount="1500.00"),
        _row(date="12-JUN-2021", desc="IDCW @ Rs.1.00000000 per unit",
             amount="5157.62", units="0.000", nav="0.0000", sign="N", acct="DP"),
        _row(date="13-JUN-2021", desc="***address updated from cvl data***",
             amount="0", units="0", sign="N", acct="NF"),
        _row(date="14-JUN-2021", desc="systematic investment cancellation",
             amount="0", units="0", sign="N", acct=""),
        _row(folio=123456.0, scheme="HDFC1", name="HDFC FLEXI CAP FUND", amc=""),
        _row(scheme="ZZ9", name="Foo Bar Fund", amc=""),
    ])
    rows, warns = parse_kfintech_transactions(df, source_file="kf.xls")
    assert warns == []
    assert [r["side"] for r in rows] == [
        "PURCHASE", "SIP", "REDEMPTION", "SWITCH_IN", "SWITCH_OUT",
        "DIVIDEND", "PURCHASE", "PURCHASE",
    ]

    r = rows[0]
    assert r["folio"] == "501761697466"
    assert r["trade_date"] == "2010-12-27"
    assert r["scheme_code"] == "SCDP"
    assert r["isin"] == "INF903J01454"
    assert r["amc"] == "Sundaram"
    assert r["amount"] == 3000.0 and r["units"] == 226.021 and r["nav"] == 13.2731
    assert r["stt"] == 0.0 and r["stamp_duty"] == 0.0 and r["charges"] == 0.0
    assert r["source_file"] == "kf.xls"

    sip = rows[1]
    assert sip["side"] == "SIP" and sip["amc"] == "UTI"
    assert sip["trade_date"] == "2021-04-01"

    div = rows[5]
    assert div["side"] == "DIVIDEND"
    assert div["units"] == 0.0 and div["amount"] == 5157.62

    assert rows[6]["folio"] == "123456"           # float folio cleaned, leading zeros preserved
    assert rows[6]["amc"] == "HDFC"               # blank AMC_NAME inferred from prefix
    assert rows[7]["amc"] == "Foo"                # unknown prefix title-cased, never None/nan
    assert all(r["amc"] for r in rows)


def test_kfintech_cas_path_detection():
    assert _is_kfintech_cas(str(REAL_XLS)) is True  # sheet named "Consolidated Account Statement"
    assert _is_kfintech_cas(__file__) is False      # python source is not a CAS


def test_parse_kfintech_cas_real_xls_file():
    rows, warns = parse_mf_statement(str(REAL_XLS))
    assert len(rows) > 1000
    assert warns == []
    sides = {r["side"] for r in rows}
    assert {"PURCHASE", "SIP", "REDEMPTION", "SWITCH_IN", "SWITCH_OUT", "DIVIDEND"} <= sides
    assert all(r["folio"] for r in rows)
    assert all(r["trade_date"] for r in rows)
    assert all(r["amc"] for r in rows)
    assert all(r["isin"] for r in rows)


def test_kfintech_cas_xlsx_via_sheet_name(tmp_path):
    """Sheet-name detection + parse through the public path API (.xlsx)."""
    df = _kf_dataframe([_row(), _row(desc="Redemption", sign="-", acct="R")])
    p = tmp_path / "8562610912202620544384173Details.xlsx"
    df.to_excel(p, index=False, sheet_name="Consolidated Account Statement")
    rows, warns = parse_mf_statement(str(p))
    assert warns == []
    assert [r["side"] for r in rows] == ["PURCHASE", "REDEMPTION"]


def test_xls_read_engine_routing(tmp_path, monkeypatch):
    """Genuine .xls -> xlrd; OOXML .xls (KFintech style) -> openpyxl."""
    from mf import importers as m

    calls = []

    def fake_read_excel(path, **kwargs):
        calls.append(dict(kwargs))
        return pd.DataFrame()

    monkeypatch.setattr("pandas.read_excel", fake_read_excel)

    ooxml = tmp_path / "details.xls"
    ooxml.write_bytes(b"PK\x03\x04" + b"\x00" * 60)
    genuine = tmp_path / "genuine.xls"
    genuine.write_bytes(b"\x09\x00\x00\x00not-ooxml")

    m._read_excel(str(ooxml))
    m._read_excel(str(genuine))
    m._read_excel("file.xlsx")

    assert calls[0].get("engine") == "openpyxl"
    assert calls[1].get("engine") == "xlrd"
    assert calls[2].get("engine") is None


def test_kfintech_dedup_idempotent_reupload():
    rows, _ = parse_mf_statement(str(REAL_XLS))
    assert rows
    first, _ = partition_new_mf_transactions(rows, [])
    # The real statement repeats some keys internally; first import keeps unique keys.
    assert 0 < len(first) <= len(rows)
    second, dups = partition_new_mf_transactions(rows, first)
    assert second == []  # re-upload: nothing new
    assert len(dups) == len(rows)  # every row duplicates an imported key


def test_kfintech_overlaps_cams_dedup():
    kf_rows, _ = parse_kfintech_transactions(
        _kf_dataframe([_row(desc="Sys. Investment (2/60)")]), source_file="kf.xls"
    )
    assert len(kf_rows) == 1
    kf_new, _ = partition_new_mf_transactions(kf_rows, [])
    assert len(kf_new) == 1

    # Overlapping CAMS-style row: same folio/date/scheme/units/amount.
    cam_row = {
        "source_file": "cams.csv",
        "folio": kf_rows[0]["folio"],
        "trade_date": kf_rows[0]["trade_date"],
        "scheme_code": kf_rows[0]["scheme_code"],
        "scheme_name": kf_rows[0]["scheme_name"],
        "isin": kf_rows[0]["isin"],
        "side": kf_rows[0]["side"],
        "units": kf_rows[0]["units"],
        "amount": kf_rows[0]["amount"],
    }
    _, dups = partition_new_mf_transactions([cam_row], kf_new)
    assert len(dups) == 1

    # Non-overlapping row is kept.
    distinct = dict(cam_row, units=999.0, amount=12345.0)
    new2, _ = partition_new_mf_transactions([distinct], kf_new)
    assert len(new2) == 1