"""Tests for KFintech Investor Transaction Report (WITR) import.

Covers auto-detection (_is_kfintech_witr_df / sheet inspection),
parse_kfintech_witr_transactions mapping (Purchase / Additional Purchase /
Online New Purchase / Systematic Investment / S T P In-Out / Lateral Shift
In-Out / Sys. Withdrawal / Redemption / Sys. Investment Rejection / IDCW /
Address update & cancellation skips / broker mapping), folio cleaning, and
idempotent re-upload deduplication.
"""
from __future__ import annotations

import pandas as pd

from mf.importers import (
    _is_kfintech_witr,
    _is_kfintech_witr_df,
    _kf_date,
    _kf_folio_str,
    parse_kfintech_witr_transactions,
    parse_mf_statement,
)
from mf.service import partition_new_mf_transactions

WITR_COLS = [
    "FundName", "Investor Name", "Account Number", "Product Code",
    "Scheme Description", "Transaction Date", "Transaction Description",
    "Amount", "Units", "NAV", "SchemeISIN", "Broker Code", "Broker Name",
]


def _row(fund="AXIS MUTUAL FUND", investor="Rahul Dravid",
         acct="9410734WITR309524", prod="P8017",
         scheme="AXIS LONG TERM EQUITY FUND", date="24-Aug-2012",
         desc="Purchase", amt="4000.00", units="79.505", nav="50.31",
         isin="INF846K01454", broker="ARN-1234", bname="XYZ Broker"):
    return [fund, investor, str(acct), prod, scheme, date, desc,
            amt, units, nav, isin, broker, bname]


def _witr_dataframe(rows):
    return pd.DataFrame(rows, columns=WITR_COLS)


def test_witr_df_detection():
    header = pd.DataFrame([WITR_COLS + ["EXTRA"]], columns=WITR_COLS + ["EXTRA"])
    body = pd.DataFrame([_row()], columns=WITR_COLS)
    assert _is_kfintech_witr_df(header) is True  # header row contains canonical set
    assert _is_kfintech_witr_df(body) is False   # data row is not a header
    assert _is_kfintech_witr_df(pd.DataFrame({"a": [1], "b": [2]})) is False
    assert _is_kfintech_witr_df(None) is False


def test_witr_path_detection(tmp_path):
    df = _witr_dataframe([_row()])
    p = tmp_path / "9410734WITR309524.xlsx"
    df.to_excel(p, index=False, sheet_name="Investor Transaction Report")
    assert _is_kfintech_witr(str(p)) is True  # WITR sheet name
    assert _is_kfintech_witr(__file__) is False  # python source is not WITR


def test_kf_helpers():
    assert _kf_date("24-Aug-2012") == "2012-08-24"
    assert _kf_date("01-02-2020") == "2020-02-01"  # dayfirst fallback
    assert _kf_date(None) is None
    assert _kf_folio_str(9410734309524.0) == "9410734309524"  # strip trailing .0
    assert _kf_folio_str("0012345") == "0012345"            # keep leading zeros
    assert _kf_folio_str("9410734WITR309524") == "9410734WITR309524"  # alpha folio kept
    assert _kf_folio_str(None) == ""
    assert _kf_folio_str(float("nan")) == ""


def test_parse_kfintech_witr_all_types():
    df = _witr_dataframe([
        _row(desc="Purchase"),                                                            # PURCHASE
        _row(desc="Additional Purchase", amt="2000.00"),                                  # PURCHASE
        _row(desc="Online New Purchase", amt="5000.00"),                                  # PURCHASE
        _row(date="01-Jan-2013", desc="Systematic Investment (1)", amt="5000.00",
             units="110.45", nav="45.27"),                                                # SIP
        _row(date="02-Jan-2013", desc="Online Systematic Investment(NAV Dt : 02/01/2013)",
             amt="1000.00", units="22.09", nav="45.27"),                                  # SIP
        _row(desc="S T P In", amt="3000.00", units="59.63"),                              # SWITCH_IN
        _row(desc="Online S T P Out", amt="-1500.00", units="-29.81"),                    # SWITCH_OUT
        _row(desc="Lateral Shift In", amt="2500.00", units="49.69"),                      # SWITCH_IN
        _row(desc="Lateral Shift Out", amt="-2500.00", units="-49.69"),                   # SWITCH_OUT
        _row(desc="Online Sys. Withdrawal", amt="-3000.00", units="-59.63"),              # REDEMPTION
        _row(desc="Redemption", amt="-2000.00", units="-39.75"),                          # REDEMPTION
        _row(desc="Sys. Investment Rejection (49/60)", amt="-4000.00", units="-79.505"),  # REDEMPTION reversal
        _row(desc="IDCW @ Rs.1.00000000 per unit", amt="5157.62", units="0.000",
             nav="0.0000"),                                                               # DIVIDEND, zero units
        _row(desc="***Address Updated from CVL Data***", amt="0", units="0"),            # skipped
        _row(desc="Systematic Investment Cancellation", amt="0", units="0"),             # skipped
    ])
    rows, warns = parse_kfintech_witr_transactions(df, source_file="witr.xls")
    assert warns == []
    assert [r["side"] for r in rows] == [
        "PURCHASE", "PURCHASE", "PURCHASE", "SIP", "SIP",
        "SWITCH_IN", "SWITCH_OUT", "SWITCH_IN", "SWITCH_OUT",
        "REDEMPTION", "REDEMPTION", "REDEMPTION", "DIVIDEND",
    ]

    r = rows[0]
    assert r["folio"] == "9410734WITR309524"
    assert r["trade_date"] == "2012-08-24"
    assert r["scheme_code"] == "P8017"
    assert r["scheme_name"] == "AXIS LONG TERM EQUITY FUND"
    assert r["isin"] == "INF846K01454"
    assert r["amc"] == "AXIS MUTUAL FUND"
    assert r["investor_name"] == "Rahul Dravid"
    assert r["broker_code"] == "ARN-1234"
    assert r["broker_name"] == "XYZ Broker"
    assert r["amount"] == 4000.0 and r["units"] == 79.505 and r["nav"] == 50.31
    assert r["source_file"] == "witr.xls"

    sip = rows[3]
    assert sip["side"] == "SIP" and sip["trade_date"] == "2013-01-01"
    assert sip["amount"] == 5000.0 and sip["units"] == 110.45

    rej = rows[11]  # Sys. Investment Rejection (49/60) — reverses a SIP allotment
    assert rej["side"] == "REDEMPTION"
    assert rej["units"] == 79.505 and rej["amount"] == 4000.0  # abs units reduce FIFO lots

    div = rows[12]
    assert div["side"] == "DIVIDEND"
    assert div["units"] == 0.0 and div["amount"] == 5157.62   # cash payout kept

    assert all(r["amc"] for r in rows)
    assert all(r["folio"] for r in rows)


def test_parse_kfintech_witr_real_file_path(tmp_path):
    """Round-trip a WITR file through parse_mf_statement (.xlsx)."""
    df = _witr_dataframe([_row(desc="Purchase"), _row(desc="Redemption", amt="-2000.00", units="-39.75")])
    p = tmp_path / "9410734WITR309524.xlsx"
    df.to_excel(p, index=False)
    rows, warns = parse_mf_statement(str(p))
    assert warns == []
    assert [r["side"] for r in rows] == ["PURCHASE", "REDEMPTION"]
    assert rows[0]["folio"] == "9410734WITR309524"
    assert rows[0]["isin"] == "INF846K01454"


def test_witr_dedup_idempotent_reupload():
    rows, _ = parse_kfintech_witr_transactions(_witr_dataframe([_row(), _row()]))
    assert len(rows) == 2
    first, _ = partition_new_mf_transactions(rows, [])
    assert len(first) == 1          # identical duplicate row collapsed
    second, dups = partition_new_mf_transactions(rows, first)
    assert second == []             # re-upload: nothing new
    assert len(dups) == 2           # both repeat an imported key


def test_witr_overlaps_cams_dedup():
    kf_rows, _ = parse_kfintech_witr_transactions(_witr_dataframe([_row(desc="Sys. Investment (2)")]))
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