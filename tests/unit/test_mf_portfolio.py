"""Unit tests for the AMFI portfolio disclosure fetcher (mf/portfolio.py)."""
from __future__ import annotations

import csv as csv_mod

from mf import portfolio as pf


def _write_csv(path, rows) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv_mod.DictWriter(
            f,
            fieldnames=["scheme_code", "as_of_date", "stock_isin", "stock_name",
                        "weight_pct", "sector", "market_cap"],
        )
        w.writeheader()
        for r in rows:
            w.writerow(r)


def test_find_amfi_portfolio_files(tmp_path):
    _write_csv(tmp_path / "amfi_portfolio_disclosure.csv", [])
    (tmp_path / "other.csv").write_text("scheme_code\nX\n", encoding="utf-8")
    files = pf.find_amfi_portfolio_files(tmp_path)
    assert len(files) == 1
    assert files[0].name == "amfi_portfolio_disclosure.csv"


def test_fetch_amfi_portfolios_from_path(tmp_path):
    _write_csv(
        tmp_path / "amfi_portfolio_disclosure.csv",
        [
            {"scheme_code": "H1", "as_of_date": "2026-01-31", "stock_isin": "INE1",
             "stock_name": "HDFC Top 100 Fund", "weight_pct": "50", "sector": "IT",
             "market_cap": "Large Cap"},
            {"scheme_code": "H1", "as_of_date": "2026-01-31", "stock_isin": "INE2",
             "stock_name": "HDFC Debt Fund", "weight_pct": "50", "sector": "Debt",
             "market_cap": None},
        ],
    )
    recs = pf.fetch_amfi_portfolios([tmp_path / "amfi_portfolio_disclosure.csv"])
    assert len(recs) == 2
    assert recs[0]["scheme_code"] == "H1"
    assert recs[0]["stock_name"] == "HDFC Top 100 Fund"
    assert recs[0]["weight_pct"] == 50.0
    assert recs[1]["sector"] == "Debt"


def test_refresh_scheme_holdings_saves(tmp_path, monkeypatch):
    _write_csv(
        tmp_path / "amfi_portfolio_disclosure.csv",
        [{"scheme_code": "H1", "as_of_date": "2026-01-31", "stock_isin": "INE1",
          "stock_name": "HDFC Top 100 Fund", "weight_pct": "100", "sector": "IT",
          "market_cap": "Large Cap"}],
    )
    saved = []
    monkeypatch.setattr(pf, "save_scheme_holdings", lambda records: saved.extend(records) or len(records))
    n = pf.refresh_scheme_holdings([tmp_path / "amfi_portfolio_disclosure.csv"])
    assert n == 1
    assert len(saved) == 1
    assert saved[0]["scheme_code"] == "H1"


def test_fetch_amfi_portfolios_skips_unreadable_source(tmp_path):
    assert pf.fetch_amfi_portfolios([tmp_path / "missing.csv"]) == []
