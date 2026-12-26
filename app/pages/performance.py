"""Page 2 - Direct Equity.

A crisp monthly Direct Equity Decision Engine with three focused tabs:
  1. Monthly Action & SIP Engine - Stage 4 sell/trim action cards + SIP planner.
  2. Return and sector concentration - portfolio guardrail view plus held and
     sold equity return attribution (XIRR / TWR / Alpha).
  3. Strategy Backtester (3Y / 4Y / 5Y / 6Y / 7Y) - Stage 4E walk-forward backtester.

Descriptive KPIs, risk-adjusted metrics and holding-level attribution live on
Page 1 (Portfolio); this page focuses on the once-a-month execution checklist.
"""
from __future__ import annotations

import hashlib
import math
import os
import re
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pandas as pd
import streamlit as st

from app.components import ui
from app.context import AppContext
from app.shared import (
    _holdings_rows_to_df,
    compute_dividend_cashflows,
    fmt_pct,
    format_df_one_decimal,
    inr,
    price_lookup_factory,
    security_name,
    tx_hash,
)
from market_data.prices import normalize_security_id


def _readonly_sqlite_connection(db_path: str) -> sqlite3.Connection:
    path = str(db_path).replace("sqlite:///", "", 1)
    uri = Path(path).expanduser().resolve().as_uri() + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    connection.row_factory = sqlite3.Row
    return connection


@st.cache_data(ttl=60)
def _load_direct_equity_people(db_path: str) -> list[tuple[int, str]]:
    with closing(_readonly_sqlite_connection(db_path)) as connection:
        rows = connection.execute(
            "SELECT DISTINCT id, name FROM people ORDER BY name COLLATE NOCASE, id"
        ).fetchall()
    return [(int(row["id"]), str(row["name"])) for row in rows]


@st.cache_data(ttl=60)
def _load_direct_equity_transactions(
    db_path: str, selected_person_id: int | None
) -> list[dict]:
    query = """SELECT settlement_date, trade_date, isin, security, buy_sell, quantity,
                      gross_rate, gross_amount, brokerage, gst, charges, net_amount,
                      exchange, order_no, trade_no, page_number, row_index, source_file,
                      fingerprint, person_id
               FROM transactions"""
    params: tuple[int, ...] = ()
    if selected_person_id is None:
        query += " WHERE person_id IS NOT NULL"
    else:
        query += " WHERE person_id = ?"
        params = (int(selected_person_id),)
    with closing(_readonly_sqlite_connection(db_path)) as connection:
        rows = connection.execute(query, params).fetchall()
    return [dict(row) for row in rows]


@st.cache_data(ttl=60)
def _load_direct_equity_holdings(
    db_path: str, selected_person_id: int | None
) -> list[dict]:
    with closing(_readonly_sqlite_connection(db_path)) as connection:
        if selected_person_id is None:
            latest_snapshots = connection.execute(
                """SELECT person_id, MAX(id) AS snapshot_id
                   FROM portfolio_snapshots
                   WHERE person_id IS NOT NULL
                   GROUP BY person_id"""
            ).fetchall()
            snapshots = [
                (int(row["person_id"]), int(row["snapshot_id"]))
                for row in latest_snapshots
            ]
        else:
            row = connection.execute(
                """SELECT id FROM portfolio_snapshots
                   WHERE person_id = ? ORDER BY id DESC LIMIT 1""",
                (int(selected_person_id),),
            ).fetchone()
            snapshots = (
                [(int(selected_person_id), int(row["id"]))]
                if row is not None
                else []
            )

        rows_by_person = []
        for person_id, snapshot_id in snapshots:
            holdings = connection.execute(
                """SELECT isin, symbol, quantity, avg_price, current_price,
                          cost_value, market_value
                   FROM portfolio_holdings WHERE snapshot_id = ?""",
                (snapshot_id,),
            ).fetchall()
            rows_by_person.extend((person_id, dict(row)) for row in holdings)

    if selected_person_id is not None:
        return [row for _person_id, row in rows_by_person]

    aggregated: dict[str, dict] = {}
    for _person_id, holding in rows_by_person:
        values = {}
        for key in ("market_value", "current_price", "cost_value", "avg_price"):
            try:
                value = float(holding.get(key))
            except (TypeError, ValueError):
                value = None
            values[key] = value if value is not None and math.isfinite(value) else None
        if all(value is None for value in values.values()):
            continue
        try:
            quantity = float(holding.get("quantity") or 0.0)
        except (TypeError, ValueError):
            quantity = 0.0
        isin = str(holding.get("isin") or "").strip().upper()
        key = isin or str(holding.get("symbol") or "").strip().upper()
        if not key:
            continue
        record = aggregated.setdefault(
            key,
            {
                "isin": holding.get("isin"),
                "symbol": holding.get("symbol"),
                "quantity": 0.0,
                "market_value": 0.0,
                "cost_value": 0.0,
                "has_market_value": False,
                "has_cost_value": False,
            },
        )
        record["quantity"] += quantity
        if values["market_value"] is not None:
            record["market_value"] += values["market_value"]
            record["has_market_value"] = True
        elif values["current_price"] is not None:
            record["market_value"] += quantity * values["current_price"]
            record["has_market_value"] = True
        if values["cost_value"] is not None:
            record["cost_value"] += values["cost_value"]
            record["has_cost_value"] = True
        elif values["avg_price"] is not None:
            record["cost_value"] += quantity * values["avg_price"]
            record["has_cost_value"] = True

    return [
        {
            "isin": record["isin"],
            "symbol": record["symbol"],
            "quantity": record["quantity"],
            "avg_price": (
                record["cost_value"] / record["quantity"]
                if record["quantity"] and record["has_cost_value"]
                else None
            ),
            "current_price": (
                record["market_value"] / record["quantity"]
                if record["quantity"] and record["has_market_value"]
                else None
            ),
            "cost_value": (
                record["cost_value"] if record["has_cost_value"] else None
            ),
            "market_value": (
                record["market_value"] if record["has_market_value"] else None
            ),
        }
        for record in aggregated.values()
    ]


@st.cache_data(ttl=60)
def _load_direct_equity_opening_positions(
    db_path: str, selected_person_id: int | None
) -> list[dict]:
    query = "SELECT * FROM opening_positions"
    params: tuple[int, ...] = ()
    if selected_person_id is not None:
        query += " WHERE person_id = ?"
        params = (int(selected_person_id),)
    with closing(_readonly_sqlite_connection(db_path)) as connection:
        table_exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'opening_positions'"
        ).fetchone()
        if table_exists is None:
            return []
        rows = connection.execute(query, params).fetchall()
    return [dict(row) for row in rows]


@st.cache_data(ttl=60)
def _load_direct_equity_dividend_events(db_path: str) -> list[dict]:
    with closing(_readonly_sqlite_connection(db_path)) as connection:
        rows = connection.execute(
            "SELECT * FROM dividend_events ORDER BY ex_date"
        ).fetchall()
    return [dict(row) for row in rows]


def _direct_equity_profile_context(
    ctx: AppContext, selected_person_id: int | None, profile_name: str
) -> AppContext:
    filters = replace(
        ctx.filters,
        person_id=selected_person_id,
        person_name=profile_name if selected_person_id is not None else None,
    )
    txs = _load_direct_equity_transactions(ctx.xirr_db_path, selected_person_id)
    holding_rows = _load_direct_equity_holdings(ctx.xirr_db_path, selected_person_id)
    holdings = _holdings_rows_to_df(holding_rows) if holding_rows else None
    opening_positions = _load_direct_equity_opening_positions(
        ctx.xirr_db_path, selected_person_id
    )
    dividend_events = _load_direct_equity_dividend_events(ctx.market_db_path)
    dividend_flows = compute_dividend_cashflows(txs, dividend_events)
    price_lookup = price_lookup_factory(
        market_db=ctx.market_db_path,
        start_date=filters.start_date,
        end_date=filters.end_date,
        holdings=holdings,
    )
    return replace(
        ctx,
        txs=txs,
        holdings=holdings,
        pl=price_lookup,
        filters=filters,
        dividend_flows=dividend_flows,
        opening_positions=opening_positions,
    )


# --- AUTO_DEDUP_STAGE4_ROWS_GUARD ---
_TICKER_ALIASES = {
    "BAJFI": "BAJFINANCE",
    "HDFBAN": "HDFCBANK",
    "BANMAH": "MAHABANK",
    "TIPIND": "TIPSMUSIC",
    "HCLTEC": "HCLTECH",
    "PIIND": "PIIND",
    "BLSINT": "BLS",
    "APOHOS": "APOLLOHOSP",
    "APTVAL": "APTUS",
    "CAPPOI": "CAPLIPOINT",
    "DEENIT": "DEEPAKNTR",
    "RELIND": "RELIANCE",
    "BALIND": "BALKRISIND",
    "STYIND": "STYLAMIND",
    "AXIBAN": "AXISBANK",
    "ARROWGREEN": "ARROWGREEN",
}

def _strip_exchange(val: str) -> str:
    s = (val or "").strip().upper()
    for sfx in (".NS", ".BO", ".NSE", ".BSE"):
        if s.endswith(sfx):
            s = s[: -len(sfx)]
            break
    return _TICKER_ALIASES.get(s, s)


def _parse_stage4_market_cap_overrides(raw: str) -> dict[str, str]:
    from performance.stage4_signals import normalize_market_cap_bucket

    overrides = {}
    for line_number, line in enumerate((raw or "").splitlines(), start=1):
        entry = line.strip()
        if not entry:
            continue
        if "=" not in entry:
            raise ValueError(f"Line {line_number}: expected SECURITY_ID=Large Cap|Mid Cap|Small Cap.")
        identifier, raw_bucket = (part.strip() for part in entry.split("=", 1))
        bucket = normalize_market_cap_bucket(raw_bucket)
        if not identifier or bucket is None:
            raise ValueError(f"Line {line_number}: provide a security ID and Large, Mid, or Small Cap.")
        overrides[identifier.upper()] = bucket
    return overrides


def _stage4_expand_market_cap_overrides(
    overrides: dict[str, str], holdings: pd.DataFrame | None
) -> dict[str, str]:
    expanded = dict(overrides)
    if holdings is None or holdings.empty:
        return expanded
    override_by_symbol = {_strip_exchange(key): value for key, value in overrides.items()}
    for row in holdings.to_dict("records"):
        isin = str(row.get("isin") or row.get("ISIN") or "").strip().upper()
        symbol = _strip_exchange(str(
            row.get("symbol") or row.get("security") or row.get("ticker")
            or row.get("nse_ticker") or ""
        ))
        if isin and symbol in override_by_symbol:
            expanded[isin] = override_by_symbol[symbol]
    return expanded


def _stage4_cap_tier_overrides(
    raw: str, holdings: pd.DataFrame | None
) -> dict[str, str]:
    from performance import stage4_signals as s4

    saved = s4.load_cap_tier_overrides()
    entered = _parse_stage4_market_cap_overrides(raw)
    return _stage4_expand_market_cap_overrides({**saved, **entered}, holdings)


def _stage4_cap_summary(rows: list[dict]) -> dict[str, int]:
    summary = {
        "Large": 0, "Mid/Small": 0, "override": 0,
        "AMFI": 0, "cache": 0, "fallback": 0,
    }
    seen = set()
    for row in rows:
        key = str(
            row.get("isin") or row.get("security_id") or row.get("ticker")
            or row.get("symbol") or ""
        ).strip().upper()
        if not key or key in seen:
            continue
        seen.add(key)
        tier = row.get("cap_tier")
        source = row.get("cap_source")
        if tier in {"Large", "Mid/Small"}:
            summary[tier] += 1
        if source in {"override", "AMFI", "cache", "fallback"}:
            summary[source] += 1
    return summary


def _stage4_holdings_index(holdings: pd.DataFrame | None) -> dict[str, dict]:
    index = {}
    if holdings is None or holdings.empty:
        return index
    for row in holdings.to_dict("records"):
        for field in ("isin", "ISIN", "security", "symbol", "ticker", "nse_ticker"):
            identifier = str(row.get(field) or "").strip().upper()
            if identifier:
                index.setdefault(identifier, row)
    return index


def _render_cap_tier_audit(rows: list[dict]) -> None:
    from performance import stage4_signals as s4

    summary = _stage4_cap_summary(rows)
    st.caption(
        "Cap tiers — "
        f"Large: {summary['Large']} · Mid/Small: {summary['Mid/Small']} · "
        f"fallback: {summary['fallback']} · override: {summary['override']}"
    )
    fallback_rows = [row for row in rows if row.get("cap_source") == "fallback"]
    with st.expander("Unclassified / Fallback Tickers & manual overrides", expanded=False):
        if fallback_rows:
            st.caption(
                "These tickers use the Mid/Small slab because no manual override, "
                "local AMFI classification, or disclosed-holdings cache entry was found."
            )
            st.write(", ".join(
                f"{row.get('symbol') or row.get('ticker') or row.get('security_id')} "
                f"({row.get('security_id')})"
                for row in fallback_rows
            ))
        else:
            st.caption("No tickers are currently using the Mid/Small fallback.")

        candidates = []
        for row in rows:
            identifier = _strip_exchange(str(
                row.get("symbol") or row.get("ticker") or row.get("nse_ticker")
                or row.get("security_id") or ""
            ))
            if not identifier:
                continue
            label = f"{row.get('Stock') or row.get('name') or identifier} ({identifier})"
            candidates.append((identifier, label, str(row.get("isin") or "").strip().upper()))
        candidates = list(dict.fromkeys(candidates))
        if candidates:
            labels = {label: (identifier, isin) for identifier, label, isin in candidates}
            selected_label = st.selectbox(
                "Ticker / ISIN", list(labels), key="s4_cap_override_ticker"
            )
            selected_identifier, selected_isin = labels[selected_label]
            saved_overrides = s4.load_cap_tier_overrides()
            current_override = (
                saved_overrides.get(selected_identifier)
                or (saved_overrides.get(selected_isin) if selected_isin else None)
            )
            default_tier = current_override or next(
                (
                    row.get("cap_tier") for row in rows
                    if _strip_exchange(str(
                        row.get("symbol") or row.get("ticker") or row.get("security_id") or ""
                    )) == selected_identifier
                ),
                "Mid/Small",
            )
            selected_tier = st.segmented_control(
                "Override cap tier",
                ["Large", "Mid/Small"],
                default=default_tier,
                key="s4_cap_override_tier",
            )
            save_col, clear_col = st.columns(2)
            with save_col:
                if st.button("Save override", key="s4_cap_override_save"):
                    if selected_tier is None:
                        st.error("Choose Large or Mid/Small before saving.")
                    else:
                        saved_overrides[selected_identifier] = selected_tier
                        if selected_isin:
                            saved_overrides[selected_isin] = selected_tier
                        try:
                            s4.save_cap_tier_overrides(saved_overrides)
                        except (OSError, ValueError) as exc:
                            st.error(f"Could not save cap-tier overrides: {exc}")
                        else:
                            st.success("Cap-tier override saved to config/cap_tier_overrides.json.")
                            st.rerun()
            with clear_col:
                if st.button(
                    "Clear override", key="s4_cap_override_clear",
                    disabled=not current_override,
                ):
                    saved_overrides.pop(selected_identifier, None)
                    if selected_isin:
                        saved_overrides.pop(selected_isin, None)
                    try:
                        s4.save_cap_tier_overrides(saved_overrides)
                    except (OSError, ValueError) as exc:
                        st.error(f"Could not clear cap-tier override: {exc}")
                    else:
                        st.success("Cap-tier override cleared.")
                        st.rerun()


def _row_keys(row: dict) -> list[str]:
    keys = []
    isin = str(row.get("isin") or row.get("ISIN") or "").strip().upper()
    if len(isin) == 12 and isin[:2].isalpha():
        keys.append(f"ISIN:{isin}")
    for field in ("security_id", "Stock", "stock", "symbol", "ticker", "canonical_ticker"):
        raw = _strip_exchange(str(row.get(field) or ""))
        if raw:
            k = f"SYM:{raw}"
            if k not in keys:
                keys.append(k)
    return keys

def _row_score(row: dict) -> tuple:
    sym = str(row.get("security_id") or row.get("Stock") or row.get("symbol") or "").upper()
    is_bare = 0 if sym.endswith((".NS", ".BO", ".NSE", ".BSE")) else 1
    has_isin = 1 if len(str(row.get("isin") or row.get("ISIN") or "").strip()) == 12 else 0
    aer = row.get("aer")
    non_default_aer = 1 if (aer is not None and abs(float(aer) - 1.0) > 1e-6) else 0
    has_cmp = 1 if (row.get("cmp") not in (None, 0, "N/A")) else 0
    return (has_isin, non_default_aer, has_cmp, is_bare)

def _dedupe_stage4_rows(rows: list[dict]) -> list[dict]:
    alias_to_canon: dict[str, str] = {}
    kept: dict[str, dict] = {}
    order: list[str] = []

    for r in rows:
        r_keys = _row_keys(r)
        if not r_keys:
            anon = f"__ANON_{id(r)}"
            order.append(anon)
            kept[anon] = r
            continue

        matched_canon = next((alias_to_canon[k] for k in r_keys if k in alias_to_canon), None)
        if matched_canon is None:
            canon = r_keys[0]
            kept[canon] = r
            order.append(canon)
        else:
            canon = matched_canon
            if _row_score(r) > _row_score(kept[canon]):
                kept[canon] = r

        for k in r_keys:
            alias_to_canon[k] = canon

    return [kept[k] for k in order if k in kept]
# --- END AUTO_DEDUP_STAGE4_ROWS_GUARD ---



def _idx_lookup(market_db):
    from market_data.prices import get_index_tri

    def _idx50(d):
        try:
            return get_index_tri("NIFTY50TRI", str(d), db_path=market_db)
        except Exception:  # noqa: BLE001
            return None

    def _idx500(d):
        try:
            return get_index_tri("NIFTY500TRI", str(d), db_path=market_db)
        except Exception:  # noqa: BLE001
            return None

    return _idx50, _idx500


def _render_annual(ctx: AppContext) -> None:
    txs, pl, market_db = ctx.txs, ctx.pl, ctx.market_db_path
    f = ctx.filters
    ui.section("Annual Performance")
    from market_data.repository import MarketDataStore
    _mdr = MarketDataStore(market_db).get_market_data_quality_report()
    if not _mdr.get("securities"):
        st.warning("No market data imported; TWR/unrealized values unavailable.")
    _idx50, _idx500 = _idx_lookup(market_db)
    from performance.benchmarks import calculate_annual_returns
    from src.store import SQLiteStore
    _o = SQLiteStore(os.environ.get("ICICI_XIRR_DB_PATH", "data/xirr.sqlite3")).get_opening_positions(person_id=f.person_id)
    _cache_key = ("annual", str(f.start_date), str(f.end_date), tx_hash(txs), tx_hash(_o) if _o else "")
    rows = st.session_state.get(_cache_key)
    if rows is None:
        try:
            with st.spinner("Calculating annual performance..."):
                rows = calculate_annual_returns(
                    txs, price_lookup=pl, index_lookup_50=_idx50, index_lookup_500=_idx500,
                    start_date=f.start_date, end_date=f.end_date, frequency="calendar", opening_positions=_o,
                )
            st.session_state[_cache_key] = rows
        except Exception as e:  # noqa: BLE001
            st.error(f"Annual Performance unavailable: {e}")
            rows = None
    if rows is not None:
        ui.safe_dataframe(pd.DataFrame(rows), empty_message="No annual performance rows.")
        if rows and all(r.get("portfolio_twr") is None for r in rows):
            st.warning("TWR unavailable: missing price coverage for the selected period.")
        if not any(r.get("nifty50_tri_return") is not None for r in rows):
            st.warning("Nifty TRI data not available. Import Nifty TRI history to see benchmark returns.")


def _render_benchmark(ctx: AppContext) -> None:
    txs, pl, market_db = ctx.txs, ctx.pl, ctx.market_db_path
    f = ctx.filters
    ui.section("Benchmark Comparison")
    try:
        from market_data.prices import get_benchmark_sync_status, sync_benchmark_history
        for _iid in ("NIFTY50TRI", "NIFTY500TRI"):
            st.write(_iid, get_benchmark_sync_status(_iid, db_path=market_db))
        if st.button("Sync Nifty TRI (last 5 years)", key="sync_tri_bench"):
            from datetime import date
            _end = date.today()
            _start = _end.replace(year=_end.year - 5)
            for _iid in ("NIFTY50TRI", "NIFTY500TRI"):
                try:
                    st.json(sync_benchmark_history(_iid, str(_start), str(_end), db_path=market_db))
                except Exception as e:  # noqa: BLE001
                    st.error(str(e))
            st.rerun()
    except Exception as e:  # noqa: BLE001
        st.warning(str(e))
    _idx50, _idx500 = _idx_lookup(market_db)
    from performance.benchmarks import compare_portfolio_benchmarks
    from src.store import SQLiteStore
    _o = SQLiteStore(os.environ.get("ICICI_XIRR_DB_PATH", "data/xirr.sqlite3")).get_opening_positions(person_id=f.person_id)
    _bkey = ("benchmark", str(f.start_date), str(f.end_date), tx_hash(txs), tx_hash(_o) if _o else "")
    bres = st.session_state.get(_bkey)
    if bres is None:
        try:
            with st.spinner("Calculating benchmark comparison..."):
                bres = compare_portfolio_benchmarks(
                    txs, price_lookup=pl, index_lookup_50=_idx50, index_lookup_500=_idx500,
                    start_date=f.start_date, end_date=f.end_date, opening_positions=_o,
                )
            st.session_state[_bkey] = bres
        except Exception as e:  # noqa: BLE001
            st.error(f"Benchmark Analysis unavailable: {e}")
            bres = None
    if bres is not None:
        st.json(bres)
        if bres.get("methodology_time_weighted", {}).get("nifty50_tri_return") is None:
            st.warning("Benchmark TRI data not available. Import Nifty TRI history to see benchmark returns.")


def _render_xirr_diagnostics_section(ctx: AppContext) -> None:
    """Cash-flow audit, timing-vs-selection decomposition and risk metrics."""
    from app.pages.portfolio import render_xirr_diagnostics
    from performance.xirr import calculate_portfolio_xirr

    txs, pl = ctx.txs, ctx.pl
    f = ctx.filters
    if not txs:
        ui.section("XIRR Diagnostics")
        st.info("No transactions available for XIRR diagnostics.")
        return
    _dkey = ("xirr_diag", str(f.start_date), str(f.end_date), tx_hash(txs))
    res = st.session_state.get(_dkey)
    if res is None:
        try:
            with st.spinner("Preparing XIRR diagnostics..."):
                res = calculate_portfolio_xirr(
                    txs,
                    actions=ctx.corporate_actions,
                    dividends=ctx.dividend_flows,
                    price_lookup=pl,
                    start_date=f.start_date,
                    end_date=f.end_date,
                    opening_positions=ctx.opening_positions,
                )
            st.session_state[_dkey] = res
        except Exception as e:  # noqa: BLE001
            st.error(f"XIRR diagnostics unavailable: {e}")
            return
    render_xirr_diagnostics(ctx, res, f.start_date, f.end_date, key_prefix="performance")


def _render_gains_dividends(ctx: AppContext) -> None:
    txs, holdings, pl, market_db = ctx.txs, ctx.holdings, ctx.pl, ctx.market_db_path
    f = ctx.filters
    ui.section("Gains & Dividends")
    from accounting.fifo import calculate_realized_gains, calculate_unrealized_gains
    from corporate_actions.models import CorporateAction
    from market_data.repository import MarketDataStore as _MDS

    _acts = _MDS(market_db).get_corporate_actions()

    def _conv(r):
        from ledger.holdings_service import _parse_date
        return CorporateAction(
            security_id=r["security_id"], event_type=r["event_type"],
            ex_date=_parse_date(r.get("ex_date")), effective_date=_parse_date(r.get("effective_date")),
            ratio=r.get("ratio"), successor_id=r.get("successor_id"), verified=bool(r.get("verified")),
            source=r.get("source"), verification_status=r.get("verification_status"),
        )

    _ca_objs = [_conv(r) for r in _acts]
    try:
        from corporate_actions.engine import _dedupe_actions
        _ca_objs = _dedupe_actions(_ca_objs)
    except Exception:  # noqa: BLE001, S110
        pass
    try:
        with st.spinner("Calculating gains..."):
            rg = calculate_realized_gains(txs, actions=_ca_objs, start_date=f.start_date, end_date=f.end_date)
            ug = calculate_unrealized_gains(txs, actions=_ca_objs, as_of_date=f.end_date, price_lookup=pl)
        if isinstance(rg, list) and rg:
            _rdf = pd.DataFrame(rg)
            if "security_id" in _rdf.columns:
                _rdf["security_name"] = _rdf["security_id"].map(lambda x: security_name(x, txs, holdings))
            st.markdown("##### Realised Gains")
            ui.safe_dataframe(format_df_one_decimal(_rdf))
        else:
            st.info("No realized gains records available.")
        if isinstance(ug, list) and ug:
            _udf = pd.DataFrame(ug)
            if "security_id" in _udf.columns:
                _udf["security_name"] = _udf["security_id"].map(lambda x: security_name(x, txs, holdings))
            st.markdown("##### Unrealised Gains")
            ui.safe_dataframe(format_df_one_decimal(_udf))
        else:
            st.info("No unrealized gains records available.")
        try:
            _divs = _MDS(market_db).get_dividend_events()
        except Exception as e:  # noqa: BLE001
            _divs = []
            st.warning(f"Dividend records unavailable: {e}")
        if _divs:
            st.markdown("##### Dividend / IDCW Records")
            ui.safe_dataframe(pd.DataFrame(_divs))
        else:
            st.warning("No dividend records found; dividend income is not assumed to be zero.")
        if isinstance(ug, list):
            _missing = [r for r in ug if r.get("price") is None]
            if _missing:
                st.warning(f"Missing cost-basis/price data for {len(_missing)} position(s); gains may be provisional.")
    except Exception as e:  # noqa: BLE001
        st.error(f"Gains & Dividends unavailable: {e}")


def _render_signal_history(ctx: AppContext) -> None:
    ui.section("Signal History & Outcomes")
    try:
        from decision.storage import list_history, list_recent_recommendations
        recs = list_recent_recommendations(limit=25)
        if recs:
            import pandas as pd
            df = pd.DataFrame([
                {
                    "security": r.security_id,
                    "type": r.security_type,
                    "action": r.action,
                    "confidence": round(float(r.confidence or 0), 2),
                    "my_decision": r.user_decision,
                    "shadow": r.is_shadow,
                    "created": r.created_at[:19],
                }
                for r in recs
            ])
            ui.safe_dataframe(df)
        else:
            st.caption("No saved recommendations yet — acknowledge a signal in Holdings & Research to record it.")
        hist = list_history(limit=25)
        if hist:
            import pandas as pd
            hdf = pd.DataFrame([
                {"security": h.security_id, "decision": h.user_decision, "decided": h.decided_at[:19],
                 "outcome": h.outcome}
                for h in hist
            ])
            st.markdown("##### Recorded decisions")
            ui.safe_dataframe(hdf)
        st.caption("Signals run in shadow mode. Validation against subsequent prices is available via the "
                   "backtest engine (decision/backtest.py); signals with missing price data are flagged there.")
    except Exception as e:  # noqa: BLE001
        st.caption(f"Signal history unavailable: {e}")


def _render_sector_breakdowns(ctx: AppContext) -> None:
    """Equity-only sector / concentration breakdowns."""

    ui.section("Equity Breakdowns — Sector & Concentration")
    f = ctx.filters
    if not f.show_equity:
        return
    if ctx.holdings is None or getattr(ctx.holdings, "empty", True):
        st.caption("No equity holdings imported.")
        return
    hdf = ctx.holdings.copy()
    if "isin" in hdf.columns:
        hdf["security_name"] = hdf["isin"].map(lambda x: security_name(x, holdings=ctx.holdings))
    hdf = hdf.sort_values("current_value", ascending=False, na_position="last")
    total = float(hdf["current_value"].fillna(0).sum()) or 0.0
    if total > 0:
        hdf["weight_%"] = (hdf["current_value"].fillna(0) / total * 100).round(2)
    st.markdown("##### Top Holdings")
    cols = [c for c in ["security_name", "isin", "quantity", "current_value", "weight_%"] if c in hdf.columns]
    ui.safe_dataframe(hdf[cols].head(10), empty_message="No holdings to display.")
    if "weight_%" in hdf.columns:
        conc = hdf[hdf["weight_%"] > 25]
        if not conc.empty:
            for _, r in conc.iterrows():
                st.warning(f"Concentration risk: {r.get(chr(115)+chr(101)+chr(99)+chr(117)+chr(114)+chr(105)+chr(116)+chr(121)+chr(95)+chr(110)+chr(97)+chr(109)+chr(101)) or r.get(chr(105)+chr(115)+chr(105)+chr(110))} is {r[chr(119)+chr(101)+chr(105)+chr(103)+chr(104)+chr(116)+chr(95)+chr(37)]:.1f}% (> 25%).")
        else:
            st.success("No single holding exceeds the 25% concentration threshold.")
    if "sector" in hdf.columns and hdf["sector"].notna().any():
        st.markdown("##### Sector exposure")
        sec = hdf.groupby("sector", dropna=True)["current_value"].sum().sort_values(ascending=False)
        from app.components.charts import render_sector_chart
        fig = render_sector_chart(sec)
        if fig is not None:
            st.plotly_chart(fig, width="stretch")
    else:
        st.caption("Sector data not available in the holdings statement.")


def _render_attention(ctx: AppContext) -> None:
    f = ctx.filters
    if not f.show_equity:
        return
    st.markdown("#### Investments Requiring Attention")
    st.caption("Advisory signals (shadow mode): HOLD / MONITOR / TRIM_REVIEW / EXIT_REVIEW / REPLACEMENT_REVIEW. No trades are executed.")
    try:
        from decision.ui import attention_items, compute_recommendations, recommendations_frame
        recs = st.session_state.get("decision_recs")
        if recs is None:
            with st.spinner("Evaluating decision signals (shadow mode)..."):
                recs = compute_recommendations(ctx)
            st.session_state["decision_recs"] = recs
        items = attention_items(recs)
        if items:
            ui.safe_dataframe(recommendations_frame(items))
        else:
            st.success("No holdings currently require action.")
    except Exception:  # noqa: BLE001
        st.caption("Decision signals unavailable")


def _render_equity_metrics(ctx: AppContext) -> None:
    from app.pages.portfolio import _period_bounds, _year_options
    from market_data.prices import get_index_tri
    from performance import equity_analytics as ea
    txs = ctx.txs
    f = ctx.filters
    st.markdown("#### Direct Equity Performance")

    ctl1, ctl2 = st.columns(2)
    with ctl1:
        opts = _year_options(txs, [], f)
        if st.session_state.get("eq_period") not in opts:
            st.session_state["eq_period"] = "Since inception"
        sel = st.selectbox("Period", opts, key="eq_period")
    with ctl2:
        bench_map = {"Nifty 50": "NIFTY50TRI", "Nifty 500": "NIFTY500TRI"}
        if st.session_state.get("eq_benchmark") not in bench_map:
            st.session_state["eq_benchmark"] = "Nifty 50"
        bench_label = st.selectbox("Benchmark", list(bench_map.keys()), key="eq_benchmark")
    bench_id = bench_map.get(bench_label, "NIFTY50TRI")

    p_start, p_end = _period_bounds(f, sel)
    valid = p_start is not None and p_end is not None and p_start <= p_end

    val = inv = 0.0
    xirr = None
    realized = 0.0
    divs = 0.0
    bench_ret = None
    if txs and valid:
        try:
            snap = ea.portfolio_snapshot(txs, ctx.pl, p_end, ctx.opening_positions)
            val = float(snap.get("portfolio_value") or 0)
            inv = float(snap.get("invested_capital") or 0)
        except Exception:  # noqa: BLE001, S110
            pass
        try:
            xirr = ea.portfolio_xirr(txs, ctx.corporate_actions, ctx.dividend_flows, ctx.pl, p_start, p_end, ctx.opening_positions)
        except Exception:  # noqa: BLE001
            xirr = None
        try:
            realized = ea.realized_pnl(txs, actions=ctx.corporate_actions, start_date=p_start, end_date=p_end)
        except Exception:  # noqa: BLE001
            realized = 0.0
        try:
            div_use = "net" if getattr(f, "dividend_mode", "gross") == "net" else "gross"
            divs = ea.total_dividends(ctx.dividend_flows, start_date=p_start, end_date=p_end, use=div_use)
        except Exception:  # noqa: BLE001
            divs = 0.0
        try:
            a = get_index_tri(bench_id, str(p_start)[:10], db_path=ctx.market_db_path)
            b = get_index_tri(bench_id, str(p_end)[:10], db_path=ctx.market_db_path)
            if a and b and float(a) > 0:
                days = max(1, (p_end - p_start).days)
                bench_ret = (float(b) / float(a)) ** (365.0 / days) - 1.0
        except Exception:  # noqa: BLE001
            bench_ret = None

    unreal = val - inv
    unreal_pct = (unreal / inv) if inv > 0 else None
    bench_alpha = ea.alpha(xirr, bench_ret)

    r1 = st.columns(4)
    r1[0].metric("Total Invested Cost", inr(inv))
    r1[1].metric("Current Market Value", inr(val))
    r1[2].metric("Unrealized P&L", inr(unreal))
    r1[3].metric("Unrealized P&L %", fmt_pct(unreal_pct) if unreal_pct is not None else "N/A")
    r2 = st.columns(4)
    r2[0].metric("Realized P&L", inr(realized))
    r2[1].metric("Total Dividends", inr(divs))
    r2[2].metric("Portfolio XIRR", fmt_pct(xirr) if xirr is not None else "N/A")
    r2[3].metric(f"Alpha vs {bench_label}", fmt_pct(bench_alpha) if bench_alpha is not None else "N/A")
    if valid:
        st.caption(f"As of {str(p_end)[:10]} - period-end reconstruction. Benchmark: {bench_label} (TRI, annualized). Dividends already included in XIRR.")


def _max_drawdown_of(values):
    """Simple max drawdown from a list of values."""
    peak = None
    mdd = 0.0
    for v in values:
        if v is None:
            continue
        if peak is None or v > peak:
            peak = v
        elif peak > 0:
            mdd = max(mdd, (peak - v) / peak)
    return mdd


def _compute_real_ledger_xirr(txs, corporate_actions, dividend_flows, price_lookup, start, end, opening_positions=None):
    """Real-ledger Direct Equity metrics over ``[start, end]`` (actual cashflows).

    Uses the real transaction ledger (buys/sells/dividends/opening positions) to
    compute money-weighted XIRR, ending holdings value, Max Drawdown on the
    reconstructed value series, and a Return / Drawdown ratio. Returns ``None``
    when the ledger can't be valued.
    """
    from datetime import date as _dt

    from performance import xirr as px

    try:
        sd = _dt.fromisoformat(str(start)[:10])
        ed = _dt.fromisoformat(str(end)[:10])
    except (TypeError, ValueError):
        return None
    try:
        res = px.calculate_portfolio_xirr(
            txs, actions=corporate_actions, dividends=dividend_flows,
            price_lookup=price_lookup, start_date=sd, end_date=ed,
            opening_positions=opening_positions,
        )
    except Exception:  # noqa: BLE001
        return None
    flows = res.get("cashflows") or []
    if not flows:
        return None
    invested = sum(-a for _d, a, _k in flows if a < 0)
    proceeds = sum(a for _d, a, k in flows if a > 0 and k != "terminal_value")
    terminal = sum(a for _d, a, k in flows if k == "terminal_value")
    try:
        series = px.portfolio_value_series(
            txs, price_lookup=price_lookup, start_date=sd, end_date=ed,
            opening_positions=opening_positions,
        )
    except Exception:  # noqa: BLE001
        series = []
    if terminal <= 0 and series:
        terminal = series[-1][1]
    total_back = proceeds + terminal
    total_return = (total_back / invested - 1.0) if invested > 0 else None
    mdd = _max_drawdown_of([v for _d, v in series])
    if mdd > 0:
        rd_ratio = (total_return / mdd) if total_return is not None else None
    elif total_return is not None and total_return > 0:
        rd_ratio = total_return
    else:
        rd_ratio = 0.0 if total_return is not None else None
    xirr = res.get("xirr")
    net_invested = invested - proceeds
    return {
        "invested": round(invested, 2),
        "gross_invested": round(invested, 2),
        "realized_sells": round(proceeds, 2),
        "net_invested": round(net_invested, 2),
        "final_value": round(terminal, 2),
        "post_tax_xirr_pct": round(xirr * 100.0, 2) if xirr is not None else None,
        "pre_tax_xirr_pct": round(xirr * 100.0, 2) if xirr is not None else None,
        "max_drawdown_pct": round(mdd * 100.0, 2),
        "return_drawdown_ratio": round(rd_ratio, 4) if rd_ratio is not None else None,
        "taxes_paid": 0.0,
        "friction_paid": 0.0,
        "trade_count": sum(1 for _d, a, k in flows if k in ("buy", "sell")),
    }


def _render_equity_growth_chart(ctx: AppContext) -> None:
    from datetime import date as _d
    from datetime import timedelta as _td

    import plotly.graph_objects as go

    from app.pages.portfolio import _period_bounds, _year_options
    from market_data.prices import get_index_tri
    from performance.xirr import calculate_portfolio_snapshot

    txs = ctx.txs
    f = ctx.filters
    st.markdown("#### Return vs Benchmark")
    opts = _year_options(txs, [], f)
    if st.session_state.get("eq_chart_period") not in opts:
        st.session_state["eq_chart_period"] = "Since inception"
    sel = st.selectbox("Chart period", opts, key="eq_chart_period")
    p_start, p_end = _period_bounds(f, sel)
    valid = p_start is not None and p_end is not None and p_start <= p_end
    if not valid or not txs:
        st.caption("No equity data for this period.")
        return
    s = p_start if isinstance(p_start, _d) else _d.fromisoformat(str(p_start)[:10])
    e = p_end if isinstance(p_end, _d) else _d.fromisoformat(str(p_end)[:10])
    def _cum(series):
        out = []
        base = None
        for v in series:
            try:
                fv = float(v) if v is not None else None
            except (TypeError, ValueError):
                fv = None
            if base is None and fv is not None and fv > 0:
                base = fv
            out.append(None if (base is None or fv is None) else round((fv / base - 1.0) * 100.0, 4))
        return out

    cache_key = ("eq_growth_monthly", tx_hash(txs), str(s)[:10], str(e)[:10],
                 getattr(f, "person_id", None), len(ctx.opening_positions or []))
    cached = st.session_state.get(cache_key)
    if cached is None:
        pts = {s, e}
        cur_first = _d(s.year, s.month, 1)
        while cur_first <= e:
            fn = _d(cur_first.year + 1, 1, 1) if cur_first.month == 12 else _d(cur_first.year, cur_first.month + 1, 1)
            me = fn - _td(days=1)
            if s <= me <= e:
                pts.add(me)
            cur_first = fn
        dates = sorted(pts)
        vals = []
        n50 = []
        n500 = []
        with st.spinner("Computing monthly growth vs benchmark..."):
            for d in dates:
                try:
                    snap = calculate_portfolio_snapshot(txs, price_lookup=ctx.pl, as_of_date=d, opening_positions=ctx.opening_positions)
                    vals.append(float(snap.get("portfolio_value") or 0.0))
                except Exception:  # noqa: BLE001
                    vals.append(0.0)
                n50.append(get_index_tri("NIFTY50TRI", str(d)[:10], db_path=ctx.market_db_path))
                n500.append(get_index_tri("NIFTY500TRI", str(d)[:10], db_path=ctx.market_db_path))
        xs = [str(d) for d in dates]
        ypf = _cum(vals)
        y50 = _cum(n50)
        y500 = _cum(n500)
        has50 = any(v is not None for v in y50)
        has500 = any(v is not None for v in y500)
        cached = (xs, ypf, y50, y500, has50, has500)
        st.session_state[cache_key] = cached
    xs, ypf, y50, y500, has50, has500 = cached

    fig = go.Figure()
    fig.add_trace(go.Scatter(x=xs, y=ypf, mode="lines+markers", name="Direct Equity", yaxis="y1"))
    if has50:
        fig.add_trace(go.Scatter(x=xs, y=y50, mode="lines+markers", name="Nifty 50 TRI", yaxis="y2"))
    if has500:
        fig.add_trace(go.Scatter(x=xs, y=y500, mode="lines+markers", name="Nifty 500 TRI", yaxis="y2"))
    fig.update_layout(
        title="Direct Equity cumulative growth vs benchmark (monthly)",
        yaxis={"title": "Direct Equity cumulative return (%)", "side": "left"},
        yaxis2={"title": "Benchmark cumulative return (%)", "side": "right", "overlaying": "y"},
        height=380, legend={"orientation": "h"}, margin={"t": 50, "b": 40, "l": 55, "r": 55},
        plot_bgcolor="rgba(0,0,0,0)",
    )
    st.plotly_chart(fig, width="stretch")

def _compute_stock_attribution(ctx: AppContext, s, e, idx_lookup):
    from collections import defaultdict

    from accounting.fifo import get_fifo_lots
    from performance import equity_analytics as ea

    txs = ctx.txs
    holdings = ctx.holdings
    lots = get_fifo_lots(txs, ctx.corporate_actions, as_of_date=e)
    agg = defaultdict(lambda: [0.0, 0.0])
    for lot in lots:
        agg[lot["isin"]][0] += float(lot["qty"])
        agg[lot["isin"]][1] += float(lot["cost"])
    sector_map = {}
    if holdings is not None and not getattr(holdings, "empty", True) and "isin" in holdings.columns:
        for _, rr in holdings.iterrows():
            sector_map[str(rr.get("isin") or "").strip().upper()] = rr.get("sector")

    def _cmp(sid):
        # Isolate candidate generation from ctx.pl lookup exceptions.
        # Use normalize_security_id to canonicalize the security ID,
        # then attempt a single price lookup; return None if the price
        # is genuinely missing rather than masking it via exception loops.
        try:
            canon = normalize_security_id(sid)
        except Exception:  # noqa: BLE001
            canon = None
        if not canon:
            return None
        # canon is a dict; ctx.pl expects a string security_id. Use the
        # canonical NSE ticker (or ISIN fallback) as the lookup key.
        _px_key = canon.get("canonical") or canon.get("nse_ticker") or sid
        try:
            val_p = ctx.pl(_px_key, e)
            if val_p is not None and float(val_p) > 0:
                return float(val_p)
        except Exception:  # noqa: BLE001
            return None
        return None

    current_isins = [i for i, v in agg.items() if v[0] > 1e-6]
    total_mv = 0.0
    cur = {}
    for sid in current_isins:
        q = agg[sid][0]
        cmp = _cmp(sid)
        cv = (q * cmp) if cmp is not None else None
        cur[sid] = (q, cmp, cv)
        if cv:
            total_mv += cv

    current_rows = []
    for sid in sorted(current_isins):
        q, cmp, cv = cur[sid]
        cost = agg[sid][1]
        avg = (cost / q) if q else None
        daychg = ea.day_change_pct(ctx.pl, sid, e)
        sx = ea.stock_xirr(txs, ctx.dividend_flows, sid, s, e, terminal_value=cv, terminal_date=e)
        stwr = ea.stock_twr(txs, ctx.pl, sid, s, e)
        flows = ea.stock_flows(txs, ctx.dividend_flows, sid, s, e)
        bx = ea.benchmark_xirr_for_flows(flows, idx_lookup, s, e)
        al = ea.alpha(sx, bx)
        weight = (cv / total_mv * 100.0) if (cv and total_mv > 0) else None
        current_rows.append({
            "Stock": security_name(sid, txs, holdings),
            "Sector": sector_map.get(sid) or "",
            "Qty": round(q, 2),
            "Avg Buy": round(avg, 2) if avg is not None else None,
            "CMP": round(cmp, 2) if cmp is not None else None,
            "Day Chg %": (None if daychg is None else round(daychg * 100.0, 2)),
            "Invested": round(cost, 2),
            "Current": round(cv, 2) if cv is not None else None,
            "Weight %": (None if weight is None else round(weight, 2)),
            "Flag": ("high" if (weight is not None and weight > 15) else ""),
            "Stock XIRR %": (None if sx is None else round(sx * 100.0, 2)),
            "Stock TWR %": (None if stwr is None else round(stwr * 100.0, 2)),
            "Alpha %": (None if al is None else round(al * 100.0, 2)),
        })

    sold_isins = set()
    for t in txs or []:
        if str(t.get("buy_sell") or "").strip().upper() == "SELL":
            sid = str(t.get("isin") or "").strip().upper()
            if sid:
                sold_isins.add(sid)
    exited_isins = [sid for sid in sold_isins if agg.get(sid, [0.0, 0.0])[0] <= 1e-6]

    exited_rows = []
    for sid in sorted(exited_isins):
        buys = []
        sells = []
        for t in txs or []:
            if str(t.get("isin") or "").strip().upper() != sid:
                continue
            try:
                dd = ea._to_date(ea._tx_date(t))
            except (TypeError, ValueError):
                continue
            if dd < s or dd > e:
                continue
            amt = abs(float(t.get("net_amount") or 0.0))
            side = str(t.get("buy_sell") or "").strip().upper()
            if side in ("BUY", "OPENING", "OPEN", "OPENING_POSITION"):
                buys.append((dd, amt))
            elif side == "SELL":
                sells.append((dd, amt))
        if not buys or not sells:
            continue
        first_buy = min(d for d, _ in buys)
        final_sell = max(d for d, _ in sells)
        if final_sell < first_buy:
            continue
        days = (final_sell - first_buy).days
        deployed = sum(a for _, a in buys)
        exit_val = sum(a for _, a in sells)
        divs = 0.0
        for d in ctx.dividend_flows or []:
            if str(d.get("security_id") or d.get("isin") or "").strip().upper() != sid:
                continue
            try:
                dd = ea._to_date(d.get("payment_date") or d.get("ex_date") or d.get("date"))
            except (TypeError, ValueError):
                continue
            if first_buy <= dd <= final_sell:
                divs += abs(float(d.get("gross") or d.get("amount") or 0.0))
        exit_total = exit_val + divs
        pnl = exit_total - deployed
        pnl_pct = (pnl / deployed * 100.0) if deployed else None
        rx = ea.stock_xirr(txs, ctx.dividend_flows, sid, first_buy, final_sell)
        rtwr = ea.stock_twr(txs, ctx.pl, sid, first_buy, final_sell)
        flows = ea.stock_flows(txs, ctx.dividend_flows, sid, first_buy, final_sell)
        bx = ea.benchmark_xirr_for_flows(flows, idx_lookup, first_buy, final_sell)
        al = ea.alpha(rx, bx)
        exited_rows.append({
            "Stock": security_name(sid, txs, holdings),
            "Sector": sector_map.get(sid) or "",
            "Holding Period": str(first_buy) + " to " + str(final_sell) + " (" + str(days) + "d)",
            "Deployed": round(deployed, 2),
            "Exit Value": round(exit_total, 2),
            "P&L": round(pnl, 2),
            "P&L %": (None if pnl_pct is None else round(pnl_pct, 2)),
            "Realized XIRR %": (None if rx is None else round(rx * 100.0, 2)),
            "Realized TWR %": (None if rtwr is None else round(rtwr * 100.0, 2)),
            "Alpha %": (None if al is None else round(al * 100.0, 2)),
        })

    return {"current": current_rows, "exited": exited_rows}
def _render_stock_attribution(ctx: AppContext) -> None:
    from datetime import date as _d

    import plotly.graph_objects as go

    from app.pages.portfolio import _period_bounds, _year_options
    from market_data.prices import get_index_tri
    from performance import equity_analytics as ea

    txs = ctx.txs
    f = ctx.filters
    st.markdown("#### Performance Visualization & Stock Attribution")

    opts = _year_options(txs, [], f)
    period_sel = st.session_state.get("eq_period", "Since inception")
    if period_sel not in opts:
        period_sel = "Since inception"
    p_start, p_end = _period_bounds(f, period_sel)
    valid = p_start is not None and p_end is not None and p_start <= p_end
    if not valid or not txs:
        st.caption("No equity data for the selected period.")
        return
    s = p_start if isinstance(p_start, _d) else _d.fromisoformat(str(p_start)[:10])
    e = p_end if isinstance(p_end, _d) else _d.fromisoformat(str(p_end)[:10])

    bench_map = {"Nifty 50": "NIFTY50TRI", "Nifty 500": "NIFTY500TRI"}
    bench_label = st.session_state.get("eq_benchmark", "Nifty 50")
    bench_id = bench_map.get(bench_label, "NIFTY50TRI")

    def _idx(d):
        try:
            return get_index_tri(bench_id, str(d)[:10], db_path=ctx.market_db_path)
        except Exception:  # noqa: BLE001
            return None

    st.caption("Following the Period and Benchmark selectors above. Period: " + str(s)[:10] + " to " + str(e)[:10] + " | Benchmark: " + bench_label + ".")

    viz_key = ("sec2_viz", tx_hash(txs), str(s)[:10], str(e)[:10], bench_id, getattr(f, "person_id", None), len(ctx.opening_positions or []))
    viz = st.session_state.get(viz_key)
    if viz is None:
        with st.spinner("Computing portfolio vs benchmark and calendar-year returns..."):
            port = ea.twr_index_series(txs, ctx.pl, s, e, ctx.opening_positions, base=100.0)
            def _ix50(dd):
                try:
                    return get_index_tri("NIFTY50TRI", str(dd)[:10], db_path=ctx.market_db_path)
                except Exception:  # noqa: BLE001
                    return None
            def _ix500(dd):
                try:
                    return get_index_tri("NIFTY500TRI", str(dd)[:10], db_path=ctx.market_db_path)
                except Exception:  # noqa: BLE001
                    return None
            n50 = ea.benchmark_index_series(_ix50, s, e, base=100.0)
            n500 = ea.benchmark_index_series(_ix500, s, e, base=100.0)
            cal = []
            for yy in range(s.year, e.year + 1):
                ys = max(_d(yy, 1, 1), s)
                ye = min(_d(yy, 12, 31), e)
                if ys > ye:
                    continue
                px = ea.portfolio_xirr(txs, ctx.corporate_actions, ctx.dividend_flows, ctx.pl, ys, ye, ctx.opening_positions)
                flows = ea.portfolio_flows(txs, ctx.dividend_flows, ys, ye)
                bx = ea.benchmark_xirr_for_flows(flows, _idx, ys, ye)
                cal.append({"year": str(yy), "portfolio": px, "benchmark": bx})
        viz = {"port": port, "n50": n50, "n500": n500, "cal": cal}
        st.session_state[viz_key] = viz

    port = viz["port"]
    n50 = viz["n50"]
    n500 = viz["n500"]
    cal = viz["cal"]

    viz_tabs = st.tabs(["Cumulative Growth vs Benchmark", "Calendar Year Returns"])
    with viz_tabs[0]:
        if not port:
            st.caption("No data for this period.")
        else:
            x = [p["date"] for p in port]
            py = [p["nav"] for p in port]
            m50 = {b["date"]: b["index"] for b in n50}
            m500 = {b["date"]: b["index"] for b in n500}
            y50 = [m50.get(dd) for dd in x]
            y500 = [m500.get(dd) for dd in x]
            msel = m50 if bench_id == "NIFTY50TRI" else m500
            ysel = [msel.get(dd) for dd in x]
            pct = [None if v is None else (v - 100.0) for v in py]
            spct = [None if v is None else (v - 100.0) for v in ysel]
            alp = [None if (a is None or b is None) else a - b for a, b in zip(pct, spct)]
            cdata = [[(None if pct[i] is None else round(pct[i], 2)), (None if alp[i] is None else round(alp[i], 2))] for i in range(len(x))]
            fig = go.Figure()
            fig.add_trace(go.Scatter(x=x, y=py, mode="lines", name="Direct Equity (base 100)", customdata=cdata, hovertemplate="%{x}<br>Direct Equity %{y:.1f} | ret %{customdata[0]:+.1f}% | alpha %{customdata[1]:+.1f}%<extra></extra>"))
            if any(v is not None for v in y50):
                fig.add_trace(go.Scatter(x=x, y=y50, mode="lines", name="Nifty 50 (base 100)", yaxis="y2", hovertemplate="%{x}<br>Nifty 50 %{y:.1f}<extra></extra>"))
            if any(v is not None for v in y500):
                fig.add_trace(go.Scatter(x=x, y=y500, mode="lines", name="Nifty 500 (base 100)", yaxis="y2", hovertemplate="%{x}<br>Nifty 500 %{y:.1f}<extra></extra>"))
            fig.update_layout(title="Cumulative growth vs benchmark (rebased to 100)", height=400, yaxis={"title": "Direct Equity (base 100)", "side": "left"}, yaxis2={"title": "Benchmarks (base 100)", "side": "right", "overlaying": "y"}, legend={"orientation": "h"}, margin={"t": 50, "b": 40, "l": 55, "r": 55}, hovermode="x unified", plot_bgcolor="rgba(0,0,0,0)")
            st.plotly_chart(fig, width="stretch")
            st.caption("Rebased to 100 at period start. Both Nifty 50 and Nifty 500 TRI shown. Hover portfolio for exact % return and Alpha vs the selected benchmark.")
    with viz_tabs[1]:
        if not cal:
            st.caption("No calendar-year data.")
        else:
            years = [c["year"] for c in cal]
            pvals = [None if c["portfolio"] is None else round(c["portfolio"] * 100.0, 2) for c in cal]
            bvals = [None if c["benchmark"] is None else round(c["benchmark"] * 100.0, 2) for c in cal]
            figb = go.Figure()
            figb.add_trace(go.Bar(x=years, y=pvals, name="Direct Equity XIRR", hovertemplate="%{x}<br>Portfolio %{y:.1f}%<extra></extra>"))
            figb.add_trace(go.Bar(x=years, y=bvals, name=bench_label + " (cash-flow matched)", hovertemplate="%{x}<br>" + bench_label + " %{y:.1f}%<extra></extra>"))
            figb.update_layout(barmode="group", title="Calendar-year return: portfolio vs " + bench_label, height=400, yaxis_title="Return % p.a.", xaxis_title="Year", legend={"orientation": "h"}, margin={"t": 50, "b": 40, "l": 55, "r": 20}, plot_bgcolor="rgba(0,0,0,0)")
            st.plotly_chart(figb, width="stretch")
            st.caption("Portfolio = XIRR per calendar year (mark-to-market at year end); Benchmark = identical cash-flows simulated into the index.")

    st.markdown("##### Stock-level Return Attribution")
    stock_key = ("sec2_stocks", tx_hash(txs), str(s)[:10], str(e)[:10], bench_id, getattr(f, "person_id", None), len(ctx.opening_positions or []))
    stocks = st.session_state.get(stock_key)
    if stocks is None:
        with st.spinner("Computing stock-level XIRR / TWR and benchmark alpha..."):
            stocks = _compute_stock_attribution(ctx, s, e, _idx)
        st.session_state[stock_key] = stocks

    stab = st.tabs(["Current Holdings", "Sold-Off Positions"])
    with stab[0]:
        ui.safe_dataframe(pd.DataFrame(stocks["current"]), empty_message="No current holdings for this period.")
    with stab[1]:
        ui.safe_dataframe(pd.DataFrame(stocks["exited"]), empty_message="No sold-off positions for this period.")


def _render_whatif_simulator(ctx: AppContext) -> None:
    from datetime import date as _d

    import plotly.graph_objects as go

    from market_data.prices import get_index_tri
    from performance import equity_analytics as ea

    txs = ctx.txs
    f = ctx.filters
    md = ctx.market_db_path
    ui.section("What-If & Backtesting Simulator", "Test a past decision against an alternative, or backtest two tickers head-to-head. Nothing is executed.")
    if not txs:
        st.info("No equity transactions available.")
        return

    smap = ea.build_symbol_map(md)
    isym = ea.isin_symbol_map(md)

    def _px_for(query):
        q = str(query or "").strip().upper()
        if q in ("NIFTY50", "NIFTY 50", "NIFTY50TRI"):
            return (lambda d: get_index_tri("NIFTY50TRI", str(d)[:10], db_path=md)), "Nifty 50"
        if q in ("NIFTY500", "NIFTY 500", "NIFTY500TRI"):
            return (lambda d: get_index_tri("NIFTY500TRI", str(d)[:10], db_path=md)), "Nifty 500"
        isin = ea.resolve_security(q, smap)
        if not isin:
            return None, None
        return (lambda d: ctx.pl(isin, d)), (isym.get(isin, q) or isin)

    def _px_db_direct(sid):
        from market_data.prices import get_stock_price

        def _f(d):
            try:
                return get_stock_price(sid, str(d)[:10], db_path=md, allow_last=True)
            except Exception:  # noqa: BLE001
                return None

        return _f

    def _px_fresh(query):
        q = str(query or "").strip().upper()
        if q in ("NIFTY50", "NIFTY 50", "NIFTY50TRI"):
            return (lambda d: get_index_tri("NIFTY50TRI", str(d)[:10], db_path=md)), "Nifty 50"
        if q in ("NIFTY500", "NIFTY 500", "NIFTY500TRI"):
            return (lambda d: get_index_tri("NIFTY500TRI", str(d)[:10], db_path=md)), "Nifty 500"
        isin = ea.resolve_security(q, smap)
        if not isin:
            return None, None
        return _px_db_direct(isin), (isym.get(isin, q) or isin)

    def _yahoo_symbol_for(isin):
        try:
            import json
            import urllib.parse
            import urllib.request

            url = "https://query1.finance.yahoo.com/v1/finance/search?q=" + urllib.parse.quote(str(isin)) + "&quotesCount=5"
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read().decode("utf-8", "ignore"))
            for quote in data.get("quotes", []) or []:
                sym = quote.get("symbol")
                if sym:
                    return str(sym)
        except Exception:  # noqa: BLE001
            return None
        return None

    def _import_price_history(isin, start, end, symbol_query=None):
        from market_data.prices import fetch_stock_prices, resolve_provider_symbol
        from market_data.repository import MarketDataStore

        sid = str(isin or "").strip().upper()
        if not sid:
            return {"ok": False, "fetched": 0, "key": sid, "error": "no ticker key for import"}
        is_isin = (sid.startswith("IN") and len(sid) == 12) or sid.startswith("INF")
        sym = None
        try:
            sym = resolve_provider_symbol(sid, db_path=md)
        except Exception:  # noqa: BLE001
            sym = None
        if not sym:
            sym = _yahoo_symbol_for(symbol_query or sid)
            if sym and is_isin:
                try:
                    MarketDataStore(md).upsert_security_symbol_map([{
                        "security_id": sid,
                        "symbol": sym,
                        "provider_symbol": sym,
                        "exchange": "NSE",
                        "provider": "yfinance",
                        "source": "auto-import",
                        "verification_status": "unverified",
                    }])
                except Exception:  # noqa: BLE001, S110
                    pass
        if not sym:
            return {"ok": False, "fetched": 0, "key": sid, "error": "could not determine a market symbol for " + sid}
        try:
            from datetime import timedelta as _td

            _fetch_start = (_d.fromisoformat(str(start)[:10]) - _td(days=15)).isoformat()
        except Exception:  # noqa: BLE001
            _fetch_start = str(start)[:10]
        res = fetch_stock_prices(sid, start=_fetch_start, end=str(end)[:10], db_path=md, symbol=sym, persist=True)
        n = int(res.get("rows_fetched") or 0)
        errs = res.get("errors") or []
        return {"ok": n > 0, "fetched": n, "symbol": sym, "key": sid, "error": (None if n > 0 else ("; ".join(str(e) for e in errs) or "no rows returned"))}

    def _isin_of(t):
        return str(t.get("isin") or t.get("security") or "").strip().upper()

    tabs = st.tabs(["Mode A: What If I Bought Stock B Instead?", "Mode B: Stock vs Stock Backtester"])
    with tabs[0]:
        st.caption("Replicate your exact buy/sell dates and rupee amounts in an alternative stock or ETF.")
        secs = ea.get_portfolio_securities(txs, isym)
        if not secs:
            st.info("No holdings securities found.")
        else:
            labels = [s["label"] for s in secs]
            c1, c2 = st.columns(2)
            with c1:
                pick = st.selectbox("Your stock", labels, key="wi_a_stock")
            with c2:
                alt_q = st.text_input("Alternative ticker", value="NIFTYBEES", key="wi_a_alt", help="e.g. NIFTYBEES, HDFCBANK, RELIANCE, TCS, ICICIBANK")
            sel = secs[labels.index(pick)]["isin"]
            alt_px, alt_label = _px_for(alt_q)
            if st.button("Simulate what-if", key="wi_a_run"):
                if alt_px is None:
                    _q0 = str(alt_q or "").strip()
                    if not _q0:
                        st.error("Enter an alternative ticker (symbol or ISIN).")
                    else:
                        _stx0 = [t for t in txs if _isin_of(t) == sel]
                        _ds0 = []
                        for _t in _stx0:
                            _dv = _t.get("date") or _t.get("trade_date") or _t.get("settlement_date")
                            if not _dv:
                                continue
                            try:
                                _ds0.append(_d.fromisoformat(str(_dv)[:10]))
                            except Exception:  # noqa: BLE001, S112
                                continue
                        _s0 = min(_ds0) if _ds0 else (f.start_date or _d(2004, 1, 1))
                        _e0 = f.end_date or _d.today()
                        st.session_state["wi_a_missing"] = {"alt_q": alt_q, "alt_label": alt_q, "alt_isin": None, "sel": sel, "sel_label": isym.get(sel, sel), "name": pick, "start": str(_s0)[:10], "end": str(_e0)[:10]}
                        st.session_state.pop("wi_a_res", None)
                else:
                    alt_isin = ea.resolve_security(alt_q, smap)
                    if alt_isin and str(alt_isin).strip().upper() == str(sel).strip().upper():
                        st.error("Actual and alternative must be different stocks. Pick another ticker.")
                    else:
                        stx = [t for t in txs if _isin_of(t) == sel]
                        if not stx:
                            st.warning("No transactions found for the selected stock.")
                        else:
                            with st.spinner("Simulating cash-flow matched opportunity cost..."):
                                res = ea.simulate_cashflow_matched(stx, lambda d: ctx.pl(sel, d), alt_px, f.end_date)
                            if res is None:
                                st.error("Simulation returned no results. Check price data availability.")
                            else:
                                _alt = res["alternative"]
                                _cur_sig = (str(sel), str(alt_q).strip().upper())
                                if _alt["deployed"] > 0 and _alt["units"] <= 1e-9:
                                    _tx_ds = []
                                    for _t in stx:
                                        _dv = _t.get("date") or _t.get("trade_date") or _t.get("settlement_date")
                                        if not _dv:
                                            continue
                                        try:
                                            _tx_ds.append(_d.fromisoformat(str(_dv)[:10]))
                                        except Exception:  # noqa: BLE001, S112
                                            continue
                                    _imp_start = min(_tx_ds) if _tx_ds else (f.start_date or _d(2004, 1, 1))
                                    _imp_end = f.end_date or _d.today()
                                    st.session_state["wi_a_missing"] = {"alt_q": alt_q, "alt_label": alt_label, "alt_isin": ea.resolve_security(alt_q, smap), "sel": sel, "sel_label": isym.get(sel, sel), "name": pick, "start": str(_imp_start)[:10], "end": str(_imp_end)[:10]}
                                    st.session_state.pop("wi_a_res", None)
                                else:
                                    st.session_state.pop("wi_a_missing", None)
                                    if _alt["deployed"] > 0 and _alt["value_end"] is None:
                                        st.warning(
                                            "Alternative '" + str(alt_label) + "' has no terminal price near " + str(f.end_date)[:10] +
                                            "; only realized proceeds are shown for it."
                                        )
                                    st.session_state["wi_a_res"] = {"res": res, "actual_label": isym.get(sel, sel), "alt_label": alt_label, "name": pick, "sig": _cur_sig}
            _amiss = st.session_state.get("wi_a_missing")
            if _amiss and not st.session_state.get("wi_a_res"):
                st.warning("Price history is missing for the alternative '" + str(_amiss["alt_label"]) + "' over your transaction window (" + str(_amiss["start"]) + " to " + str(_amiss["end"]) + "). Import it below to run the simulation.")
                if st.button("Import price history & run simulation", key="wi_a_import", type="primary"):
                    _key = _amiss.get("alt_isin") or str(_amiss.get("alt_q") or "").strip().upper()
                    with st.spinner("Fetching price history for " + str(_amiss["alt_label"]) + "..."):
                        _imp = _import_price_history(_key, _amiss["start"], _amiss["end"], symbol_query=_amiss.get("alt_q"))
                    if not _imp["ok"]:
                        st.error("Could not import price history for " + str(_amiss["alt_label"]) + ": " + str(_imp.get("error") or "unknown error") + ". You can add a symbol mapping in Data & Settings, then retry.")
                    else:
                        st.info("Imported " + str(_imp["fetched"]) + " rows for " + str(_amiss["alt_label"]) + " (" + str(_imp.get("symbol") or _key) + ").")
                        _alt_px2 = _px_db_direct(_imp.get("key") or _key)
                        _stx2 = [t for t in txs if _isin_of(t) == _amiss["sel"]]
                        with st.spinner("Re-running simulation..."):
                            _res2 = ea.simulate_cashflow_matched(_stx2, lambda d: ctx.pl(_amiss["sel"], d), _alt_px2, f.end_date)
                        if _res2 is None:
                            st.error("Simulation still returned no results after import.")
                        else:
                            _alt2 = _res2["alternative"]
                            if _alt2["deployed"] > 0 and _alt2["units"] <= 1e-9:
                                st.error("Alternative '" + str(_amiss["alt_label"]) + "' still has no usable price data after import; the provider may lack data for these dates.")
                            else:
                                st.session_state["wi_a_res"] = {"res": _res2, "actual_label": _amiss["sel_label"], "alt_label": _amiss["alt_label"], "name": _amiss["name"], "sig": (str(_amiss["sel"]), str(_amiss["alt_q"]).strip().upper())}
                                st.session_state.pop("wi_a_missing", None)
                                st.success("Price history imported. Showing simulation results below.")
            wi = st.session_state.get("wi_a_res")
            _sig = (str(sel), str(alt_q).strip().upper())
            if wi and wi.get("res") and wi.get("sig") != _sig:
                st.info("Selection changed since the last run \u2014 click 'Simulate what-if' to refresh the results for this ticker.")
                wi = None
            if wi and wi.get("res"):
                res = wi["res"]
                a = res["actual"]
                b = res["alternative"]
                cm1, cm2 = st.columns(2)
                for col, lbl, m in ((cm1, "Actual: " + wi["actual_label"], a), (cm2, "Alternative: " + wi["alt_label"], b)):
                    with col:
                        st.markdown("**" + lbl + "**")
                        st.metric("Total Invested", inr(m["deployed"]))
                        _ve = m["value_end"]
                        _ve_disp = inr(_ve) if _ve is not None else "N/A"
                        st.metric("Final Value (Held)", _ve_disp)
                        st.metric("Realized (Sold)", inr(m["realized"]))
                        if m["deployed"] > 0 and _ve is None:
                            st.caption("\u26a0 Price data unavailable for this ticker near the end date, so holding value can't be computed.")
                        elif m["deployed"] > 0 and _ve <= 0:
                            if m["realized"] > 0:
                                st.caption("\u26a0 No current holding (position fully sold by end date). Realized (Sold) shows exit proceeds.")
                            else:
                                st.caption("\u26a0 No units bought (no usable prices on transaction dates) and nothing realized.")
                        st.metric("P&L (Realized+Unrealized)", inr(m["total_pnl"]))
                        st.metric("P&L %", fmt_pct(m["pnl_pct"]) if m["pnl_pct"] is not None else "N/A")
                        st.metric("XIRR", fmt_pct(m["xirr"]) if m["xirr"] is not None else "N/A")
                        st.metric("Max Drawdown", fmt_pct(m["max_drawdown"]))
                diff = (a["total_pnl"] or 0.0) - (b["total_pnl"] or 0.0)
                if diff >= 0:
                    st.success("You gained +" + inr(diff) + " more by choosing " + wi["actual_label"] + " over " + wi["alt_label"] + ".")
                else:
                    st.warning("You lost " + inr(-diff) + " by choosing " + wi["actual_label"] + " instead of " + wi["alt_label"] + ".")
                aser = a["series"]; bser = b["series"]
                bmap = {d: v for d, v in bser}
                xs = [d for d, _ in aser]
                ya = [v for _, v in aser]
                yb = [bmap.get(d) for d in xs]
                fig = go.Figure()
                fig.add_trace(go.Scatter(x=xs, y=ya, mode="lines", name="Actual: " + wi["actual_label"]))
                fig.add_trace(go.Scatter(x=xs, y=yb, mode="lines", name="Alternative: " + wi["alt_label"]))
                fig.update_layout(title="Position value over holding timeline", yaxis_title="Value (INR)", height=380, legend={"orientation": "h"}, margin={"t": 50, "b": 40, "l": 55, "r": 20}, plot_bgcolor="rgba(0,0,0,0)")
                st.plotly_chart(fig, width="stretch")
    with tabs[1]:
        st.caption("Backtest two tickers head-to-head (stocks or Nifty 50/500) over a custom window.")
        base_bench = st.session_state.get("eq_benchmark", "Nifty 50")
        c1, c2 = st.columns(2)
        with c1:
            tq_a = st.text_input("Ticker A", value="RELIANCE", key="wi_b_a", help="symbol or ISIN, e.g. RELIANCE, HDFCBANK, TCS, NIFTY50")
        with c2:
            tq_b = st.text_input("Ticker B", value=base_bench, key="wi_b_b", help="symbol, ISIN, or NIFTY50/NIFTY500")
        pc1, pc2, pc3, pc4 = st.columns(4)
        today = _d.today()
        if st.session_state.get("wi_b_preset") is None:
            st.session_state["wi_b_preset"] = "5Y"

        def _preset_start(p, base_end):
            if p == "Max":
                return f.start_date or _d(2004, 1, 1)
            yrs = int(p[0])
            return _d(base_end.year - yrs, base_end.month, min(base_end.day, 28))

        _clicked = None
        if pc1.button("1Y", key="wi_p1"): _clicked = "1Y"
        if pc2.button("3Y", key="wi_p3"): _clicked = "3Y"
        if pc3.button("5Y", key="wi_p5"): _clicked = "5Y"
        if pc4.button("Max", key="wi_pmax"): _clicked = "Max"
        if _clicked:
            st.session_state["wi_b_preset"] = _clicked

        preset = st.session_state.get("wi_b_preset", "5Y")
        _base_end = f.end_date or today
        # A preset button was pressed: push the recomputed window into the date widgets.
        # (st.date_input ignores value= once its key is in session_state, so we must sync here.)
        if _clicked:
            st.session_state["wi_b_end"] = _base_end
            st.session_state["wi_b_start"] = _preset_start(preset, _base_end)
        if "wi_b_end" not in st.session_state:
            st.session_state["wi_b_end"] = _base_end
        if "wi_b_start" not in st.session_state:
            st.session_state["wi_b_start"] = _preset_start(preset, st.session_state["wi_b_end"])

        dc1, dc2 = st.columns(2)
        with dc1:
            d_start = st.date_input("Start date", key="wi_b_start")
        with dc2:
            d_end = st.date_input("End date", key="wi_b_end")
        sc1, sc2 = st.columns(2)
        with sc1:
            strat = st.radio("Strategy", ["Lump Sum", "Monthly SIP"], horizontal=True, key="wi_b_strat")
        with sc2:
            default_amt = 100000.0 if strat == "Lump Sum" else 10000.0
            amt = st.number_input("Amount (INR)", min_value=1000.0, value=default_amt, step=5000.0, key="wi_b_amt")
        if st.button("Run backtest", key="wi_b_run"):
            px_a, lab_a = _px_for(tq_a)
            px_b, lab_b = _px_for(tq_b)
            if px_a is None or px_b is None:
                _bad = [t for t, px in ((tq_a, px_a), (tq_b, px_b)) if px is None]
                st.error("Could not resolve ticker(s): " + ", ".join(str(b) for b in _bad) + ". Use a symbol (e.g. RELIANCE), an ISIN, or NIFTY50/NIFTY500.")
            elif d_start >= d_end:
                st.error("Start date (" + str(d_start) + ") must be before end date (" + str(d_end) + "). Adjust the dates or pick a preset.")
            else:
                with st.spinner("Running backtest..."):
                    if strat == "Lump Sum":
                        ra = ea.simulate_lump_sum(amt, px_a, d_start, d_end)
                        rb = ea.simulate_lump_sum(amt, px_b, d_start, d_end)
                    else:
                        ra = ea.simulate_sip(amt, px_a, d_start, d_end)
                        rb = ea.simulate_sip(amt, px_b, d_start, d_end)
                    cy_a = ea.calendar_year_returns(px_a, d_start, d_end)
                    cy_b = ea.calendar_year_returns(px_b, d_start, d_end)
                if ra is None or rb is None:
                    _fails = []
                    if ra is None:
                        _fails.append((tq_a, lab_a, ea.resolve_security(tq_a, smap)))
                    if rb is None:
                        _fails.append((tq_b, lab_b, ea.resolve_security(tq_b, smap)))
                    st.session_state["wi_b_missing"] = {"fails": _fails, "tq_a": tq_a, "tq_b": tq_b, "lab_a": lab_a, "lab_b": lab_b, "strat": strat, "amt": amt, "start": str(d_start), "end": str(d_end)}
                    st.session_state.pop("wi_b_res", None)
                else:
                    st.session_state.pop("wi_b_missing", None)
                    st.session_state["wi_b_res"] = {"a": ra, "b": rb, "la": lab_a, "lb": lab_b, "cya": cy_a, "cyb": cy_b, "strat": strat, "start": str(d_start), "end": str(d_end)}
        _miss = st.session_state.get("wi_b_missing")
        if _miss and not st.session_state.get("wi_b_res"):
            _labels = ", ".join(str(f[1]) for f in _miss["fails"])
            st.warning("Price history is missing for " + _labels + " over " + str(_miss["start"]) + " to " + str(_miss["end"]) + ". Import it below to run the backtest.")
            if st.button("Import price history & run backtest", key="wi_b_import_all", type="primary"):
                _logs = []
                _all_ok = True
                for _tq, _lab, _isin in _miss["fails"]:
                    with st.spinner("Fetching price history for " + str(_lab) + "..."):
                        _imp = _import_price_history(_isin, _miss["start"], _miss["end"])
                    if _imp["ok"]:
                        _logs.append("Imported " + str(_imp["fetched"]) + " rows for " + str(_lab) + " (" + str(_imp.get("symbol") or _isin) + ")")
                    else:
                        _all_ok = False
                        _logs.append("Could not import " + str(_lab) + ": " + str(_imp.get("error") or "unknown error"))
                for _l in _logs:
                    st.info(_l)
                if _all_ok:
                    _pxa2, _la2 = _px_fresh(_miss["tq_a"])
                    _pxb2, _lb2 = _px_fresh(_miss["tq_b"])
                    _s = _d.fromisoformat(str(_miss["start"]))
                    _e = _d.fromisoformat(str(_miss["end"]))
                    if _pxa2 is None or _pxb2 is None:
                        st.error("Could not resolve one of the tickers after import.")
                    else:
                        if _miss["strat"] == "Lump Sum":
                            _ra = ea.simulate_lump_sum(_miss["amt"], _pxa2, _s, _e)
                            _rb = ea.simulate_lump_sum(_miss["amt"], _pxb2, _s, _e)
                        else:
                            _ra = ea.simulate_sip(_miss["amt"], _pxa2, _s, _e)
                            _rb = ea.simulate_sip(_miss["amt"], _pxb2, _s, _e)
                        _cya = ea.calendar_year_returns(_pxa2, _s, _e)
                        _cyb = ea.calendar_year_returns(_pxb2, _s, _e)
                        if _ra is not None and _rb is not None:
                            st.session_state["wi_b_res"] = {"a": _ra, "b": _rb, "la": _la2, "lb": _lb2, "cya": _cya, "cyb": _cyb, "strat": _miss["strat"], "start": str(_miss["start"]), "end": str(_miss["end"])}
                            st.session_state.pop("wi_b_missing", None)
                            st.success("Price history imported. Showing backtest results below.")
                        else:
                            _still = []
                            if _ra is None:
                                _still.append((_miss["tq_a"], _la2, ea.resolve_security(_miss["tq_a"], smap)))
                            if _rb is None:
                                _still.append((_miss["tq_b"], _lb2, ea.resolve_security(_miss["tq_b"], smap)))
                            _miss["fails"] = _still
                            st.session_state["wi_b_missing"] = _miss
                            st.warning("Still missing price data for " + ", ".join(str(f[1]) for f in _still) + " after import; the provider may lack data for this range.")
        wb = st.session_state.get("wi_b_res")
        if wb and wb.get("a") and wb.get("b"):
            ra, rb = wb["a"], wb["b"]
            def _bw(cy):
                vals = [c["return"] for c in cy]
                if not vals:
                    return None, None, None
                best = max(cy, key=lambda c: c["return"])
                worst = min(cy, key=lambda c: c["return"])
                return best["year"], best["return"], worst
            def _bwret(cy):
                if not cy:
                    return None, None
                b = max(cy, key=lambda c: c["return"])
                w = min(cy, key=lambda c: c["return"])
                return (b["year"] + " (" + fmt_pct(b["return"]) + ")"), (w["year"] + " (" + fmt_pct(w["return"]) + ")")
            ba, wa = _bwret(wb["cya"])
            bb, wb2 = _bwret(wb["cyb"])
            def _fmt(v, pct=False):
                if v is None:
                    return "N/A"
                return fmt_pct(v) if pct else inr(v)
            rows = [
                {"Metric": "Total Invested", wb["la"]: _fmt(ra["invested"]), wb["lb"]: _fmt(rb["invested"])},
                {"Metric": "Final Value", wb["la"]: _fmt(ra["value_end"]), wb["lb"]: _fmt(rb["value_end"])},
                {"Metric": "Absolute Return", wb["la"]: _fmt(ra["abs_return"], True), wb["lb"]: _fmt(rb["abs_return"], True)},
                {"Metric": "XIRR / CAGR", wb["la"]: _fmt(ra["xirr"], True), wb["lb"]: _fmt(rb["xirr"], True)},
                {"Metric": "Max Drawdown", wb["la"]: _fmt(ra["max_drawdown"], True), wb["lb"]: _fmt(rb["max_drawdown"], True)},
                {"Metric": "Best Calendar Year", wb["la"]: (ba or "N/A"), wb["lb"]: (bb or "N/A")},
                {"Metric": "Worst Calendar Year", wb["la"]: (wa or "N/A"), wb["lb"]: (wb2 or "N/A")},
            ]
            ui.safe_dataframe(pd.DataFrame(rows))
            sa = ra["series"]; sb = rb["series"]
            bmap = {d: v for d, v in sb}
            xs = [d for d, _ in sa]
            ya = [v for _, v in sa]
            yv = [bmap.get(d) for d in xs]
            invest = [ra["invested"] for _ in xs]
            fig = go.Figure()
            fig.add_trace(go.Scatter(x=xs, y=invest, mode="lines", name="Invested", line={"dash": "dot"}))
            fig.add_trace(go.Scatter(x=xs, y=ya, mode="lines", name=wb["la"]))
            fig.add_trace(go.Scatter(x=xs, y=yv, mode="lines", name=wb["lb"]))
            fig.update_layout(title="Growth of capital: " + wb["la"] + " vs " + wb["lb"], yaxis_title="Value (INR)", height=400, legend={"orientation": "h"}, margin={"t": 50, "b": 40, "l": 55, "r": 20}, plot_bgcolor="rgba(0,0,0,0)")
            st.plotly_chart(fig, width="stretch")


def _inr_indian(n) -> str:
    """Format an integer with Indian digit grouping (e.g. 250000 -> '2,50,000')."""
    try:
        s = str(round(float(n)))
    except (TypeError, ValueError):
        return str(n)
    if len(s) <= 3:
        return s
    head, tail = s[:-3], s[-3:]
    parts = []
    while len(head) > 2:
        parts.insert(0, head[-2:])
        head = head[:-2]
    if head:
        parts.insert(0, head)
    return ",".join(parts) + "," + tail


def _fmt_inr(value) -> str:
    """Render a rupee amount with Indian grouping, e.g. 1368260 -> '₹13,68,260'."""
    if value is None:
        return "N/A"
    try:
        return f"₹{_inr_indian(round(float(value)))}"
    except (TypeError, ValueError):
        return str(value)


def _fmt_pct(value) -> str:
    """Render a percentage already expressed in percent units (e.g. 13.66 -> '13.66%')."""
    if value is None:
        return "N/A"
    try:
        return f"{float(value):.2f}%"
    except (TypeError, ValueError):
        return str(value)


def _fmt_ratio(value) -> str:
    """Render a ratio to two decimals (e.g. 1.2345 -> '1.23')."""
    if value is None:
        return "N/A"
    try:
        return f"{float(value):.2f}"
    except (TypeError, ValueError):
        return str(value)


def _max_drawdown_of(values) -> float:
    """Max peak-to-trough drawdown (fraction) of a value series; 0.0 if flat/missing."""
    peak = float("-inf")
    mdd = 0.0
    for v in values or []:
        try:
            v = float(v)
        except (TypeError, ValueError):
            continue
        if math.isnan(v):
            continue
        peak = max(peak, v)
        if peak > 0:
            mdd = max(mdd, (peak - v) / peak)
    return mdd


def _actual_ledger_metrics(txs, price_lookup, dividend_flows, corporate_actions,
                           opening_positions, start, end) -> dict | None:
    """Real-ledger Direct Equity metrics over ``[start, end]`` (actual cashflows).

    Uses the real transaction ledger (buys/sells/dividends/opening positions) to
    compute money-weighted XIRR, ending holdings value, Max Drawdown on the
    reconstructed value series, and a Return / Drawdown ratio. Returns ``None``
    when the ledger can't be valued.
    """
    from datetime import date as _dt

    from performance import xirr as px

    try:
        sd = _dt.fromisoformat(str(start)[:10])
        ed = _dt.fromisoformat(str(end)[:10])
    except (TypeError, ValueError):
        return None
    try:
        res = px.calculate_portfolio_xirr(
            txs, actions=corporate_actions, dividends=dividend_flows,
            price_lookup=price_lookup, start_date=sd, end_date=ed,
            opening_positions=opening_positions,
        )
    except Exception:  # noqa: BLE001
        return None
    flows = res.get("cashflows") or []
    if not flows:
        return None
    invested = sum(-a for _d, a, _k in flows if a < 0)
    proceeds = sum(a for _d, a, k in flows if a > 0 and k != "terminal_value")
    terminal = sum(a for _d, a, k in flows if k == "terminal_value")
    try:
        series = px.portfolio_value_series(
            txs, price_lookup=price_lookup, start_date=sd, end_date=ed,
            opening_positions=opening_positions,
        )
    except Exception:  # noqa: BLE001
        series = []
    if terminal <= 0 and series:
        terminal = series[-1][1]
    total_back = proceeds + terminal
    total_return = (total_back / invested - 1.0) if invested > 0 else None
    mdd = _max_drawdown_of([v for _d, v in series])
    if mdd > 0:
        rd_ratio = (total_return / mdd) if total_return is not None else None
    elif total_return is not None and total_return > 0:
        rd_ratio = total_return
    else:
        rd_ratio = 0.0 if total_return is not None else None
    xirr = res.get("xirr")
    net_invested = invested - proceeds
    return {
        "invested": round(invested, 2),
        "gross_invested": round(invested, 2),
        "realized_sells": round(proceeds, 2),
        "net_invested": round(net_invested, 2),
        "final_value": round(terminal, 2),
        "post_tax_xirr_pct": round(xirr * 100.0, 2) if xirr is not None else None,
        "pre_tax_xirr_pct": round(xirr * 100.0, 2) if xirr is not None else None,
        "max_drawdown_pct": round(mdd * 100.0, 2),
        "return_drawdown_ratio": round(rd_ratio, 4) if rd_ratio is not None else None,
        "taxes_paid": 0.0,
        "friction_paid": 0.0,
        "trade_count": sum(1 for _d, a, k in flows if k in ("buy", "sell")),
    }


def _stage4_playbook_markdown(live: dict) -> str:
    """Build the full Strategy Playbook markdown with live-synced parameters."""
    trim_aer = live.get("trim_aer", 2.20)
    stop_mult = live.get("stop_mult", 1.5)
    min_mv = live.get("min_mv", 200000)
    bench = live.get("bench_xirr", 0.12)
    budget = live.get("budget", 200000)
    base_unit_sip = live.get("base_unit_sip", 10000)
    inc_max = live.get("inc_max", 100000)
    inc_days = live.get("inc_days", 180)
    inc_gtt = live.get("inc_gtt", 0.60)
    gtt_warn = live.get("gtt_warn", 0.10)
    max_weight_pct = live.get("max_weight_pct", 8.0)  # noqa: F841
    L = []
    L.append("# Strategy Playbook & Rulebook — Direct Equity")
    L.append("")
    L.append(f"_Live parameters: Profit-Trim AER {trim_aer:.2f}x · Vol Stop-Loss {stop_mult:.1f}x · "
             f"Min Trim Size ₹{_inr_indian(min_mv)} · Benchmark XIRR {bench * 100:.0f}% · "
             f"Base Unit SIP ₹{_inr_indian(base_unit_sip)} · Max Monthly Ceiling ₹{_inr_indian(budget)}_")
    L.append("")
    L.append("## 1. Core Philosophy & Monthly Cadence")
    L.append("Once-a-month review (~15 minutes) before deploying the monthly SIPs, using 100% "
             "mathematical formulas (zero manual stock bucketing) computed locally from daily "
             "Adjusted Close prices.")
    L.append("")
    L.append("## 2. New SIP Incubation Gate (Protecting the first SIPs)")
    L.append(f"Any stock with Holding Age < {inc_days} days AND (Invested Cost < ₹{_inr_indian(inc_max)} OR Holding Age < 180 days) stays "
             "in **Incubation Mode**.")
    L.append("- A stock held over 1 year (365+ days) can NEVER re-enter Incubation Mode — even if partial sells drop its remaining cost below ₹1,00,000 — so old stub positions go through LAGGARD_EXIT / hard-stop evaluation instead of fresh SIPs.")
    L.append("- Locked at **1.0x** base SIP for rupee-cost averaging; profit trims & laggard exits are suppressed.")
    L.append(f"- Protected solely by a **{int((1 - inc_gtt) * 100)}% Catastrophe Circuit Breaker** "
             f"(Avg Buy Price × {inc_gtt:.2f}).")
    L.append("")
    L.append(f"## 3. Monthly SIP Deployment - Bottom-Up Conviction Sizing (Base Unit SIP Rs {_inr_indian(base_unit_sip)})")
    L.append("All-weather discipline (never chase vertical peaks). Each stock lands in one lane from its 200-DMA distance and AER. SIPs are sized bottom-up; the monthly budget is a MAXIMUM ceiling, not a target:")
    L.append(f"- **Lane 1 (2.5x Resting Winner)** - 0% to +15% above 200-DMA, XIRR > Bench + 10%, AER < 1.30: double up on proven winners resting -> Rs {_inr_indian(base_unit_sip * 2.5)}.")
    L.append(f"- **Lane 2 (1.0x Cruising / Incubating Healthy)** - 0% to +30% above 200-DMA and AER >= 0.85: steady accumulation -> Rs {_inr_indian(base_unit_sip)}.")
    L.append(f"- **Lane 2b (0.5x Incubating - Below 200-DMA or >+30% Run-Up)** - trend not confirmed -> Rs {_inr_indian(base_unit_sip * 0.5)}.")
    L.append(f"- **Lane 3 (0.0x Run-Up / Concentration-Trim Pause)** - more than +30% above 200-DMA OR an active concentration-trim signal (AER >= {trim_aer:.2f}x, cap-tier weight threshold met); a {int(live.get('trim_cooldown_days', 90))}-day cooldown suppresses selling but keeps the SIP paused.")
    L.append("- **Lane 4 (0.0x Broken Trend)** - below 200-DMA OR AER < 0.85: freeze SIPs, verify GTT, exit 100% only on GTT or AER <= 0.50.")
    L.append("**Ceiling, not a target:** if fewer stocks qualify, your natural total drops (e.g. Rs 1,05,000) and the unspent balance stays in cash. Only if the natural total exceeds the ceiling do we scale down graduated stocks proportionally. Every SIP is an exact Rs 5,000 multiple, capped at Rs 65,000 per stock.")
    L.append("## 4. The 4-Tier Sell & Profit-Booking Ladder (Priority Order)")
    L.append(f"**Priority 1 — Hard Volatility Stop-Loss (100% Exit):** Invested ≥ ₹1,50,000 AND "
             f"(CMP ≤ Avg Buy × (1 − StopLoss%) where StopLoss% = clamp({stop_mult:.1f}×AnnualVol, 20%, 45%), "
             "OR AER ≤ 0.50). Always exit 100% in one go (no partial stop-loss exits). The Auto GTT Stop-Loss "
             "Trigger = **max(Cost Floor, Trailing Peak Floor)**: once a winner is ≥ +100% (2.0x) over avg cost, the GTT "
             "ratchets up to Peak × (1 − clamp(1.5×AnnualVol, 35%, 45%)) to protect profits; otherwise it sits at "
             "the Cost Floor = Avg Buy × (1 − StopLoss%).")
    L.append("**Priority 2 — Trend-Break Profit Lock (50% Exit):** AER ≥ 1.30 AND CMP < 50-DMA × 0.95 "
             "(confirmed 5% break below 50-DMA) to lock in gains before a full reversal.")
    L.append(f"**Priority 3 — Concentration Trim (Reset to 1.40×):** AER ≥ {trim_aer:.2f} "
             f"(Market Weight > {trim_aer:.2f}× Cost Weight), Market Value ≥ ₹{_inr_indian(min_mv)}, and XIRR > 25%. "
             "Trim just enough shares (FIFO, LTCG > 365 days first, to minimize tax) to bring Market Weight "
             "back to 1.40× Cost Weight.")
    L.append("**Priority 4 — Opportunity-Cost Laggard Exit:** Flags non-incubating stocks held > 365 days "
             "in the Bottom 5 with Efficiency Score < 0 and CMP < 200-DMA for review & reallocation.")
    L.append("")
    L.append("## 5. Warning Level Protocol (3-Step Checklist)")
    L.append(f"Triggers when a stock is frozen at 0.0x by a **Trend Freeze** (CMP < 200-DMA or AER < 0.85) OR sits "
             f"within {int(gtt_warn * 100)}% of its GTT stop. Run-up and concentration-trim pauses are hold-winner "
             "states, not trend warnings.")
    L.append("1. **Do Not Sell Existing Shares Yet** (avoid false-alarm whipsaws).")
    L.append("2. **Pause Fresh SIPs (0.0x)** and redirect capital to winners.")
    L.append("3. **Verify Active Broker GTT Order & 2-Minute Thesis Check** — exit 100% immediately only "
             "if there is a permanent governance, fraud, or severe financial/NBFC red flag.")
    L.append("")
    L.append("## 6. Laggard Exit (LAGGARD_EXIT) — 2-Minute Decision Filter")
    L.append("LAGGARD_EXIT is a **Priority 4 Review Flag**, not an automatic panic sell — eliminate dead money:")
    L.append("- **Hold (keep SIP at 0.0x):** Quarterly YoY Revenue/Profit growth still > 15% "
             "(business is compounding; valuation is just cooling off).")
    L.append("- **Exit 100% & Reallocate:** Quarterly YoY Revenue/Profit growth stalled < 10% for 2 consecutive quarters.")
    L.append("- **Tax-Loss Harvesting Bonus:** Prefer exiting stagnant laggards sitting at a loss during Feb–March "
             "to offset realized LTCG/STCG taxes from AER ≥ 2.20x profit trims.")
    L.append("")
    L.append("## 7. Staggered Cash Redeployment Playbook")
    L.append("Deploy cash freed up from HARD_STOP_LOSS, CONCENTRATION_TRIM, or LAGGARD_EXIT:")
    L.append("1. **No Lump-Sum Chasing:** Park net proceeds immediately in a Liquid Fund / LIQUIDBEES.")
    L.append(f"2. **Expand the Max Monthly Ceiling:** Harvested cash from trims/exits increases your Max Monthly Budget Ceiling (currently \u20b9{_inr_indian(budget)}) so active Lane 1 (2.5x) winners keep compounding and new incubating starters - Lane 2 (\u20b910,000 healthy) or Lane 2b (\u20b95,000 below-200-DMA / >+30% run-up) - receive their full tranche.")
    L.append("3. **SIP-First Deployment:** Route the enlarged ceiling into bottom-up conviction SIPs first; only deploy residual cash above the ceiling as lump sum into Liquid Fund / LIQUIDBEES.")
    L.append("4. **New Replacement Exception:** Up to \u20b950,000 starter deployment + \u20b910,000 monthly SIPs until reaching the \u20b91,00,000 incubation graduation mark.")
    L.append("5. **Permanent Lockout vs Trend-Reclaim Re-Entry:** After a **HARD_STOP_LOSS** (GTT trigger or AER \u2264 0.50) the stock is **permanently locked out** \u2014 never re-entered for the rest of the simulation, mirroring real-life discipline on broken stories (e.g. Yes Bank, PI Industries). Only a **LAGGARD_EXIT** (90-day cooling-off) may reopen \u2014 and only on a confirmed Golden-Cross uptrend reclaim (**CMP > 200-DMA AND 50-DMA > 200-DMA**), never merely on price alone.")
    L.append("")
    L.append("6. **3-Month Staggered Redeployment:** Redeploy post-sale proceeds into eligible Lane 1 (2.5x) / Lane 2 (1.0x) uptrending stocks in 3 equal monthly tranches over 3 months, respecting the Rs 2,00,000 monthly ceiling and cash >= 0.")
    L.append("")
    L.append("## 8. Exclusions & Watchlist Hygiene")
    L.append("Toggle non-equity holdings (e.g. NCDs) and stocks marked for exit to **Excluded** in Stage 4C. Excluded stocks receive \u20b90 SIP, are removed from the equity AER denominator, and keep their historical XIRR intact.")
    L.append("")
    L.append("_Tax refs: LTCG 12.5% above ₹1.25L annual exemption; STCG 20%. Advisory only — verify with your CA._")
    return "\n".join(L)


def _render_playbook_panel(live: dict) -> None:
    """Render the scrollable playbook inside a popover/dialog with copy + download."""
    md = _stage4_playbook_markdown(live)
    st.download_button("📋 Copy Rulebook as Markdown", data=md.encode("utf-8"),
                       file_name="strategy_playbook.md", mime="text/markdown", key="s4d_copy_md")
    st.markdown(md)
    with st.expander("View raw Markdown (copy text)"):
        st.code(md, language="markdown")


def _stage4_unified_sip_allocate(
    rows,
    watchlist_entries,
    base_unit_sip: float,
    max_budget_ceiling: float,
    max_single_stock_sip: float | None = None,
    granularity: float = 1000.0,
) -> dict:
    from performance import stage4_signals as s4
    """Unify graduated + eligible incubating SIP demand into one pro-rata pool.

    Every eligible incubating stock (< Rs 1,00,000 invested, not paused / excluded)
    is treated as a standard 1.0x base-unit holding. Graduated holdings keep their
    own lane multiplier. When the combined natural SIP demand exceeds the ceiling,
    the exact pro-rata scale factor is applied to every stock (graduated + incubating).
    """

    ceiling = max(0.0, float(max_budget_ceiling or 0.0))
    base = max(0.0, float(base_unit_sip or 0.0))
    gran = float(granularity) if granularity and granularity > 0 else 0.0
    cap = float(max_single_stock_sip or 0.0)
    run_up_limit = float(getattr(s4, "SIP_RUN_UP_DMA_DISTANCE", 0.30) or 0.30) or 0.30
    inc_max_invested = float(getattr(s4, "INCUBATION_MAX_INVESTED", 100000.0) or 100000.0) or 100000.0

    def _snap(v) -> float:
        return math.floor(float(v) / gran) * gran if gran else float(v)

    def _cap(v: float) -> float:
        if cap and cap > 0:
            return min(float(v), (math.floor(cap / gran) * gran) if gran else cap)
        return float(v)

    candidates: list[dict] = []
    seen: set[str] = set()

    def _key(r: dict) -> str:
        for k in ("security_id", "ticker", "nse_ticker", "isin", "symbol"):
            v = r.get(k)
            if v:
                return str(v).strip().upper()
        return ""

    def _add(r: dict, stage: str) -> None:
        k = _key(r)
        if k and k in seen:
            return
        if k:
            seen.add(k)
        c = dict(r)
        if stage == "Incubating":
            c["security_id"] = str(c.get("security_id") or c.get("ticker") or c.get("nse_ticker") or c.get("isin") or c.get("symbol") or "")
        c["stage"] = stage
        excluded = bool(c.get("excluded") or c.get("is_excluded") or c.get("exclude") or False)
        if stage == "Incubating":
            c["incubation"] = True
            invested = float(c.get("invested_cost") or 0.0)
            dist = c.get("dma200_distance_pct")
            dist_val = float(dist) if dist is not None else None
            eligible = (
                not excluded
                and not bool(c.get("missing"))
                and invested < inc_max_invested
                and dist_val is not None
                and dist_val >= 0.0
                and dist_val <= run_up_limit
            )
            mult = 1.0 if eligible else 0.0
            c["excluded"] = excluded
            c["sip_multiplier"] = mult
            c["natural_sip"] = _cap(_snap(mult * base)) if mult > 0 else 0.0
            c["sip_reason"] = c.get("sip_reason") or (
                "Incubating (< ₹1L) – Healthy trend" if eligible else "Incubating (< ₹1L) – Paused / Excluded"
            )
        else:
            c["incubation"] = False
            c["excluded"] = excluded
            mult = 0.0 if excluded else float(c.get("sip_multiplier") or 0.0)
            c["sip_multiplier"] = mult
            c["natural_sip"] = _cap(_snap(mult * base)) if mult > 0 else 0.0
        candidates.append(c)

    for r in rows or []:
        _add(r, "Incubating" if r.get("incubation") else "Graduated")
    for e in watchlist_entries or []:
        _add(e, "Incubating")

    total_natural = sum(float(c.get("natural_sip") or 0.0) for c in candidates)
    scaled_down = False
    if total_natural > ceiling and total_natural > 0:
        scale = ceiling / total_natural
        for c in candidates:
            natural = float(c.get("natural_sip") or 0.0)
            scaled = _cap(_snap(natural * scale)) if natural > 0 else 0.0
            c["recommended_sip_rupees"] = scaled
            cmp_val = float(c.get("cmp") or 0.0)
            c["est_shares"] = int(scaled // cmp_val) if cmp_val > 0 else 0
        allocated = sum(float(c.get("recommended_sip_rupees") or 0.0) for c in candidates)
        scaled_down = True
    else:
        for c in candidates:
            c["recommended_sip_rupees"] = float(c.get("natural_sip") or 0.0)
            cmp_val = float(c.get("cmp") or 0.0)
            c["est_shares"] = int(float(c.get("recommended_sip_rupees") or 0.0) // cmp_val) if cmp_val > 0 else 0
        allocated = total_natural

    parked_cash = max(0.0, ceiling - allocated)
    return {
        "rows": candidates,
        "deployable_budget": ceiling,
        "natural_total_sip": total_natural,
        "total_allocated": allocated,
        "parked_cash": parked_cash,
        "unspent_budget": parked_cash,
        "scaled_down": scaled_down,
        "all_frozen": allocated <= 0,
        "carry_forward_cash": 0.0,
    }


@st.cache_data(show_spinner="Evaluating Stage 4 signals over Adjusted-Close history...")
def _eval_s4_rows_cached(
    review_day: str,
    transaction_hash: str,
    as_of_str: str,
    selected_person_id: int | None,
    trim_aer: float,
    stop_mult: float,
    min_mv: int,
    bench_xirr: float,
    opening_len: int,
    active_isins: tuple[str, ...],
    _txs,
    _px,
    _as_of,
    _dividend_flows,
    _opening_positions,
    excluded_tickers: frozenset[str] = frozenset(),
    large_cap_min_trim_w: float = 0.12,
    large_cap_trim_floor_w: float = 0.10,
    mid_small_cap_min_trim_w: float = 0.07,
    mid_small_cap_trim_floor_w: float = 0.05,
    trim_cd: int = 90,
    market_cap_override_items: tuple[tuple[str, str], ...] = (),
    holding_cap_identity_items: tuple[tuple[str, str, str], ...] = (),
):
    from datetime import date as _d
    from datetime import timedelta as _td

    from performance import stage4_signals as s4
    _market_cap_overrides = dict(market_cap_override_items)
    _holding_cap_identities = {
        str(security_id).strip().upper(): (ticker, isin)
        for security_id, ticker, isin in holding_cap_identity_items
    }
    stocks = []
    cap_classifications = {}
    for sid in active_isins:
        try:
            stock = s4.build_stock_input(_txs, _px, _as_of, sid,
                                         dividends=_dividend_flows,
                                         opening_positions=_opening_positions)
        except Exception:  # noqa: BLE001, S112
            continue
        ticker, isin = _holding_cap_identities.get(
            stock.security_id, (stock.symbol, stock.isin or stock.security_id)
        )
        classification = s4.resolve_cap_tier_classification(
            stock.security_id,
            ticker,
            isin,
            _market_cap_overrides,
            large_cap_min_trim_w,
            large_cap_trim_floor_w,
            mid_small_cap_min_trim_w,
            mid_small_cap_trim_floor_w,
        )
        stock.market_cap_bucket = (
            "Large Cap" if classification["cap_tier"] == "Large" else "Mid Cap"
        )
        cap_classifications[stock.security_id] = classification
        stocks.append(stock)
    totals = s4.build_portfolio_totals(stocks)
    # Compute recent sell dates per ISIN for the trim cooldown check.
    _recent_sell_dates: dict[str, _d] = {}
    if _txs:
        _cutoff = _as_of - _td(days=int(trim_cd))
        for _t in _txs:
            try:
                if str(_t.get("buy_sell") or "").upper() == "SELL":
                    _sid = str(_t.get("isin") or _t.get("security") or "").strip().upper()
                    _sell_d = _t.get("trade_date") or _t.get("settlement_date") or _t.get("date")
                    if _sid and _sell_d:
                        _sd = _d.fromisoformat(str(_sell_d)[:10]) if isinstance(_sell_d, str) else _sell_d
                        if _sd >= _cutoff:
                            _prev = _recent_sell_dates.get(_sid)
                            if _prev is None or _sd > _prev:
                                _recent_sell_dates[_sid] = _sd
            except Exception:  # noqa: BLE001
                continue
    rows = s4.evaluate_signals(stocks, totals, bench_xirr, as_of_date=_as_of,
                               trim_aer=trim_aer, stop_loss_mult=stop_mult,
                               min_market_value=float(min_mv),
                               excluded_tickers=set(excluded_tickers or ()),
                               large_cap_min_trim_weight=large_cap_min_trim_w,
                               large_cap_trim_target_floor_weight=large_cap_trim_floor_w,
                               mid_small_cap_min_trim_weight=mid_small_cap_min_trim_w,
                               mid_small_cap_trim_target_floor_weight=mid_small_cap_trim_floor_w,
                               trim_cooldown_days=int(trim_cd),
                               recent_sell_dates=_recent_sell_dates)
    by_id = {s.security_id: s for s in stocks}
    for r in rows:
        s = by_id.get(r["security_id"])
        r["quantity"] = getattr(s, "quantity", 0.0)
        r["avg_buy_price"] = getattr(s, "avg_buy_price", 0.0)
        r["market_value"] = getattr(s, "market_value", None)
        r["invested_cost"] = getattr(s, "invested_cost", 0.0)
        r["xirr"] = getattr(s, "xirr", None)
        r.update(cap_classifications.get(r["security_id"], {}))
        r["symbol"] = getattr(s, "symbol", r["security_id"])
        r["isin"] = getattr(s, "isin", None)
    return {"rows": rows}


def _render_stage4_action_center(ctx: AppContext) -> None:
    bench_xirr = float(
        st.session_state.get("s4c_bench_xirr")
        or st.session_state.get("bench_xirr")
        or 0.123
    )
    """Stage 4B - Sell / Profit-Booking / Stop-Loss Action Center (UI)."""
    from datetime import date as _d

    from performance import stage4_signals as s4

    txs = ctx.txs
    f = ctx.filters
    _hc1, _hc2 = st.columns([5, 2])
    with _hc1:
        st.markdown("#### Stage 4 - Sell / Profit-Booking / Stop-Loss Action Center")
        st.caption("Formula-driven action cards over local Adjusted-Close data. Advisory only - nothing is executed.")
    with _hc2:
        _live = {
            "trim_aer": float(st.session_state.get("s4_trim_aer", s4.TRIM_AER)),
            "stop_mult": float(st.session_state.get("s4_stop_mult", s4.STOP_LOSS_MULT)),
            "min_mv": float(st.session_state.get("s4_min_mv", s4.TRIM_MIN_MARKET_VALUE)),
            "bench_xirr": float(st.session_state.get("s4_bench_xirr", 0.12)),
            "budget": float(st.session_state.get("s4c_budget", s4.DEFAULT_MONTHLY_SIP_BUDGET)),
            "base_unit_sip": float(st.session_state.get("s4c_base_unit_sip", s4.BASE_UNIT_SIP)),
            "inc_max": float(s4.INCUBATION_MAX_INVESTED),
            "inc_days": int(s4.INCUBATION_MAX_DAYS),
            "inc_gtt": float(s4.INCUBATION_GTT_MULT),
            "gtt_warn": float(s4.GTT_BUFFER_WARN),
            "max_weight_pct": float(st.session_state.get("s4c_max_weight", 8.0)),
            "trim_cooldown_days": int(st.session_state.get("s4_trim_cd", 90)),
        }
        with st.popover("📖 Strategy Playbook & Rules", use_container_width=True):
            _render_playbook_panel(_live)
    if not txs:
        st.info("No equity transactions available.")
        return

    st.markdown("**Formula Controls**")
    cc = st.columns(4)
    with cc[0]:
        trim_aer = st.slider("Profit Trim AER Trigger", 1.20, 2.50, 2.20, 0.05, key="s4_trim_aer",
                             help="Trim when AER >= this; weight resets to 1.40x cost weight.")
    with cc[1]:
        stop_mult = st.slider("Volatility Stop-Loss x", 1.0, 3.0, 1.5, 0.1, key="s4_stop_mult",
                              help="Dynamic stop = clamp(mult x annual vol, 20%, 45%).")
    with cc[2]:
        min_mv = st.number_input("Min Position Size for Trim (Rs)", min_value=50000, max_value=5000000,
                                 value=200000, step=50000, key="s4_min_mv")
    with cc[3]:
        bench_xirr = st.slider("Benchmark XIRR", 0.0, 0.30, 0.12, 0.01, key="s4_bench_xirr")

    cc2 = st.columns(4)
    with cc2[0]:
        large_cap_min_trim_w = st.slider(
            "Large cap minimum trim weight (%)", 1, 30, 12, 1, key="s4_large_cap_min_trim_w"
        ) / 100.0
    with cc2[1]:
        large_cap_trim_floor_w = st.slider(
            "Large cap target floor (%)", 1, 20, 10, 1, key="s4_large_cap_trim_floor_w"
        ) / 100.0
    with cc2[2]:
        mid_small_cap_min_trim_w = st.slider(
            "Mid/small cap minimum trim weight (%)", 1, 30, 7, 1, key="s4_mid_small_cap_min_trim_w"
        ) / 100.0
    with cc2[3]:
        mid_small_cap_trim_floor_w = st.slider(
            "Mid/small cap target floor (%)", 1, 20, 5, 1, key="s4_mid_small_cap_trim_floor_w"
        ) / 100.0
    cc3 = st.columns(2)
    with cc3[0]:
        trim_cd = st.number_input("Trim Cooldown Days", min_value=0, max_value=365, value=90, step=1, key="s4_trim_cd",
                                  help="Days after a Sell during which CONCENTRATION_TRIM is suppressed.")
    with cc3[1]:
        st.metric("Trim Mode", "Market-cap slabs + cooldown")
    try:
        market_cap_overrides = _stage4_cap_tier_overrides("", ctx.holdings)
    except ValueError as exc:
        st.error(f"Invalid market-cap override: {exc}")
        return

    as_of = f.end_date or _d.today()
    px = s4.make_adjusted_close_lookup(ctx.market_db_path)
    # Wrap the price lookup so ISIN-keyed holdings resolve to the ticker under
    # which prices are actually stored (e.g. ISIN INE284S01014 -> ticker ZENTEC.BO).
    # Stage 4C stores prices under the canonical NSE ticker, not under the ISIN.
    from market_data.prices import normalize_security_id as _norm_sid
    _base_series = px.series
    _base_price = px

    def _px_series(sid, ad):
        ident = _norm_sid(sid, db_path=ctx.market_db_path)
        for alias in (ident.get("aliases") or [sid]):
            series = _base_series(alias, ad)
            if series:
                return series
        # Fallback: merge across every alias via the store (handles ISIN->ticker
        # mismatches when the symbol map is incomplete).
        try:
            from market_data.prices import get_stock_prices_unified
            cutoff = str(ad)[:10]
            pairs = get_stock_prices_unified(sid, start="0000-01-01", end=cutoff,
                                             db_path=ctx.market_db_path)
            if pairs:
                return [p for _d, p in pairs]
        except Exception:  # noqa: BLE001, S110
            pass
        return _base_series(sid, ad)

    def _px_price(sid, dt):
        series = _px_series(sid, dt)
        return series[-1] if series else None

    px = _px_price
    px.series = _px_series

    active_isins = []
    try:
        if ctx.holdings is not None and not ctx.holdings.empty:
            for _, r in ctx.holdings.iterrows():
                if float(r.get("quantity") or 0) > 1e-6:
                    isin = str(r.get("isin") or "").strip().upper()
                    sec = str(r.get("security") or r.get("symbol") or "").strip().upper()
                    sid = isin or sec
                    if sid and sid not in active_isins:
                        active_isins.append(sid)
    except Exception:  # noqa: BLE001
        active_isins = []
    if not active_isins:
        st.info("No active equity holdings to evaluate.")
        return

    holdings_by_id = _stage4_holdings_index(ctx.holdings)
    holding_cap_identity_items = []
    for sid in active_isins:
        holding_record = holdings_by_id.get(str(sid).strip().upper(), {})
        ticker = str(
            holding_record.get("symbol") or holding_record.get("ticker")
            or holding_record.get("nse_ticker") or sid
        ).strip().upper()
        isin = str(
            holding_record.get("isin") or holding_record.get("ISIN") or sid
        ).strip().upper()
        holding_cap_identity_items.append((sid, ticker, isin))

    if "bench_xirr" not in locals() and "bench_xirr" not in globals():
        _raw_bench = locals().get("mf_benchmark_xirr", locals().get("benchmark_xirr", 0.123))
        try:
            bench_xirr = float(_raw_bench)
        except Exception:
            bench_xirr = 0.123

    cached = _eval_s4_rows_cached(
        _d.today().isoformat(),
        tx_hash(txs),
        str(as_of)[:10],
        getattr(f, "person_id", None),
        round(trim_aer, 3),
        round(stop_mult, 2),
        int(min_mv),
        round(bench_xirr, 3),
        len(ctx.opening_positions or []),
        tuple(active_isins),
        txs,
        px,
        as_of,
        ctx.dividend_flows,
        ctx.opening_positions,
        frozenset(st.session_state.get("s4c_excluded_tickers", set())),
        round(large_cap_min_trim_w, 3),
        round(large_cap_trim_floor_w, 3),
        round(mid_small_cap_min_trim_w, 3),
        round(mid_small_cap_trim_floor_w, 3),
        int(trim_cd),
        tuple(sorted(market_cap_overrides.items())),
        tuple(holding_cap_identity_items),
    )
    rows = cached["rows"]

    def _name(sid):
        from performance import stage4_signals as s4
        try:
            return security_name(sid, txs, ctx.holdings) or sid
        except Exception:  # noqa: BLE001
            return sid

    # ---- prioritized action cards ----------------------------------------
    with st.container(border=True):
        st.markdown("### 📊 Market-Condition Deployment Advisor\n")
        nifty_52w_dd = s4.get_nifty500_52w_drawdown(as_of=as_of, db_path=ctx.market_db_path)
        crash_freeze_active = (nifty_52w_dd is not None) and (nifty_52w_dd <= -0.20)
        if nifty_52w_dd is None:
            nifty_52w_dd_str = "Nifty 500 52w DD: Unavailable (defaulting to Normal 1.0x)"
        else:
            nifty_52w_dd_str = f"{nifty_52w_dd * 100:.2f}%"
        if nifty_52w_dd is None or nifty_52w_dd > -0.10:
            regime, mult = "Normal (1.0x)", 1.0
        elif -0.20 <= nifty_52w_dd <= -0.10:
            regime, mult = "Correction (2.0x)", 2.0
        else:
            regime, mult = "Crash Freeze (2.0x)", 2.0
            st.error("⚠️ Crash Freeze engaged: defensive exits paused.")
        st.markdown(f"**Regime:** {regime}")
        base_tranche = st.number_input("Base Monthly Tranche (Rs)", min_value=50000, value=500000, step=25000)
        monthly_ceiling = base_tranche * mult
        expected_sell_proceeds = 0.0
        net_redemption = 0.0
        for r in rows:
            sig = r.get("signal_type")
            if sig == s4.HARD_STOP_LOSS:
                shares = int(r.get("quantity") or 0)
                cmp_ = float(r.get("cmp") or 0.0)
                taxp = s4.fifo_tax_preview(txs, r["security_id"], shares, cmp_, as_of,
                                           opening_positions=ctx.opening_positions)
                expected_sell_proceeds += float(taxp["net_cash_unlocked"])
            elif sig == s4.CONCENTRATION_TRIM:
                sh = int(r.get("shares_to_sell") or 0)
                cmp_ = float(r.get("cmp") or 0.0)
                taxp = s4.fifo_tax_preview(txs, r["security_id"], sh, cmp_, as_of,
                                           opening_positions=ctx.opening_positions)
                expected_sell_proceeds += float(taxp["net_cash_unlocked"])
        _inc_entries_list = list(st.session_state.get("s4c_incubation_entries", {}).values())
        alloc = _stage4_unified_sip_allocate(
            rows, _inc_entries_list,
            base_unit_sip=float(st.session_state.get("s4c_base_unit_sip", 25000)),
            max_budget_ceiling=float(st.session_state.get("s4c_budget", 500000)),
            max_single_stock_sip=float(st.session_state.get("s4c_max_sip", 65000)),
        )
        engine_buy_demand = float(alloc.get("total_allocated") or 0.0)
        paused_count = sum(1 for r in (alloc.get("rows") or []) if not r.get("incubation") and float(r.get("sip_multiplier") or 0.0) == 0.0)
        net_redemption = max(0.0, min(monthly_ceiling, engine_buy_demand) - expected_sell_proceeds)

        c1 = st.columns(4)
        with c1[0]:
            st.metric("Regime Multiplier", f"{mult:.1f}x")
        with c1[1]:
            st.metric("Monthly Ceiling", inr(monthly_ceiling))
        with c1[2]:
            st.metric("Engine Buy Demand", inr(engine_buy_demand))
        with c1[3]:
            st.metric("Paused (0.0x) Stocks", str(paused_count))

        c2 = st.columns(4)
        with c2[0]:
            st.metric("Expected Sell Proceeds", inr(expected_sell_proceeds))
        with c2[1]:
            st.metric("Net Arbitrage Redemption", inr(net_redemption))
        with c2[2]:
            st.metric("Nifty 500 52w DD", nifty_52w_dd_str)
        with c2[3]:
            st.metric("Base Tranche", inr(base_tranche))

        if expected_sell_proceeds > 0:
            if nifty_52w_dd is None or nifty_52w_dd > -0.10:
                st.info(f"🟢 **Normal / Rising:** Split expected proceeds into **3 monthly tranches** (`{inr(expected_sell_proceeds / 3.0)}` / month) and park the rest in Arbitrage/Liquid.")
            elif -0.20 <= nifty_52w_dd <= -0.10:
                st.info(f"🟡 **Correction:** Accelerate proceeds into **2 monthly tranches** (`{inr(expected_sell_proceeds / 2.0)}` / month).")
            else:
                st.info("🔴 **Crash Freeze:** Deploy in **1–2 aggressive tranches** into above-200-DMA winners while exits remain paused.")
    st.markdown("**Prioritized Sell & Trim Actions**")
    if st.button("Force Refresh Stage 4 Signals", key="s4_force_refresh_btn"):
        _eval_s4_rows_cached.clear()
        for _k in [k for k in st.session_state if isinstance(k, tuple) and k and k[0] == "s4c_rows"]:
            st.session_state.pop(_k, None)
        st.rerun()
        for _k in [k for k in st.session_state if isinstance(k, tuple) and k and k[0] == 's4c_rows']:
            st.session_state.pop(_k, None)
    _sig_counts = {}
    for _r in (rows or []):
        _st_name = str(_r.get("signal_type") or "NONE")
        _sig_counts[_st_name] = _sig_counts.get(_st_name, 0) + 1
    st.caption(f"Evaluated {len(rows or [])} positions | Signals: {_sig_counts or 'none'}")
    action_rows = [r for r in rows if r["signal_type"] in (
        s4.HARD_STOP_LOSS, s4.CONCENTRATION_TRIM)]
    action_rows.sort(key=lambda r: r["priority"])
    if not action_rows:
        st.success("No sell / trim actions triggered under the current thresholds.")
    accents = {s4.HARD_STOP_LOSS: ("🔴", "#d64545"),
               s4.CONCENTRATION_TRIM: ("🔵", "#1c7ed6")}
    for r in action_rows:
        sid = r["security_id"]
        sig = r["signal_type"]
        cmp_ = float(r.get("cmp") or 0.0)
        qty = float(r.get("quantity") or 0.0)
        aer = r.get("aer")
        stop = r.get("dynamic_stop_loss_pct")
        d200 = r.get("dma_200")
        emoji, color = accents.get(sig, ("•", "#555"))
        if sig == s4.HARD_STOP_LOSS:
            shares = round(qty) if qty > 0 else 0
            why = ("Volatility Stop-Loss breached" if "stop-loss" in (r.get("reason") or "")
                   else "AER collapsed to 0.50x or below")
            action = f"Exit 100% ({shares} shares, {inr(shares * cmp_)}) — {why}"
        else:
            shares = int(r.get("shares_to_sell") or 0)
            if r.get("action") == "TRIM_COOLDOWN_SUPPRESSED":
                remaining = int(r.get("trim_cooldown_remaining_days") or 0)
                action = f"Trim suppressed by cooldown ({remaining} days remaining)"
            else:
                from_w = (r.get("market_weight_pct") or 0.0) * 100.0
                to_w = (r.get("cost_weight_pct") or 0.0) * 100.0 * 1.40
                action = (f"Sell {shares} shares ({inr(shares * cmp_)}) to reset weight from "
                          f"{from_w:.1f}% to {to_w:.2f}%")
        with st.container(border=True):
            st.markdown(
                f"<span style='color:{color};font-weight:700;font-size:1.05rem'>"
                f"{emoji} {sig.replace('_', ' ')} — {_name(sid)}</span>",
                unsafe_allow_html=True,
            )
            mc1, mc2, mc3, mc4 = st.columns(4)
            mc1.metric("CMP", f"Rs {cmp_:,.1f}")
            mc2.metric("AER", f"{aer:.2f}x" if aer is not None else "N/A")
            mc3.metric("Dyn. Stop-Loss", f"{stop * 100:.1f}%" if stop is not None else "N/A")
            above = cmp_ > d200 if (cmp_ and d200) else None
            mc4.metric("200-DMA", (f"{'above' if above else 'below'} {d200:,.0f}" if d200 else "N/A"))
            st.caption(
                f"Cap tier: {r.get('cap_tier', 'Mid/Small')} "
                f"({r.get('cap_source', 'fallback')}) · Active trim slab: "
                f"{r.get('active_trim_slab', '7%/5%')}"
            )
            if r.get("action") == "TRIM_COOLDOWN_SUPPRESSED":
                st.caption(
                    "Trim cooldown suppressed this action — "
                    f"{int(r.get('trim_cooldown_remaining_days') or 0)} days remaining."
                )
            _gtt = r.get("gtt_stop_loss_price")
            _anchor = r.get("gtt_anchor_type")
            _ap = r.get("gtt_anchor_price")
            if crash_freeze_active and r.get("signal_type") in (
                s4.HARD_STOP_LOSS, s4.CONCENTRATION_TRIM
            ):
                st.warning("⏸️ PAUSED — Nifty 500 Crash Freeze active (≤ -20% from 52w high). Do not execute this exit this month.")
                st.caption(f"Would have been: {action}")
            else:
                if r.get("signal_type") == s4.HARD_STOP_LOSS:
                    st.caption("Auto GTT Stop-Loss Trigger: Exit Now (Do Not Set GTT)")
                elif _gtt and _anchor:
                    _ap_txt = f" from ₹{_ap:,.0f}" if _ap else ""
                    st.caption(f"Auto GTT Stop-Loss Trigger: ₹{_gtt:,.1f} — {_anchor}{_ap_txt}")
                elif _gtt:
                    st.caption(f"Auto GTT Stop-Loss Trigger: ₹{_gtt:,.1f}")
                st.markdown(f"**Action:** {action}")
            if shares > 0 and cmp_ > 0:
                taxp = s4.fifo_tax_preview(txs, sid, shares, cmp_, as_of,
                                           opening_positions=ctx.opening_positions)
                tc1, tc2, tc3, tc4 = st.columns(4)
                tc1.metric("LTCG / STCG shares",
                           f"{taxp['ltcg_shares']:.0f} / {taxp['stcg_shares']:.0f}")
                tc2.metric("Est. Realized Gain", inr(taxp["realized_gain"]))
                tc3.metric("Est. Tax", inr(taxp["estimated_tax"]))
                tc4.metric("Net Post-Tax Cash", inr(taxp["net_cash_unlocked"]))
                st.caption("FIFO estimate — LTCG 12.5% above ₹1.25L (annual, portfolio-wide), STCG 20%. Pre-import opening lots carry unknown cost (₹0).")
            st.caption(r.get("reason") or "")

    # ---- opportunity-cost laggards (Bottom 5) ----------------------------
    st.markdown("**Opportunity-Cost Laggards (Bottom 5)**")
    st.info("**2-Minute Laggard Filter:** Check YoY Earnings Growth — **>15% = Hold** (SIP paused at 0.0x)  |  "
            "**<10% for 2 quarters = Exit 100%** & Stagger Redeployment over 3–6 months.")

    def _is_laggard(r):
        eff = r.get("efficiency_score")
        cmp_ = r.get("cmp")
        d200 = r.get("dma_200")
        hs = r.get("holding_start_date")
        if eff is None or cmp_ is None or d200 is None or not hs:
            return False
        try:
            held = (as_of - _d.fromisoformat(str(hs)[:10])).days
        except Exception:  # noqa: BLE001
            return False
        return held > 365 and eff < 0 and cmp_ < d200

    laggards = sorted([r for r in rows if _is_laggard(r)],
                      key=lambda r: r["efficiency_score"])[:5]
    if not laggards:
        st.caption("No laggards flagged (need >365 days held, Efficiency < 0 and CMP < 200-DMA).")
    else:
        tbl = []
        for r in laggards:
            xirr = r.get("xirr")
            alpha = (xirr - bench_xirr) if xirr is not None else None
            tbl.append({
                "Stock": _name(r["security_id"]),
                "Cap Tier": r.get("cap_tier", "Mid/Small"),
                "Cap Source": r.get("cap_source", "fallback"),
                "Active Trim Slab": r.get("active_trim_slab", "7%/5%"),
                "XIRR": fmt_pct(xirr) if xirr is not None else "N/A",
                "Alpha vs Bench": fmt_pct(alpha) if alpha is not None else "N/A",
                "AER": f"{r['aer']:.2f}x" if r.get("aer") is not None else "N/A",
                "Market Value": inr(r.get("market_value")),
            })
        st.dataframe(pd.DataFrame(tbl), hide_index=True, width="stretch")
        st.caption("Reallocation candidates: held > 1 year, Efficiency Score < 0 and price below 200-DMA.")


def _rehydrate_incubation_entries(ctx: AppContext, as_of) -> dict:
    """Rebuild the incubation entries from the persisted watchlist table.

    The DB is the source of truth, so a browser refresh (which clears
    ``session_state``) still shows every saved watchlist stock. Signals are
    recomputed from the unified price series so ISIN- and ticker-keyed prices
    both resolve to the same data.
    """
    from market_data.prices import get_stock_prices_unified, normalize_security_id
    from market_data.repository import MarketDataStore
    from performance import stage4_signals as s4

    entries: dict = {}
    try:
        store = MarketDataStore(ctx.market_db_path)
        rows = store.get_watchlist_stocks()
    except Exception:  # noqa: BLE001
        return entries

    cutoff = str(as_of)[:10]
    for row in rows:
        ticker = str(row.get("nse_ticker") or row.get("isin") or "").strip().upper()
        if not ticker:
            continue
        ident = normalize_security_id(row.get("isin") or ticker, db_path=ctx.market_db_path)
        isin = row.get("isin") or ident.get("isin")
        base = {"id": row.get("id"), "ticker": ticker, "isin": isin, "name": row.get("company_name")}
        try:
            pairs = get_stock_prices_unified(ticker, None, cutoff, db_path=ctx.market_db_path)
        except Exception:  # noqa: BLE001
            pairs = []
        if not pairs:
            base.update({
                "cmp": row.get("manual_cmp"), "annual_volatility": None,
                "dma200_distance_pct": None, "is_golden_cross": False,
                "starter_sip": 5000.0, "tier": "C",
                "reason": "Price history not imported yet.", "invested_cost": 0.0, "missing": True,
            })
            entries[ticker] = base
            continue
        series = [c for _, c in pairs]
        dates = [d for d, _ in pairs]
        try:
            si = s4.StockInput(security_id=ticker, symbol=ticker, quantity=0.0, avg_buy_price=0.0,
                               invested_cost=0.0, market_value=0.0, xirr=0.0,
                               holding_start_date=as_of, price_series=series, price_dates=dates)
            m = s4.analyzeStockSignals(
                si, s4.PortfolioTotals(total_invested_cost=0.0, total_market_value=0.0), 0.12)
            starter = s4.incubation_starter_sip(
                m,
                base_unit_sip=10000.0,
                max_single_stock_sip=65000.0,
            )
            base.update({
                "cmp": m.get("cmp") or series[-1],
                "annual_volatility": m.get("annual_volatility"),
                "dma200_distance_pct": m.get("dma200_distance_pct"),
                "is_golden_cross": bool(m.get("is_golden_cross")),
                "starter_sip": float(starter["sip"]), "tier": starter["tier"],
                "reason": starter["reason"], "invested_cost": 0.0,
            })
        except Exception:  # noqa: BLE001
            base.update({
                "cmp": series[-1], "annual_volatility": None, "dma200_distance_pct": None,
                "is_golden_cross": False, "starter_sip": 5000.0, "tier": "C",
                "reason": "Signal computation failed.", "invested_cost": 0.0,
            })
        entries[ticker] = base
    return entries


def _render_stage4_planner(ctx: AppContext) -> None:
    """Stage 4C - Monthly SIP Deployment, Warning Level & GTT Protection Planner."""
    from datetime import date as _d
    from datetime import timedelta

    from performance import stage4_signals as s4

    txs = ctx.txs
    f = ctx.filters
    st.markdown("#### Stage 4C - Monthly SIP & GTT Protection Planner")
    st.caption("Plan this month's SIP deployment and verify broker GTT orders. Advisory only - nothing is executed.")

    with st.expander("📋 15-Minute Monthly Review Checklist (SOP)", expanded=False):
        st.caption(
            "*Run once a month on your review date. Follow in order — 100% rule-based, zero overrides.*")
        _sop_steps = [
            (1, "Sync Holdings & Prices", "Import trades, refresh prices; click Fetch Missing Prices if N/A.", 2),
            (2, "Check Market Regime", "Nifty 500 down ≥15% from peak? Crash-freeze check before acting.", 1),
            (3, "Process Exits & Trims First", "Review GTT / LAGGARD / CONCENTRATION trims; sells recycle capital.", 4),
            (4, "Audit Quarantine & Re-Entry Watchlist", "QUARANTINE / DROPPED (2 STRIKES): ₹0 SIP; note RE-ENTRY READY.", 2),
            (5, "Deploy Monthly SIPs", "Buy per Stage 4C recommended SIP within monthly ceiling.", 4),
            (6, "Set / Trail Broker GTTs", "Place / trail GTT stop-loss for new buys and updated peaks.", 2),
        ]
        _sop_completed = 0
        for _i, _title, _desc, _budget in _sop_steps:
            _key = f"s4c_sop_step_{_i}"
            _checked = bool(st.session_state.get(_key, False))
            st.checkbox(f"Step {_i} — {_title} ({_budget} min)", value=_checked, key=_key)
            st.caption(_desc)
            _sop_completed += int(_checked)
        st.progress(_sop_completed / len(_sop_steps))
        st.caption(f"{_sop_completed}/6 steps completed")
        if st.button("Reset Checklist", key="s4c_sop_reset"):
            for _i in range(1, 7):
                st.session_state[f"s4c_sop_step_{_i}"] = False

    if not txs:
        st.info("No equity transactions available.")
        return

    c0, c1, c2, c3 = st.columns([1.2, 2, 1, 1])
    with c0:
        base_unit_sip = st.number_input("Base Unit SIP (Rs)", min_value=5000, max_value=100000,
                                        value=25000, step=5000, key="s4c_base_unit_sip",
                                        help="Natural lane SIP: 2.5x = 2.5x base, 1.0x = base, 0.5x = half base.")
    with c1:
        budget = st.number_input("Max Monthly Budget Ceiling (Rs)", min_value=0, max_value=50000000,
                                 value=500000, step=25000, key="s4c_budget",
                                 help="MAXIMUM ceiling, not a target. If fewer stocks qualify the total SIP drops and the rest stays in cash.")
    with c2:
        include_harvest = st.checkbox("Include Harvested Cash (Stage 4B trims)", value=False,
                                      key="s4c_harvest")
    with c3:
        max_single_stock_sip = st.number_input("Max Single-Stock SIP (Rs)", min_value=0, max_value=500000, value=65000, step=1000, key="s4c_max_sip", help="Cap each stock monthly SIP; leftover parks in Liquid Fund.")
    max_single_stock_sip = float(max_single_stock_sip)
    base_unit_sip = float(base_unit_sip)

    as_of = f.end_date or _d.today()
    px = s4.make_adjusted_close_lookup(ctx.market_db_path)
    # Wrap the price lookup so ISIN-keyed holdings resolve to the ticker under
    # which prices are actually stored (e.g. ISIN INE284S01014 -> ticker ZENTEC.BO).
    from market_data.prices import normalize_security_id as _norm_sid
    _base_series = px.series
    _base_price = px

    def _px_series(sid, ad):
        ident = _norm_sid(sid, db_path=ctx.market_db_path)
        for alias in (ident.get("aliases") or [sid]):
            series = _base_series(alias, ad)
            if series:
                return series
        # Fallback: merge across every alias via the store (handles ISIN->ticker
        # mismatches when the symbol map is incomplete).
        try:
            from market_data.prices import get_stock_prices_unified
            cutoff = str(ad)[:10]
            pairs = get_stock_prices_unified(sid, start="0000-01-01", end=cutoff,
                                             db_path=ctx.market_db_path)
            if pairs:
                return [p for _d, p in pairs]
        except Exception:  # noqa: BLE001
            pass
        return _base_series(sid, ad)

    def _px_price(sid, dt):
        series = _px_series(sid, dt)
        return series[-1] if series else None

    px = _px_price
    px.series = _px_series
    # Persistent watchlist: rebuild entries from the DB so a page refresh keeps them.
    st.session_state["s4c_incubation_entries"] = _rehydrate_incubation_entries(ctx, as_of)

    # Build active identifiers: include ISIN-keyed holdings and ticker-keyed holdings
    # (e.g. Order Book CSV where isin=None, security="TIPSMUSIC.NS").
    active_isins = []
    try:
        if ctx.holdings is not None and not ctx.holdings.empty:
            for _, r in ctx.holdings.iterrows():
                if float(r.get("quantity") or 0) > 1e-6:
                    isin = str(r.get("isin") or "").strip().upper()
                    sec = str(r.get("security") or r.get("symbol") or "").strip().upper()
                    sid = isin or sec
                    if sid and sid not in active_isins:
                        active_isins.append(sid)
    except Exception:  # noqa: BLE001
        active_isins = []

    # ---- Price freshness indicator & Sync Latest Prices button ----
    from datetime import timedelta as _td

    from market_data.repository import MarketDataStore
    _mds = MarketDataStore(ctx.market_db_path)

    # Also include persisted watchlist stocks (incubation planner)
    try:
        for wl in _mds.get_watchlist_stocks():
            tk = str(wl.get("nse_ticker") or wl.get("isin") or "").strip().upper()
            if tk and tk not in active_isins:
                active_isins.append(tk)
    except Exception:  # noqa: BLE001, S110
        pass

    if not active_isins:
        st.info("No active equity holdings to plan for.")
        return

    def _latest_px_date(sid: str) -> str | None:
        from performance import stage4_signals as s4
        try:
            with _mds._conn() as c:
                row = c.execute(
                    "SELECT MAX(trade_date) FROM stock_prices WHERE security_id=? AND exchange='NSE'",
                    (sid,),
                ).fetchone()
            return str(row[0]) if row and row[0] else None
        except Exception:  # noqa: BLE001
            return None

    _px_dates = [_latest_px_date(sid) for sid in active_isins]
    _px_dates = [d for d in _px_dates if d]
    _prices_as_of = max(_px_dates) if _px_dates else ""

    # Most recent market date (Nifty 500 as proxy)
    try:
        with _mds._conn() as c:
            row = c.execute(
                "SELECT MAX(trade_date) FROM stock_prices WHERE security_id='^CRSLDX' AND exchange='NSE'"
            ).fetchone()
        _market_as_of = str(row[0]) if row and row[0] else ""
    except Exception:  # noqa: BLE001
        _market_as_of = ""

    # Stale tickers: latest price > 5 calendar days behind market date (~2 trading days)
    _stale: list[tuple[str, str]] = []
    if _market_as_of and _px_dates:
        _md = _d.fromisoformat(_market_as_of[:10])
        _threshold = _md - _td(days=5)
        for sid in active_isins:
            ld = _latest_px_date(sid)
            if ld and _d.fromisoformat(ld[:10]) < _threshold:
                _stale.append((sid, ld))

    _pf_col1, _pf_col2 = st.columns([3, 1])
    with _pf_col1:
        if _prices_as_of:
            st.markdown(
                f"**Prices as of:** {_d.fromisoformat(_prices_as_of[:10]).strftime('%d-%b-%Y')}"
            )
        else:
            st.markdown("**Prices as of:** not available")
    with _pf_col2:
        if st.button("🔄 Sync Latest Prices", key="s4c_sync_latest_prices", use_container_width=True):
            from market_data.prices import fetch_stock_prices, resolve_provider_symbol

            # Clear previously failed tickers so they are retried on this click
            st.session_state["s4c_price_fetch_failed"] = set()

            _targets = list(active_isins)
            _updated = 0
            _already = 0
            _errs: list[str] = []
            _end = (_d.today() + _td(days=1)).isoformat()  # yfinance end is exclusive
            _today_iso = _d.today().isoformat()
            with st.spinner("Syncing latest prices..."):
                for sid in _targets:
                    # Use each ticker's own latest price date as the fetch start
                    _ld = _latest_px_date(sid)

                    # Skip already-current tickers (no network call)
                    if _ld and _ld[:10] >= _today_iso:
                        _already += 1
                        continue

                    if _ld:
                        _start = (_d.fromisoformat(_ld[:10]) + _td(days=1)).isoformat()
                    else:
                        # Zero rows: fetch full ~3-year history for DMA200 lookback
                        _start = str(_d.today() - _td(days=3 * 365))

                    if _start >= _end:
                        _already += 1
                        continue

                    try:
                        sym = resolve_provider_symbol(sid, db_path=ctx.market_db_path)
                        if not sym:
                            # If no symbol mapping found but sid looks like a ticker, use it directly
                            if "." in sid or sid.startswith("^"):
                                sym = sid
                            else:
                                _errs.append(f"{sid}: no symbol mapping")
                                continue
                        res = fetch_stock_prices(
                            sid,
                            start=_start,
                            end=_end,
                            db_path=ctx.market_db_path,
                            symbol=sym,
                            persist=True,
                        )
                        _n = int(res.get("rows_fetched") or 0)
                        if _n > 0:
                            _updated += 1
                        elif _n == 0 and ".BO" in sid:
                            # .BO tickers often return empty from Yahoo; try .NS fallback
                            sym_ns = sid.replace(".BO", ".NS")
                            res2 = fetch_stock_prices(
                                sid,
                                start=_start,
                                end=_end,
                                db_path=ctx.market_db_path,
                                symbol=sym_ns,
                                persist=True,
                            )
                            _n2 = int(res2.get("rows_fetched") or 0)
                            if _n2 > 0:
                                _updated += 1
                                if res2.get("errors"):
                                    _errs.append(f"{sid}: {'; '.join(res2['errors'])}")
                            else:
                                _errs.append(f"{sid}: no rows from Yahoo (.BO and .NS both empty)")
                        if res.get("errors"):
                            _errs.append(f"{sid}: {'; '.join(res['errors'])}")
                    except Exception:  # noqa: BLE001
                        _errs.append(f"{sid}: fetch error")
            # Clear caches so the planner rebuilds with fresh prices
            for _k in list(st.session_state.keys()):
                if (isinstance(_k, str) and _k.startswith('s4c_rows')) or (isinstance(_k, tuple) and _k and _k[0] == 's4c_rows'):
                    del st.session_state[_k]
            try:
                _run_stage4_backtest_cached.clear()
            except Exception:  # noqa: BLE001, S110
                pass
            try:
                _cached_data_signature.clear()  # noqa: F821
            except Exception:  # noqa: BLE001, S110
                pass
            # Recompute freshness after sync
            _px_dates2 = [_latest_px_date(sid) for sid in active_isins]
            _px_dates2 = [d for d in _px_dates2 if d]
            _latest_after = max(_px_dates2) if _px_dates2 else ""
            _latest_str = _d.fromisoformat(_latest_after[:10]).strftime("%d-%b-%Y") if _latest_after else "n/a"
            if _updated:
                st.success(f"Updated {_updated} ticker(s), {_already} already up to date (latest: {_latest_str}).")
            elif _already:
                st.info(f"All {_already} ticker(s) already up to date (latest: {_latest_str}).")
            else:
                st.info("No new price rows fetched.")
            if _errs:
                st.warning("Some tickers failed: " + ", ".join(_errs[:5]))
            st.rerun()

    if _stale:
        _stale_list = ", ".join(f"{sid} (last: {ld[:10]})" for sid, ld in _stale)
        st.warning(
            f"⚠️ Stale prices — more than 2 trading days behind market ({_market_as_of[:10]}): {_stale_list}"
        )

    # ---- Missing price-history banner ---------------------------------------
    # Check which active tickers lack sufficient price history in the local DB.
    # New stocks (recently bought or added to watchlist) often have no rows yet,
    # which causes Stage 4C to show N/A and allocate zero SIP.
    if "s4c_price_fetch_failed" not in st.session_state:
        st.session_state["s4c_price_fetch_failed"] = set()
    _price_fetch_failed = set(st.session_state["s4c_price_fetch_failed"])

    _missing_price_tickers: list[str] = []
    _db_path_val = ctx.market_db_path
    try:
        from market_data.prices import _MIN_TRADING_DAYS, _ticker_row_count
        for sid in active_isins:
            if sid in _price_fetch_failed:
                continue
            try:
                if _ticker_row_count(sid, _db_path_val) < _MIN_TRADING_DAYS:
                    _missing_price_tickers.append(sid)
            except Exception:  # noqa: BLE001
                _missing_price_tickers.append(sid)
    except Exception:  # noqa: BLE001
        _missing_price_tickers = []

    if _missing_price_tickers:
        _missing_label = ", ".join(_missing_price_tickers)
        st.warning(
            f"Price history not yet imported for: {_missing_label}. "
            "These stocks will show N/A and receive no SIP allocation until history is fetched."
        )
        _fb_col, _dismiss_col = st.columns([3, 1])
        with _fb_col:
            if st.button(
                "Fetch Missing Price History",
                key="s4c_fetch_missing_prices",
                type="primary",
                use_container_width=True,
            ):
                from market_data.prices import (
                    ensure_price_history,
                    fetch_stock_prices,
                    resolve_provider_symbol,
                )

                # Clear previously failed tickers so they are retried on this click
                st.session_state["s4c_price_fetch_failed"] = set()

                with st.spinner(
                    f"Fetching price history for {len(_missing_price_tickers)} ticker(s)..."
                ):
                    _res = ensure_price_history(
                        _missing_price_tickers, db_path=_db_path_val
                    )
                if _res["fetched"]:
                    st.success(
                        "Imported price history for: "
                        + ", ".join(_res["fetched"])
                    )
                if _res["failed"]:
                    st.session_state["s4c_price_fetch_failed"].update(_res["failed"])
                    _price_fetch_failed.update(_res["failed"])
                    st.error(
                        "Failed to fetch: "
                        + ", ".join(_res["failed"])
                        + ". Check the symbol mapping in Data & Settings."
                    )
                if _res["missing"]:
                    st.info(
                        "No symbol mapping for: "
                        + ", ".join(_res["missing"])
                        + ". Add a mapping in Data & Settings, then retry."
                    )
                    # Try .BO -> .NS fallback for missing tickers
                    _fb_updated = 0
                    _fb_errs: list[str] = []
                    _end = (_d.today() + _td(days=1)).isoformat()
                    _start = str(_d.today() - _td(days=3 * 365))
                    for sid in _res["missing"]:
                        if ".BO" not in sid:
                            _fb_errs.append(f"{sid}: no symbol mapping")
                            continue
                        sym_ns = sid.replace(".BO", ".NS")
                        try:
                            res = fetch_stock_prices(
                                sid,
                                start=_start,
                                end=_end,
                                db_path=_db_path_val,
                                symbol=sym_ns,
                                persist=True,
                            )
                            _n = int(res.get("rows_fetched") or 0)
                            if _n > 0:
                                _fb_updated += 1
                            if res.get("errors"):
                                _fb_errs.append(f"{sid}: {'; '.join(res['errors'])}")
                        except Exception:  # noqa: BLE001
                            _fb_errs.append(f"{sid}: fetch error")
                    if _fb_updated:
                        st.success(
                            "Fetched .NS fallback history for: "
                            + ", ".join([s for s in _res["missing"] if ".BO" in s])
                        )
                    if _fb_errs:
                        st.warning("Fallback issues: " + ", ".join(_fb_errs[:5]))
                # Clear Stage 4C cache so the table rebuilds with fresh prices
                for _k in list(st.session_state.keys()):
                    if (isinstance(_k, str) and _k.startswith('s4c_rows')) or (isinstance(_k, tuple) and _k and _k[0] == 's4c_rows'):
                        del st.session_state[_k]
                st.rerun()
        with _dismiss_col:
            if st.button("Dismiss", key="s4c_dismiss_price_banner"):
                st.session_state["s4c_price_fetch_failed"].update(
                    _missing_price_tickers
                )
                st.rerun()

    if "s4c_excluded_tickers" not in st.session_state:
        st.session_state["s4c_excluded_tickers"] = set()
    _excluded_now = set(st.session_state["s4c_excluded_tickers"])
    try:
        _market_cap_overrides = _stage4_cap_tier_overrides("", ctx.holdings)
    except ValueError as exc:
        st.error(f"Invalid market-cap override: {exc}")
        return
    _large_cap_min_trim_w = float(st.session_state.get("s4_large_cap_min_trim_w", 12)) / 100.0
    _large_cap_trim_floor_w = float(st.session_state.get("s4_large_cap_trim_floor_w", 10)) / 100.0
    _mid_small_cap_min_trim_w = float(st.session_state.get("s4_mid_small_cap_min_trim_w", 7)) / 100.0
    _mid_small_cap_trim_floor_w = float(st.session_state.get("s4_mid_small_cap_trim_floor_w", 5)) / 100.0
    _trim_aer = float(st.session_state.get("s4_trim_aer", s4.TRIM_AER))
    _trim_cooldown_days = int(st.session_state.get("s4_trim_cd", 90))
    key = ("s4c_rows", tx_hash(txs), str(as_of)[:10], getattr(f, "person_id", None),
           len(ctx.opening_positions or []), round(max_single_stock_sip, 4),
           round(float(base_unit_sip), 2),
           len(st.session_state.get("s4c_incubation_entries", {})),
           tuple(sorted(_excluded_now)),
           round(_large_cap_min_trim_w, 4),
           round(_large_cap_trim_floor_w, 4),
           round(_mid_small_cap_min_trim_w, 4),
           round(_mid_small_cap_trim_floor_w, 4),
           round(_trim_aer, 3),
           _trim_cooldown_days,
           tuple(sorted(_market_cap_overrides.items())))
    cached = st.session_state.get(key)
    if cached is None:
        with st.spinner("Building this month's SIP plan over Adjusted-Close history..."):
            stocks = []
            cap_classifications = {}
            holdings_by_id = _stage4_holdings_index(ctx.holdings)
            for sid in active_isins:
                try:
                    stock = s4.build_stock_input(txs, px, as_of, sid,
                                                 dividends=ctx.dividend_flows,
                                                 opening_positions=ctx.opening_positions)
                except Exception:  # noqa: BLE001, S112
                    continue
                holding_record = holdings_by_id.get(str(sid).strip().upper(), {})
                ticker = str(
                    holding_record.get("symbol") or holding_record.get("ticker")
                    or holding_record.get("nse_ticker") or stock.symbol
                ).strip().upper()
                isin = str(holding_record.get("isin") or holding_record.get("ISIN") or sid).strip().upper()
                classification = s4.resolve_cap_tier_classification(
                    stock.security_id, ticker, isin, _market_cap_overrides,
                    _large_cap_min_trim_w, _large_cap_trim_floor_w,
                    _mid_small_cap_min_trim_w, _mid_small_cap_trim_floor_w,
                )
                stock.market_cap_bucket = (
                    "Large Cap" if classification["cap_tier"] == "Large" else "Mid Cap"
                )
                cap_classifications[stock.security_id] = classification
                stock.symbol = ticker
                stock.isin = isin
                stocks.append(stock)
            totals = s4.build_portfolio_totals(stocks)
            _cutoff = as_of - timedelta(days=_trim_cooldown_days)
            _recent_sell_dates: dict[str, _d] = {}
            for _tx in txs:
                if str(_tx.get("buy_sell") or "").upper() != "SELL":
                    continue
                _sid = str(_tx.get("isin") or _tx.get("security") or "").strip().upper()
                _raw_sell_date = _tx.get("trade_date") or _tx.get("settlement_date") or _tx.get("date")
                if not _sid or not _raw_sell_date:
                    continue
                try:
                    _sell_date = (
                        _raw_sell_date if isinstance(_raw_sell_date, _d)
                        else _d.fromisoformat(str(_raw_sell_date)[:10])
                    )
                except (TypeError, ValueError):
                    continue
                if _cutoff <= _sell_date <= as_of:
                    _recent_sell_dates[_sid] = max(_sell_date, _recent_sell_dates.get(_sid, _sell_date))
            rows = s4.evaluate_signals(stocks, totals, 0.12, as_of_date=as_of,
                                       trim_aer=_trim_aer,
                                       excluded_tickers=_excluded_now,
                                       large_cap_min_trim_weight=_large_cap_min_trim_w,
                                       large_cap_trim_target_floor_weight=_large_cap_trim_floor_w,
                                       mid_small_cap_min_trim_weight=_mid_small_cap_min_trim_w,
                                       mid_small_cap_trim_target_floor_weight=_mid_small_cap_trim_floor_w,
                                       trim_cooldown_days=_trim_cooldown_days,
                                       recent_sell_dates=_recent_sell_dates)
            by_id = {s.security_id: s for s in stocks}
            for r in rows:
                s = by_id.get(r["security_id"])
                r["quantity"] = getattr(s, "quantity", 0.0)
                r["market_value"] = getattr(s, "market_value", None)
                r["xirr"] = getattr(s, "xirr", None)
                r["avg_buy_price"] = getattr(s, "avg_buy_price", 0.0)
                r.update(cap_classifications.get(r["security_id"], {}))
                r["symbol"] = getattr(s, "symbol", r["security_id"])
                r["ticker"] = getattr(s, "symbol", r["security_id"])
                r["isin"] = getattr(s, "isin", None)
        cached = {"rows": rows}
        st.session_state[key] = cached
    rows = cached["rows"]

    def _name(sid):
        from performance import stage4_signals as s4
        try:
            return security_name(sid, txs, ctx.holdings) or sid
        except Exception:  # noqa: BLE001
            return sid

    harvested = 0.0
    if include_harvest:
        for r in rows:
            _st = r.get("signal_type")
            if _st == s4.CONCENTRATION_TRIM:
                sh = int(r.get("shares_to_sell") or 0)
            elif _st == s4.HARD_STOP_LOSS:
                sh = int(r.get("quantity") or 0)
            else:
                sh = 0
            cmp_ = r.get("cmp") or 0
            if sh > 0 and cmp_ > 0:
                tp = s4.fifo_tax_preview(txs, r["security_id"], sh, cmp_, as_of,
                                         opening_positions=ctx.opening_positions)
                harvested += float(tp["net_cash_unlocked"])

    _inc_entries_list = list(st.session_state.get("s4c_incubation_entries", {}).values())
    alloc = _stage4_unified_sip_allocate(
        rows, _inc_entries_list,
        base_unit_sip=base_unit_sip,
        max_budget_ceiling=float(budget),
        max_single_stock_sip=max_single_stock_sip,
    )
    alloc["rows"] = _dedupe_stage4_rows(alloc["rows"])
    for row in alloc["rows"]:
        classification = s4.resolve_cap_tier_classification(
            row, manual_overrides=_market_cap_overrides,
            large_cap_min_trim_weight=_large_cap_min_trim_w,
            large_cap_trim_target_floor_weight=_large_cap_trim_floor_w,
            mid_small_cap_min_trim_weight=_mid_small_cap_min_trim_w,
            mid_small_cap_trim_target_floor_weight=_mid_small_cap_trim_floor_w,
        )
        row.update(classification)
        row.setdefault(
            "name",
            _name(str(row.get("security_id") or row.get("ticker") or row.get("symbol") or "")),
        )
    arows = sorted(alloc["rows"], key=lambda r: -float(r.get("sip_multiplier") or 0))
    deploy = float(alloc["deployable_budget"])
    active_buy = sum(1 for r in arows if float(r.get("sip_multiplier") or 0) > 0)
    warn_count = sum(1 for r in arows if r.get("warning_level"))
    near_gtt = sum(1 for r in arows
                   if r.get("gtt_buffer_pct") is not None and r["gtt_buffer_pct"] <= s4.GTT_BUFFER_WARN)

    allocated = float(alloc.get("total_allocated", deploy))
    parked = float(alloc.get("parked_cash", 0.0)) + float(harvested)
    k = st.columns(5)
    k[0].metric("Total Monthly SIP (Bottom-Up)", inr(allocated))
    k[1].metric("Unspent / Liquid Reserve (Ceiling - SIP)", inr(parked))
    k[2].metric("Active Buy Positions", str(active_buy))
    k[3].metric("Warning / Frozen (0.0x)", str(warn_count))
    k[4].metric("Near GTT Stop Alerts", str(near_gtt))
    if alloc.get("scaled_down"):
        st.info("Bottom-up natural SIP total " + inr(alloc.get("natural_total_sip", 0.0))
                + " exceeds the ceiling " + inr(deploy)
                + " - stocks scaled down proportionally (Rs 5k multiples).")
    else:
        st.caption("Natural lane SIPs total " + inr(alloc.get("natural_total_sip", allocated))
                   + ". Ceiling is a maximum, not a target - " + inr(parked)
                   + " kept as Liquid Reserve.")
    if harvested > 0:
        st.caption("Includes " + inr(harvested) + " harvested cash from Stage 4B profit-booking.")
    if alloc.get("carry_forward_cash"):
        st.caption("Carry-Forward Cash (<₹5k): " + inr(alloc["carry_forward_cash"])
                   + " — below the ₹5,000 rounding unit; rolls into next month.")

    if alloc["all_frozen"]:
        st.warning("All holdings are frozen at 0.0x (broad downturn below 200-DMA). "
                   "Hold Cash / Park in Liquid Fund: " + inr(deploy) + " undeployed this month.")
    if warn_count > 0:
        st.info("**Warning Level — action required:** (1) Do NOT sell existing shares yet.  "
                "(2) Pause fresh SIPs (0.0x).  (3) Verify your active broker GTT order & check for "
                "governance / sector red flags.")

    # ---- Exit -> Quarantine -> Golden-Cross Re-Entry -> Two-Strikes Watchlist (Stage 4C) ----
    with st.expander("Quarantine & Re-Entry Watchlist (Exit -> Quarantine -> Golden Cross -> Two Strikes)"):
        try:
            _wl_tickers: list[str] = []
            _wl_seen: set[str] = set()

            def _wl_add(t: str) -> None:
                t = str(t or "").strip().upper()
                if t and t not in _wl_seen:
                    _wl_seen.add(t)
                    _wl_tickers.append(t)

            for _r in rows:
                _wl_add(str(_r.get("security_id") or _r.get("ticker") or ""))
            _wl_entries: dict = dict(st.session_state.get("s4c_incubation_entries") or {})
            for _e in _wl_entries.values():
                _wl_add(str(_e.get("ticker") or _e.get("nse_ticker") or ""))

            def _wl_base(k) -> str:
                from performance import stage4_signals as s4
                _k = str(k or "").strip().upper()
                return _k.removesuffix(".NS")

            _wl_start_date = "2026-11-01"
            _wl_exit_signal_types = {
                getattr(s4, "HARD_STOP_LOSS", "HARD_STOP_LOSS"),
                getattr(s4, "LAGGARD_EXIT", "LAGGARD_EXIT"),
                getattr(s4, "GTT_STOP_LOSS", "GTT_STOP_LOSS"),
            }
            _wl_exit_by_base: dict[str, set[str]] = {}
            for _r in (rows or []):
                if str(_r.get("signal_type") or "") in _wl_exit_signal_types:
                    for _cand in (_r.get("security_id"), _r.get("ticker"), _r.get("symbol")):
                        _cb = _wl_base(_cand)
                        if _cb:
                            _wl_exit_by_base.setdefault(_cb, set()).add(str(as_of)[:10])

            def _wl_strike_count(tk: str) -> int:
                from performance import stage4_signals as s4
                _base = _wl_base(tk)
                _sell_dates: set[str] = set()
                for _t in (txs or []):
                    _side = str(_t.get("buy_sell") or _t.get("side") or "").strip().upper()
                    if _side != "SELL":
                        continue
                    _tdate = str(_t.get("trade_date") or _t.get("date") or "")[:10]
                    if not _tdate or _tdate < _wl_start_date:
                        continue
                    _keys: list[str] = []
                    for _k in (_t.get("security"), _t.get("symbol"), _t.get("nse_ticker"), _t.get("isin")):
                        _kk = str(_k or "").strip().upper()
                        if _kk and _kk not in _keys:
                            _keys.append(_kk)
                    if any(_wl_base(_k) == _base for _k in _keys):
                        _sell_dates.add(_tdate)
                _flagged_dates = _sell_dates | _wl_exit_by_base.get(_base, set())
                return min(len(_flagged_dates), 2)

            _wl_out: list[dict] = []
            for _tk in _wl_tickers:
                _strike = _wl_strike_count(_tk)
                if _strike < 1:
                    continue  # only tickers that actually stopped out enter the watchlist
                try:
                    _series = [float(x) for x in (px.series(_tk, as_of) or []) if x is not None]
                    _cmp_v = _series[-1] if _series else None
                    _dma50 = s4._sma(_series, int(getattr(s4, "DMA_SHORT", 50)))
                    _dma200 = s4._sma(_series, int(getattr(s4, "DMA_LONG", 200)))
                    _px_vs_dma = None
                    if _cmp_v and _dma200:
                        _px_vs_dma = round((float(_cmp_v) - float(_dma200)) / float(_dma200) * 100.0, 2)
                    _gold = bool(_dma50 and _dma200 and float(_dma50) > float(_dma200))
                    if _strike >= 2:
                        _status = "DROPPED (2 STRIKES)"
                    elif _strike == 1:
                        _status = "QUARANTINE"
                    else:
                        _status = "RE-ENTRY READY"
                    _wl_name = security_name(_tk, txs, ctx.holdings) or _tk
                    _wl_out.append({
                        "Stock": _wl_name,
                        "Status": _status,
                        "Strike Count": int(_strike),
                        "Price vs. DMA200 (%)": _px_vs_dma,
                        "DMA50 > DMA200 (Golden Cross)": bool(_gold),
                    })
                except Exception:  # noqa: BLE001
                    st.caption("Quarantine & Re-Entry watchlist unavailable (missing price history).")
            if _wl_out:
                st.dataframe(pd.DataFrame(_wl_out), hide_index=True, width="stretch")
                st.caption("1st stop-loss exit -> QUARANTINE (SIPs blocked until golden cross); re-entry after golden cross resets the strike; 2nd stop-loss -> DROPPED (2 STRIKES) permanently.")
            else:
                st.caption(f"No stopped-out tickers since {_wl_start_date} — nothing in Quarantine / Two-Strikes.")
        except Exception:  # noqa: BLE001
            st.caption("Quarantine & Re-Entry watchlist unavailable (missing price history).")

    # ---- Smart New-Stock Entry & Incubation Pacing (Stage 4C enhancement) ---------------------
    def _import_inc_price(_query, start, end):
        from performance import stage4_signals as s4
        """Fetch + persist prices under the canonical NSE ticker (ISIN-aware)."""
        from market_data.prices import (
            fetch_stock_prices,
            link_symbol_mapping,
            normalize_security_id,
        )

        ident = normalize_security_id(_query, db_path=ctx.market_db_path)
        ticker = ident.get("nse_ticker") or ident.get("canonical") or str(_query).strip().upper()
        isin = ident.get("isin")
        if not ticker:
            return {"ok": False, "fetched": 0, "error": "could not determine an NSE ticker"}
        if isin and ticker:
            link_symbol_mapping(isin, ticker, db_path=ctx.market_db_path)
        _res = fetch_stock_prices(ticker, start=str(start)[:10], end=str(end)[:10],
                                  db_path=ctx.market_db_path, symbol=ticker, persist=True)
        _n = int(_res.get("rows_fetched") or 0)
        _errs = _res.get("errors") or []
        return {"ok": _n > 0, "fetched": _n, "symbol": ticker, "ticker": ticker, "isin": isin,
                "error": (None if _n > 0 else ("; ".join(str(e) for e in _errs) or "no rows returned"))}

    if "s4c_incubation_entries" not in st.session_state:
        st.session_state["s4c_incubation_entries"] = {}
    inc_entries: dict = st.session_state["s4c_incubation_entries"]

    st.markdown("**+ Simulate New Stock Entry** (incubation pacing planner)")
    _c1, _c2, _c3 = st.columns([3, 1, 1])
    with _c1:
        _new_tk = st.text_input("ISIN or NSE Ticker", value="", key="s4c_new_ticker",
                                help="Enter an ISIN (e.g. INE192B01031) or a ticker (SJS or SJS.NS). "
                                     "ISIN and ticker resolve to the same price history.")
    with _c2:
        _add_tk = st.button("Add to Incubation", key="s4c_add_ticker")
    with _c3:
        _rem_tk = st.selectbox("Remove", ["(none)"] + sorted(inc_entries.keys()),
                               key="s4c_rem_ticker") if inc_entries else st.selectbox("Remove", ["(none)"],
                                                                                     key="s4c_rem_ticker_empty",
                                                                                     disabled=True)
    _pending_add = st.session_state.pop("s4c_inc_pending_add", None)
    _add_query = (str(_new_tk).strip().upper() if (_add_tk and _new_tk) else "") or (_pending_add or "")
    if _add_query:
        from market_data.prices import (
            get_stock_prices_unified,
            link_symbol_mapping,
            normalize_security_id,
            resolve_company_name,
        )
        from market_data.repository import MarketDataStore
        _ident = normalize_security_id(_add_query, db_path=ctx.market_db_path)
        _ticker = (_ident.get("nse_ticker") or _ident.get("canonical") or _add_query).strip().upper()
        _isin = _ident.get("isin")
        try:
            _pairs = get_stock_prices_unified(_ticker, None, str(as_of)[:10], db_path=ctx.market_db_path)
            if not _pairs:
                _inc_start = f.start_date or _d.fromordinal(as_of.toordinal() - 730)
                st.session_state["s4c_inc_missing"] = {
                    "query": _add_query, "ticker": _ticker, "isin": _isin,
                    "start": str(_inc_start)[:10], "end": str(as_of)[:10],
                }
                st.error(f"No price history found for {_ticker} up to {as_of}. Import it below to add it to incubation.")
            else:
                st.session_state.pop("s4c_inc_missing", None)
                _series = [c for _, c in _pairs]
                _dates = [d for d, _ in _pairs]
                _si = s4.StockInput(security_id=_ticker, symbol=_ticker, quantity=0.0,
                                    avg_buy_price=0.0, invested_cost=0.0, market_value=0.0,
                                    xirr=0.0, holding_start_date=as_of, price_series=_series,
                                    price_dates=_dates)
                _tot = s4.PortfolioTotals(total_invested_cost=0.0, total_market_value=0.0)
                _m = s4.analyzeStockSignals(_si, _tot, 0.12)
                _starter = s4.incubation_starter_sip(
                    _m,
                    base_unit_sip=10000.0,
                    max_single_stock_sip=65000.0,
                )
                _cmp = _m.get("cmp") or _series[-1]
                _company = resolve_company_name(_ticker, nse_ticker=_ticker, db_path=ctx.market_db_path)
                if _isin and _ticker:
                    link_symbol_mapping(_isin, _ticker, db_path=ctx.market_db_path)
                _row_id = MarketDataStore(ctx.market_db_path).add_watchlist_stock(
                    isin=_isin, nse_ticker=_ticker, company_name=_company, manual_cmp=_cmp)
                inc_entries[_ticker] = {
                    "id": _row_id,
                    "ticker": _ticker,
                    "isin": _isin,
                    "name": _company,
                    "cmp": _cmp,
                    "annual_volatility": _m.get("annual_volatility"),
                    "dma200_distance_pct": _m.get("dma200_distance_pct"),
                    "is_golden_cross": bool(_m.get("is_golden_cross")),
                    "starter_sip": float(_starter["sip"]),
                    "tier": _starter["tier"],
                    "reason": _starter["reason"],
                    "invested_cost": 0.0,
                }
                st.session_state["s4c_incubation_entries"] = inc_entries
                # Auto-backfill price history for the newly added ticker so
                # Stage 4C can compute signals without showing N/A.
                try:
                    from market_data.prices import ensure_price_history

                    ensure_price_history([_ticker], db_path=ctx.market_db_path)
                except Exception:  # noqa: BLE001, S110
                    pass
                st.rerun()
        except Exception as _e:  # noqa: BLE001
            st.error(f"Could not simulate {_ticker}: {_e}")
    if _rem_tk != "(none)" and _rem_tk in inc_entries:
        try:
            from market_data.repository import MarketDataStore
            MarketDataStore(ctx.market_db_path).delete_watchlist_stock(
                stock_id=inc_entries.get(_rem_tk, {}).get("id"), nse_ticker=_rem_tk)
        except Exception:  # noqa: BLE001, S110
            pass
        inc_entries.pop(_rem_tk, None)
        st.session_state["s4c_incubation_entries"] = inc_entries
        st.rerun()

    _inc_miss = st.session_state.get("s4c_inc_missing")
    if _inc_miss:
        _inc_label = _inc_miss.get("ticker") or _inc_miss.get("query") or _inc_miss.get("sid")
        _inc_query = _inc_miss.get("query") or _inc_miss.get("sid") or _inc_label
        st.warning(f"Price history is missing for {_inc_label} ({_inc_miss['start']} to {_inc_miss['end']}). "
                   "Import it to add this stock to the incubation queue.")
        _imp_col, _can_col = st.columns([3, 1])
        with _imp_col:
            if st.button(f"Import price history & add {_inc_label}",
                         key="s4c_inc_import", type="primary"):
                with st.spinner(f"Fetching price history for {_inc_label}..."):
                    _imp = _import_inc_price(_inc_query, _inc_miss["start"], _inc_miss["end"])
                if not _imp["ok"]:
                    st.error(f"Could not import price history for {_inc_label}: "
                             f"{_imp.get('error') or 'unknown error'}. You can add a symbol mapping in "
                             "Data & Settings, then retry.")
                else:
                    st.session_state["s4c_inc_pending_add"] = _inc_query
                    st.session_state.pop("s4c_inc_missing", None)
                    st.rerun()
        with _can_col:
            if st.button("Cancel", key="s4c_inc_import_cancel"):
                st.session_state.pop("s4c_inc_missing", None)
                st.rerun()

    # ---- monthly execution table ----------------------------------------
    def _badge(r):
        from performance import stage4_signals as s4
        if r.get("signal_type") == s4.HARD_STOP_LOSS:
            return "0.0x EXIT 100% (Hard Stop-Loss Triggered)"
        if r.get("signal_type") == s4.LAGGARD_EXIT:
            return "0.0x LAGGARD EXIT (Held >1Yr & Trailing Benchmark)"
        if r.get("over_allocated"):
            return f"0.0x Concentration-Trim Pause (AER >= {_trim_aer:.2f}x)"
        if r.get("run_up_freeze"):
            return "0.0x Run-Up Pause (>30% above 200-DMA)"
        inc = r.get("incubation")
        sip = float(r.get("sip_multiplier") or 0.0)
        if inc:
            if sip >= 1.0:
                return "1.0x Incubating"
            if sip > 0.0:
                return f"{sip:.1f}x Incubating"
            return "0.0x Incubating (Paused / Excluded)"
        if sip >= 2.5:
            return "2.5x Resting Winner"
        if sip >= 1.0:
            return "1.0x Cruising Stock"
        return "0.0x Broken Trend - Hold & Verify GTT"

    def _dma_dist(r):
        from performance import stage4_signals as s4
        cmp_ = r.get("cmp")
        d200 = r.get("dma_200")
        if cmp_ and d200 and d200 > 0:
            pct = (cmp_ - d200) / d200 * 100.0
            return f"{pct:+.1f}% {'above' if pct >= 0 else 'below'}"
        return "N/A"

    st.markdown("**Monthly Execution Table**")
    arows = _dedupe_stage4_rows(arows)
    _render_cap_tier_audit(arows)
    _all_tickers = [r["security_id"] for r in arows]
    _label_of = {t: f'{_name(t)} ({t})' for t in _all_tickers}
    _label_to_ticker = {v: k for k, v in _label_of.items()}
    _default_excl = [_label_of[t] for t in _all_tickers if t in _excluded_now]
    _picked = st.multiselect(
        "Exclude from strategy (force SIP to Rs 0)",
        options=[_label_of[t] for t in _all_tickers],
        default=_default_excl,
        key="s4c_exclude_picker",
        help="Excluded stocks are dropped from the SIP pool (SIP = Rs 0) and flagged EXCLUDED - DO NOT BUY.",
    )
    _picked_tickers = {_label_to_ticker[lbl] for lbl in _picked if lbl in _label_to_ticker}
    if _picked_tickers != set(_excluded_now):
        st.session_state["s4c_excluded_tickers"] = _picked_tickers
        st.rerun()
    disp_rows = []
    amber_flags = []
    csv_rows = []
    for r in arows:
        is_excluded = r.get("excluded", False)
        is_hard_stop = r.get("signal_type") == s4.HARD_STOP_LOSS
        am = (not is_hard_stop) and (
            bool(r.get("warning_level"))
            or (r.get("gtt_buffer_pct") is not None and r["gtt_buffer_pct"] <= s4.GTT_BUFFER_WARN)
        )
        amber_flags.append(am)
        stage = "Incubating" if r.get("incubation") else "Graduated"
        sip_amt = float(r.get("recommended_sip_rupees") or 0.0)
        if is_hard_stop:
            gtt_disp = "Exit Now (Do Not Set GTT)"
        elif r.get("gtt_stop_loss_price"):
            _anchor = r.get("gtt_anchor_type") or ""
            _ap = r.get("gtt_anchor_price")
            if _anchor and _ap:
                gtt_disp = f"{r['gtt_stop_loss_price']:,.1f} ({_anchor} from ₹{_ap:,.0f})"
            else:
                gtt_disp = f"{r['gtt_stop_loss_price']:,.1f}"
        else:
            gtt_disp = "N/A"
        disp_rows.append({
            "Stock": _name(r["security_id"]),
            "Market Weight": (
                f"{float(r.get('market_weight_pct')) * 100:.1f}%"
                if r.get("market_weight_pct") is not None else "N/A"
            ),
            "Cap Tier": r.get("cap_tier", "Mid/Small"),
            "Cap Source": r.get("cap_source", "fallback"),
            "CMP": f"{r['cmp']:,.1f}" if r.get("cmp") else "N/A",
            "Stage": stage,
            "Excluded": str(is_excluded),
            "200-DMA": _dma_dist(r),
            "AER": f"{r['aer']:.2f}x" if r.get("aer") is not None else "N/A",
            "Signal": _badge(r),
            "Why / Reason": str(r.get("sip_reason") or ""),
            "SIP (Rs)": f"{sip_amt:,.0f}",
            "Shares": str(r.get("est_shares") or 0),
            "GTT (Rs)": gtt_disp,
            "Buffer": f"{r['gtt_buffer_pct'] * 100:.1f}%" if r.get("gtt_buffer_pct") is not None else "N/A",
            "Verify": "⚠ GTT" if am else "",
        })
        if is_hard_stop:
            _action = "EXIT_HARD_STOP"
        elif float(r.get("sip_multiplier") or 0) > 0:
            _action = "BUY"
        else:
            _action = "WARNING_HOLD_VERIFY_GTT"
        csv_rows.append({
            "Stock Ticker": r["security_id"],
            "Cap Tier": r.get("cap_tier", "Mid/Small"),
            "Cap Source": r.get("cap_source", "fallback"),
            "Stage": stage,
            "Excluded": str(is_excluded),
            "Action": _action,
            "Lane / Signal": _badge(r),
            "SIP Amount (Rs)": round(sip_amt, 2),
            "Est. Shares": int(r.get("est_shares") or 0),
            "Updated GTT Trigger (Rs)": round(float(r.get("gtt_stop_loss_price") or 0.0), 2),
            "GTT Anchor Type": r.get("gtt_anchor_type") or "",
            "Note": "EXCLUDED — DO NOT BUY" if is_excluded else "",
        })

    if disp_rows:
        _seen_disp = set()
        _dedup_disp = []
        for _dr in disp_rows:
            _raw_s = str(_dr.get('Stock') or '').strip().upper()
            for _sfx in ('.NS', '.BO', '.NSE', '.BSE'):
                if _raw_s.endswith(_sfx):
                    _raw_s = _raw_s[:-len(_sfx)]
                    break
            _canon_s = _TICKER_ALIASES.get(_raw_s, _raw_s) if '_TICKER_ALIASES' in globals() else _raw_s
            if _canon_s and _canon_s in _seen_disp:
                continue
            if _canon_s:
                _seen_disp.add(_canon_s)
            _dedup_disp.append(_dr)
        disp_rows = _dedup_disp
    df_disp = pd.DataFrame(disp_rows)
    _signal_help = (
        f"Run-up pauses apply above +30% of the 200-DMA. Concentration-trim pauses require "
        f"AER >= {_trim_aer:.2f}x and the active cap-tier weight threshold: "
        f"Large {_large_cap_min_trim_w:.0%}/{_large_cap_trim_floor_w:.0%}, "
        f"Mid/Small {_mid_small_cap_min_trim_w:.0%}/{_mid_small_cap_trim_floor_w:.0%}; "
        f"cap-tier overrides apply. The {_trim_cooldown_days}-day sell cooldown suppresses "
        "the trim action but does not restore SIP while the trim signal remains active."
    )
    _cap_tier_filter = st.multiselect(
        "Filter by cap tier",
        options=["Large", "Mid/Small"],
        default=["Large", "Mid/Small"],
        key="s4c_cap_tier_filter",
    )
    if _cap_tier_filter:
        df_disp = df_disp[df_disp["Cap Tier"].isin(_cap_tier_filter)]
    else:
        df_disp = df_disp.iloc[0:0]

    def _hl(row):
        color = "background-color: #fff3cd; color: #7a5c00" if amber_flags[row.name] else ""
        return [color] * len(row)

    try:
        st.dataframe(
            df_disp.style.apply(_hl, axis=1), hide_index=True, width="stretch",
            column_config={"Signal": st.column_config.TextColumn(help=_signal_help)},
        )
    except Exception:  # noqa: BLE001
        st.dataframe(
            df_disp, hide_index=True, width="stretch",
            column_config={"Signal": st.column_config.TextColumn(help=_signal_help)},
        )
    st.caption("Rows highlighted amber are Warning Level or within 10% of the GTT trigger — verify these broker GTT orders before executing.")

    # ---- incubation rows in CSV export ------------------------------------
    for _tk in sorted(inc_entries):
        _e = inc_entries[_tk]
        csv_rows.append({
            "Stock Ticker": _tk,
            "Stage": "Incubating",
            "Action": "BUY",
            "Lane / Signal": f"{_e['tier']} - {_e['reason']}",
            "SIP Amount (Rs)": round(float(_e["starter_sip"]), 2),
            "Est. Shares": 0,
            "Updated GTT Trigger (Rs)": 0.0,
            "GTT Anchor Type": "Incubation 40% Catastrophe Floor",
        })

    csv_bytes = pd.DataFrame(csv_rows).to_csv(index=False).encode("utf-8")
    st.download_button("Download Monthly Order & GTT Sheet (CSV)", data=csv_bytes,
                       file_name="monthly_sip_gtt_plan.csv", mime="text/csv", key="s4c_csv")


def _run_stage4_backtest_once(years_val, include_wl, include_closed, md_path, txs_json, holdings_json,
                              trim_aer=2.20, trim_target_mult=1.40, enable_quarantine_reentry=False,
                              rule_overrides=None):
    """Run one walk-forward backtest simulation (uncached entry point)."""
    import json

    import pandas as pd

    from performance.stage4_backtest import BacktestConfig, run_backtest

    ro = rule_overrides or {}
    cfg = BacktestConfig(
        years=int(years_val),
        include_watchlist=bool(include_wl),
        include_closed_positions=bool(include_closed),
        base_unit_sip=float(ro.get("base_unit_sip", 25000.0)),
        max_monthly_ceiling=200000.0,
        trim_aer=float(ro.get("trim_aer", trim_aer)),
        trim_target_mult=float(ro.get("trim_target_mult", trim_target_mult)),
        large_cap_min_trim_weight=float(ro.get("large_cap_min_trim_weight", 0.12)),
        large_cap_trim_target_floor_weight=float(ro.get("large_cap_trim_target_floor_weight", 0.10)),
        mid_small_cap_min_trim_weight=float(ro.get("mid_small_cap_min_trim_weight", 0.07)),
        mid_small_cap_trim_target_floor_weight=float(ro.get("mid_small_cap_trim_target_floor_weight", 0.05)),
        trim_cooldown_days=int(ro.get("trim_cooldown_days", 90)),
        market_cap_overrides=dict(ro.get("market_cap_overrides") or {}),
        enable_quarantine_reentry=bool(enable_quarantine_reentry),
        use_dma_filter=bool(ro.get("use_dma_filter", True)),
        use_dma_entry_filter=ro.get("use_dma_entry_filter"),
        use_dma_exit_filter=ro.get("use_dma_exit_filter"),
        crash_freeze_enabled=bool(ro.get("crash_freeze_enabled", True)),
        incubation_enabled=bool(ro.get("incubation_enabled", True)),
        sip_sizing_mode=str(ro.get("sip_sizing_mode", "stage4")),
        winner_pnl_pct=float(ro.get("winner_pnl_pct", 15.0)),
        loser_cutoff_pct=float(ro.get("loser_cutoff_pct", -10.0)),
        winner_sip_inr=float(ro.get("winner_sip_inr", 50000.0)),
        loser_sip_inr=float(ro.get("loser_sip_inr", 0.0)),
        free_roll_enabled=bool(ro.get("free_roll_enabled", False)),
        free_roll_gain_pct=float(ro.get("free_roll_gain_pct", 100.0)),
        free_roll_sell_pct=float(ro.get("free_roll_sell_pct", 0.50)),
        trim_enabled=bool(ro.get("trim_enabled", True)),
        laggard_exit_enabled=bool(ro.get("laggard_exit_enabled", True)),
        stop_loss_enabled=bool(ro.get("stop_loss_enabled", True)),
        disable_all_sells=bool(ro.get("disable_all_sells", False)),
        fixed_cost_stop_pct=ro.get("fixed_cost_stop_pct", None),
        market_db_path=md_path,
    )
    txs_loaded = json.loads(txs_json) if txs_json else []
    holdings_loaded = None
    if holdings_json:
        try:
            holdings_loaded = pd.DataFrame(json.loads(holdings_json))
        except Exception:  # noqa: BLE001
            holdings_loaded = None
    return run_backtest(cfg, txs=txs_loaded, holdings=holdings_loaded)


@st.cache_data(show_spinner="Running walk-forward backtest...")
def _run_stage4_backtest_cached(years_val, include_wl, include_closed, md_path, txs_json, holdings_json,
                                trim_aer=2.20, trim_target_mult=1.40, enable_quarantine_reentry=False,
                                trim_enabled=True,
                                large_cap_min_trim_weight=0.12,
                                large_cap_trim_target_floor_weight=0.10,
                                mid_small_cap_min_trim_weight=0.07,
                                mid_small_cap_trim_target_floor_weight=0.05,
                                trim_cooldown_days=90,
                                market_cap_overrides_json="{}",
                                selected_person_id=None):
    """Cached wrapper around run_backtest() (module-level so st.cache_data persists)."""
    import json

    return _run_stage4_backtest_once(
        years_val, include_wl, include_closed, md_path, txs_json, holdings_json,
        trim_aer=trim_aer, trim_target_mult=trim_target_mult,
        enable_quarantine_reentry=bool(enable_quarantine_reentry),
        rule_overrides={
            "trim_enabled": trim_enabled,
            "large_cap_min_trim_weight": large_cap_min_trim_weight,
            "large_cap_trim_target_floor_weight": large_cap_trim_target_floor_weight,
            "mid_small_cap_min_trim_weight": mid_small_cap_min_trim_weight,
            "mid_small_cap_trim_target_floor_weight": mid_small_cap_trim_target_floor_weight,
            "trim_cooldown_days": trim_cooldown_days,
            "market_cap_overrides": json.loads(market_cap_overrides_json or "{}"),
        },
    )




def _render_rule_comparison_vs_mf(
    ctx: AppContext,
    years_int: int,
    include_closed_bool: bool,
    q_re_bool: bool,
) -> None:
    """Compare trim_aer and trim_target_mult rule presets against canonical MF XIRR."""
    import pandas as pd

    from app.mf_ui import get_canonical_mf_summary, render_mf_cache_refresh_button
    from performance.stage4_backtest import BacktestConfig, run_backtest

    render_mf_cache_refresh_button("refresh_mf_cache_performance")
    mf_sum = get_canonical_mf_summary(
        ctx,
        include_closed=include_closed_bool,
        include_switches=True,
    )
    mf_xirr_pct = mf_sum.get("xirr")
    hurdle_pct = float(mf_xirr_pct) if mf_xirr_pct is not None else 17.76

    st.markdown("---")
    st.markdown("##### Rule Comparison vs. Mutual Fund Hurdle")
    st.caption(
        f"Canonical MF XIRR hurdle: {hurdle_pct:.2f}% "
        f"(Window refs — 3Y: 17.76% | 5Y: 17.91% | 7Y: 19.09%)"
    )

    rows = []
    for aer in (0.04, 0.06, 0.08):
        for mult in (1.5, 2.0, 2.5):
            r_cfg = BacktestConfig(
                years=years_int,
                include_closed_positions=include_closed_bool,
                trim_aer=aer,
                trim_target_mult=mult,
                market_db_path=ctx.market_db_path,
                enable_quarantine_reentry=q_re_bool,
            )
            res = run_backtest(
                config=r_cfg,
                market_db_path=ctx.market_db_path,
                txs=ctx.txs,
                holdings=ctx.holdings,
            )
            sc = res.get("scorecard") or res
            cagr_val = sc.get("cagr_pct") if isinstance(sc, dict) else None
            if cagr_val is None and isinstance(sc, dict) and sc.get("cagr") is not None:
                raw_cagr = float(sc["cagr"])
                cagr_val = raw_cagr * 100.0 if abs(raw_cagr) <= 1.5 else raw_cagr
            rows.append({
                "Trim AER": f"{aer * 100:.1f}%",
                "Trim Target Mult": f"{mult:.1f}x",
                "Equity CAGR (%)": f"{float(cagr_val):.2f}%" if cagr_val is not None else "N/A",
                "MF Hurdle (%)": f"{hurdle_pct:.2f}%",
                "Spread": f"{(float(cagr_val) - hurdle_pct):+.2f}%" if cagr_val is not None else "N/A",
            })
    st.dataframe(pd.DataFrame(rows), use_container_width=True)

def _render_stage4_backtester(ctx: AppContext) -> None:
    """Stage 4E - Strategy Backtester UI (3Y / 4Y / 5Y / 6Y / 7Y).

    Calls run_backtest() from performance.stage4_backtest directly (via a
    cache_data wrapper) so toggling filters / timeframe feels instantaneous.
    """
    import json
    from datetime import date as _d
    from datetime import datetime as _dt

    import pandas as pd
    import plotly.graph_objects as go

    from performance import backtest_data as bd
    from performance import stage4_signals as s4
    from performance.backtest_report import build_backtest_markdown_report
    from performance.stage4_backtest import (
        backtest_cache_dir,
        compute_backtest_data_signature,
        load_backtest_cache,
        save_backtest_result,
    )

    st.markdown("#### Strategy Backtester (3Y / 4Y / 5Y / 6Y / 7Y)")
    st.caption(
        "Walk-forward simulation over the local 8-year price cache. "
        "Zero look-ahead bias; advisory only - nothing is executed."
    )

    c1, c2, c3, c4, c5 = st.columns([1.4, 1.7, 1.7, 1.0, 0.8])
    with c1:
        years = st.radio(
            "Timeframe", [3, 4, 5, 6, 7], index=4, horizontal=True, key="s4e_years",
            help="Backtest window (3 / 4 / 5 / 6 / 7 years).",
        )
    with c2:
        compare_wl = st.checkbox(
            "Compare With Planned Watchlist Additions", value=False, key="s4e_compare_wl",
            help="Run side-by-side with and without saved watchlist_stocks.",
        )
    with c3:
        include_closed = st.checkbox(
            "Include My Sold-Off / Closed Positions", value=True, key="s4e_include_closed",
            help="Include closed historical positions (net_qty == 0) such as YESBANK.NS.",
        )
    with c4:
        run_btn = st.button(
            "Run Backtest", key="s4e_run", type="primary", use_container_width=True,
        )
    with c5:
        export_btn = st.button(
            "Export AI Report (All Horizons .md)", key="s4e_export", use_container_width=True,
        )
    q_re = st.checkbox(
        "Quarantine + Golden-Cross Re-Entry (2-Strikes)",
        value=False, key="s4e_quarantine_reentry",
        help="Exit -> Quarantine -> Golden-Cross Re-Entry -> Two-Strikes lifecycle for stop-loss exits.",
    )
    with st.expander("Strategy Rule Permutations (SIP Sizing, Free-Roll, Trim & Stop-Loss)", expanded=False):
        _dma_col, _cf_col, _inc_col = st.columns(3)
        with _dma_col:
            use_dma_entry_filter = st.checkbox("Use DMA Filter — Entry / SIP Sizing", value=True, key="s4_use_dma_entry_filter")
            use_dma_exit_filter = st.checkbox("Use DMA Filter — Exit / Re-Entry", value=True, key="s4_use_dma_exit_filter")
            use_dma_filter = bool(use_dma_entry_filter and use_dma_exit_filter)
        with _cf_col:
            crash_freeze_enabled = st.checkbox("Crash Freeze (Nifty 500 <= -20%)", value=True, key="s4_crash_freeze")
        with _inc_col:
            incubation_enabled = st.checkbox("Incubation Pacing (< ₹1L)", value=True, key="s4_incubation_enabled")
        p1, p2, p3 = st.columns(3)
        with p1:
            sip_mode_ui = st.selectbox(
                "Monthly SIP Sizing",
                ["stage4", "equal_sip", "pnl_tiers"],
                index=0,
                key="s4e_sip_mode",
            )
            base_sip_ui = st.number_input("Base / Equal SIP (INR)", min_value=5000.0, max_value=200000.0, value=25000.0, step=5000.0, key="s4e_base_sip")
            winner_sip_ui = st.number_input("Winner Tier SIP (INR)", min_value=0.0, max_value=300000.0, value=50000.0, step=5000.0, key="s4e_win_sip")
        with p2:
            win_pnl_ui = st.number_input("Winner P&L Threshold (%)", min_value=0.0, max_value=100.0, value=15.0, step=5.0, key="s4e_win_pnl")
            loser_cut_ui = st.number_input("Loser Cutoff vs Cost (%)", min_value=-80.0, max_value=0.0, value=-10.0, step=5.0, key="s4e_loser_cut")
            free_roll_ui = st.checkbox("50% Free-Roll at +100% Gain", value=False, key="s4e_free_roll")
        with p3:
            trim_en_ui = st.checkbox("Concentration Trim (AER)", value=True, key="s4e_trim_en")
            laggard_en_ui = st.checkbox("2Y Laggard Exit", value=True, key="s4e_laggard_en")
            trim_aer_ui = st.number_input("Trim AER Threshold", min_value=1.20, max_value=5.00, value=2.50, step=0.10, key="s4e_trim_aer")
            stop_en_ui = st.checkbox("Stop-Loss Enabled", value=True, key="s4e_stop_en")
            disable_sells_ui = st.checkbox("Disable All Sells (Zero Sells)", value=False, key="s4e_no_sells")
            fixed_stop_ui = st.selectbox("Stop-Loss Mode", ["index_gtt", "fixed_25_cost"], index=0, key="s4e_stop_mode")
        t1, t2, t3 = st.columns(3)
        with t1:
            large_cap_min_trim_weight_ui = st.slider(
                "Large-Cap Min Weight (%)",
                min_value=0, max_value=30, value=12, step=1,
                key="s4e_large_cap_min_trim_w", disabled=not trim_en_ui,
            )
        with t2:
            large_cap_trim_floor_weight_ui = st.slider(
                "Large-Cap Target Floor (%)",
                min_value=0, max_value=25, value=10, step=1,
                key="s4e_large_cap_trim_floor_w", disabled=not trim_en_ui,
            )
        with t3:
            mid_small_cap_min_trim_weight_ui = st.slider(
                "Mid/Small Min Weight (%)",
                min_value=0, max_value=30, value=7, step=1,
                key="s4e_mid_small_cap_min_trim_w", disabled=not trim_en_ui,
            )
        t4, t5 = st.columns(2)
        with t4:
            mid_small_cap_trim_floor_weight_ui = st.slider(
                "Mid/Small Target Floor (%)",
                min_value=0, max_value=25, value=5, step=1,
                key="s4e_mid_small_cap_trim_floor_w", disabled=not trim_en_ui,
            )
        with t5:
            trim_cooldown_days_ui = st.number_input(
                "Trim Cooldown Days",
                min_value=0, max_value=365, value=90, step=1,
                key="s4e_trim_cd", disabled=not trim_en_ui,
            )
        st.caption(
            "Cap classification uses the local AMFI/disclosed-holdings cache when available; "
            "manual overrides take precedence, and unresolved classifications use the Mid/Small slab."
        )
    try:
        market_cap_overrides_ui = _stage4_cap_tier_overrides("", ctx.holdings)
    except ValueError as exc:
        st.error(f"Invalid market-cap override: {exc}")
        return
    rule_overrides_ui = {
        "use_dma_filter": bool(use_dma_filter),
        "use_dma_entry_filter": bool(use_dma_entry_filter),
        "use_dma_exit_filter": bool(use_dma_exit_filter),
        "crash_freeze_enabled": bool(crash_freeze_enabled),
        "incubation_enabled": bool(incubation_enabled),
        "sip_sizing_mode": sip_mode_ui,
        "base_unit_sip": float(base_sip_ui),
        "winner_sip_inr": float(winner_sip_ui),
        "loser_sip_inr": 0.0,
        "winner_pnl_pct": float(win_pnl_ui),
        "loser_cutoff_pct": float(loser_cut_ui),
        "free_roll_enabled": bool(free_roll_ui),
        "free_roll_gain_pct": 100.0,
        "free_roll_sell_pct": 0.50,
        "trim_enabled": bool(trim_en_ui),
        "laggard_exit_enabled": bool(laggard_en_ui),
        "trim_aer": float(trim_aer_ui),
        "trim_target_mult": 1.60,
        "large_cap_min_trim_weight": float(large_cap_min_trim_weight_ui) / 100.0,
        "large_cap_trim_target_floor_weight": float(large_cap_trim_floor_weight_ui) / 100.0,
        "mid_small_cap_min_trim_weight": float(mid_small_cap_min_trim_weight_ui) / 100.0,
        "mid_small_cap_trim_target_floor_weight": float(mid_small_cap_trim_floor_weight_ui) / 100.0,
        "trim_cooldown_days": int(trim_cooldown_days_ui),
        "market_cap_overrides": market_cap_overrides_ui,
        "stop_loss_enabled": bool(stop_en_ui),
        "disable_all_sells": bool(disable_sells_ui),
        "fixed_cost_stop_pct": -25.0 if fixed_stop_ui == "fixed_25_cost" else None,
    }

    txs = ctx.txs
    holdings = ctx.holdings
    market_db = ctx.market_db_path
    person_id = getattr(ctx.filters, "person_id", None)
    profile_name = getattr(ctx.filters, "person_name", None) or "All (Combined)"
    person_str = str(person_id) if person_id is not None else "all"
    report_state_key = f"backtest_ai_report_{person_str}"
    if not txs:
        st.info("No equity transactions available.")
        return

    txs_json = json.dumps(txs, sort_keys=True, default=str)
    holdings_json = None
    if holdings is not None:
        try:
            holdings_json = json.dumps(holdings.to_dict("records"), sort_keys=True, default=str)
        except Exception:  # noqa: BLE001
            holdings_json = None

    years_int = int(years)
    include_closed_bool = bool(include_closed)
    cache_dir = backtest_cache_dir()

    @st.cache_data(ttl=60)
    def _cached_data_signature(
        market_db_path: str | None,
        txs_json_str: str,
        selected_person_id: int | None,
    ) -> str:
        txs_list = json.loads(txs_json_str) if txs_json_str else []
        signature = compute_backtest_data_signature(market_db_path, txs_list)
        if selected_person_id is None:
            return signature
        return hashlib.sha256(
            f"{selected_person_id}:{signature}".encode()
        ).hexdigest()

    data_signature = _cached_data_signature(market_db, txs_json, person_id)
    cached_base, cached_base_meta = load_backtest_cache(
        cache_dir,
        person_id=person_id,
        years=years_int,
        compare_watchlist=False,
        include_closed=include_closed_bool,
        enable_quarantine_reentry=bool(q_re),
        trim_enabled=rule_overrides_ui["trim_enabled"],
        large_cap_min_trim_weight=rule_overrides_ui["large_cap_min_trim_weight"],
        large_cap_trim_target_floor_weight=rule_overrides_ui["large_cap_trim_target_floor_weight"],
        mid_small_cap_min_trim_weight=rule_overrides_ui["mid_small_cap_min_trim_weight"],
        mid_small_cap_trim_target_floor_weight=rule_overrides_ui["mid_small_cap_trim_target_floor_weight"],
        trim_cooldown_days=rule_overrides_ui["trim_cooldown_days"],
        market_cap_overrides=market_cap_overrides_ui,
    )
    cached_wl = None
    if compare_wl:
        cached_wl, _cached_wl_meta = load_backtest_cache(
            cache_dir,
            person_id=person_id,
            years=years_int,
            compare_watchlist=True,
            include_closed=include_closed_bool,
            enable_quarantine_reentry=bool(q_re),
            trim_enabled=rule_overrides_ui["trim_enabled"],
            large_cap_min_trim_weight=rule_overrides_ui["large_cap_min_trim_weight"],
            large_cap_trim_target_floor_weight=rule_overrides_ui["large_cap_trim_target_floor_weight"],
            mid_small_cap_min_trim_weight=rule_overrides_ui["mid_small_cap_min_trim_weight"],
            mid_small_cap_trim_target_floor_weight=rule_overrides_ui["mid_small_cap_trim_target_floor_weight"],
            trim_cooldown_days=rule_overrides_ui["trim_cooldown_days"],
            market_cap_overrides=market_cap_overrides_ui,
        )

    res_main = None
    res_wl = None
    cache_status = None
    cache_stale = False
    should_run = True
    if cached_base is not None and cached_base_meta is not None:
        res_main = cached_base
        res_wl = cached_wl
        cache_stale = cached_base_meta.get("data_signature") != data_signature
        saved_at = str(cached_base_meta.get("saved_at") or "")
        try:
            saved_dt = _dt.fromisoformat(saved_at)
            saved_label = saved_dt.strftime("%d %b %Y, %I:%M %p")
        except (TypeError, ValueError):
            saved_label = saved_at
        cache_status = f"📦 Loaded saved backtest ({saved_label})"
        if cache_stale:
            cache_status += " — current data signature differs."
        if not run_btn:
            should_run = False

    if export_btn and res_main is None:
        st.warning("No cached backtest found for the current settings — click **Run Backtest** first, then click **Export AI Report**.")
    if not run_btn:
        if res_main is None:
            st.info("Configure the controls above and click **Run Backtest** to simulate.")
            return
        st.caption(cache_status)

    # Export AI Report handler
    if export_btn and res_main is not None:
        try:
            import datetime as _dt
            from pathlib import Path

            cache_dir = backtest_cache_dir()
            today_str = _dt.datetime.now().strftime("%Y-%m-%d")
            _ro_tag = rule_overrides_ui or {}
            _mode_tag = "zero_sell" if _ro_tag.get("disable_all_sells") else str(_ro_tag.get("sip_sizing_mode", "stage4"))
            out_path = Path(cache_dir) / f"backtest_ai_report_{person_str}_{_mode_tag}_{today_str}.md"

            # Ensure all 5 horizons are cached
            horizons = [3, 4, 5, 6, 7]
            results_by_horizon = {}
            meta = {"generated_at": _dt.datetime.now().astimezone().isoformat(),
                    "profile": profile_name,
                    "person_id": person_id,
                    "compare_watchlist": False,
                    "include_closed": include_closed_bool,
                    "price_cache_date": str(cache_dir),
                    "trim_settings": {
                        "enabled": rule_overrides_ui["trim_enabled"],
                        "trim_aer": rule_overrides_ui["trim_aer"],
                        "large_cap_min_trim_weight": rule_overrides_ui["large_cap_min_trim_weight"],
                        "large_cap_trim_target_floor_weight": rule_overrides_ui["large_cap_trim_target_floor_weight"],
                        "mid_small_cap_min_trim_weight": rule_overrides_ui["mid_small_cap_min_trim_weight"],
                        "mid_small_cap_trim_target_floor_weight": rule_overrides_ui["mid_small_cap_trim_target_floor_weight"],
                        "trim_cooldown_days": rule_overrides_ui["trim_cooldown_days"],
                        "market_cap_source": (
                            "manual override > local AMFI/disclosed-holdings cache "
                            "> Mid/Small fallback"
                        ),
                        "market_cap_overrides": market_cap_overrides_ui,
                    }}

            with st.status("Generating AI Backtest Report...", expanded=True) as status:
                for h in horizons:
                    st.write(f"Loading/running {h}Y...")
                    ro = rule_overrides_ui or {}
                    has_custom_overrides = bool(
                        ro.get("disable_all_sells", False)
                        or ro.get("sip_sizing_mode", "stage4") != "stage4"
                        or not ro.get("trim_enabled", True)
                        or not ro.get("laggard_exit_enabled", True)
                        or not ro.get("stop_loss_enabled", True)
                        or ro.get("free_roll_enabled", False)
                        or ro.get("fixed_cost_stop_pct") is not None
                        or float(ro.get("large_cap_min_trim_weight", 0.12)) != 0.12
                        or float(ro.get("large_cap_trim_target_floor_weight", 0.10)) != 0.10
                        or float(ro.get("mid_small_cap_min_trim_weight", 0.07)) != 0.07
                        or float(ro.get("mid_small_cap_trim_target_floor_weight", 0.05)) != 0.05
                        or bool(ro.get("market_cap_overrides"))
                        or int(ro.get("trim_cooldown_days", 90)) != 90
                    )
                    cached = None
                    if not has_custom_overrides:
                        cached, _ = load_backtest_cache(
                            cache_dir, person_id=person_id, years=h,
                            compare_watchlist=False, include_closed=include_closed_bool,
                            enable_quarantine_reentry=bool(q_re),
                            trim_enabled=bool(ro.get("trim_enabled", True)),
                            large_cap_min_trim_weight=float(ro.get("large_cap_min_trim_weight", 0.12)),
                            large_cap_trim_target_floor_weight=float(ro.get("large_cap_trim_target_floor_weight", 0.10)),
                            mid_small_cap_min_trim_weight=float(ro.get("mid_small_cap_min_trim_weight", 0.07)),
                            mid_small_cap_trim_target_floor_weight=float(ro.get("mid_small_cap_trim_target_floor_weight", 0.05)),
                            trim_cooldown_days=int(ro.get("trim_cooldown_days", 90)),
                            market_cap_overrides=dict(ro.get("market_cap_overrides") or {}),
                        )
                    if cached is not None:
                        results_by_horizon[h] = cached
                    else:
                        # Run horizon with active UI rule overrides
                        try:
                            from performance.stage4_backtest import BacktestConfig as _BtCfg, run_backtest as _run

                            _mode = str(ro.get("sip_sizing_mode", "stage4"))
                            _base_sip = float(ro.get("base_unit_sip", 25000.0))
                            cfg = _BtCfg(
                                years=h,
                                include_watchlist=False,
                                include_closed_positions=bool(include_closed_bool),
                                base_unit_sip=_base_sip,
                                max_monthly_ceiling=200000.0,
                                trim_aer=float(ro.get("trim_aer", 2.50)),
                                trim_target_mult=float(ro.get("trim_target_mult", 1.60)),
                                large_cap_min_trim_weight=float(ro.get("large_cap_min_trim_weight", 0.12)),
                                large_cap_trim_target_floor_weight=float(ro.get("large_cap_trim_target_floor_weight", 0.10)),
                                mid_small_cap_min_trim_weight=float(ro.get("mid_small_cap_min_trim_weight", 0.07)),
                                mid_small_cap_trim_target_floor_weight=float(ro.get("mid_small_cap_trim_target_floor_weight", 0.05)),
                                trim_cooldown_days=int(ro.get("trim_cooldown_days", 90)),
                                market_cap_overrides=dict(ro.get("market_cap_overrides") or {}),
                                enable_quarantine_reentry=bool(q_re),
                                sip_sizing_mode=_mode,
                                winner_pnl_pct=float(ro.get("winner_pnl_pct", 15.0)),
                                loser_cutoff_pct=float(ro.get("loser_cutoff_pct", -10.0)),
                                winner_sip_inr=float(ro.get("winner_sip_inr", 50000.0)),
                                loser_sip_inr=float(ro.get("loser_sip_inr", 0.0)),
                                free_roll_enabled=bool(ro.get("free_roll_enabled", False)),
                                free_roll_gain_pct=float(ro.get("free_roll_gain_pct", 100.0)),
                                free_roll_sell_pct=float(ro.get("free_roll_sell_pct", 0.50)),
                                trim_enabled=bool(ro.get("trim_enabled", True)),
                                laggard_exit_enabled=bool(ro.get("laggard_exit_enabled", True)),
                                stop_loss_enabled=bool(ro.get("stop_loss_enabled", True)),
                                disable_all_sells=bool(ro.get("disable_all_sells", False)),
                                fixed_cost_stop_pct=ro.get("fixed_cost_stop_pct", None),
                                market_db_path=ctx.market_db_path,
                                start_date=None,
                            )
                            res = _run(cfg, ctx.market_db_path, ctx.txs, None)
                            results_by_horizon[h] = res
                        except (ValueError, KeyError, TypeError) as e:
                            st.error(f"Failed to run backtest for {h}Y: {e}")

                # Also ensure metadata has the right compare_watchlist value
                if compare_wl:
                    meta["compare_watchlist"] = True

                cap_tickers = set()
                for horizon_result in results_by_horizon.values():
                    universe = (horizon_result or {}).get("universe") or {}
                    cap_tickers.update(
                        str(ticker).strip().upper()
                        for ticker in (universe.get("sim_tickers") or [])
                        if str(ticker).strip()
                    )
                cap_counts = {
                    "override": 0, "AMFI": 0, "cache": 0, "fallback": 0,
                }
                report_holdings_by_id = _stage4_holdings_index(ctx.holdings)
                for ticker in sorted(cap_tickers):
                    ticker_holding = report_holdings_by_id.get(
                        ticker, report_holdings_by_id.get(_strip_exchange(ticker), {})
                    )
                    classification = s4.resolve_cap_tier_classification(
                        ticker_holding or ticker, symbol=ticker,
                        isin=str(ticker_holding.get("isin") or ticker_holding.get("ISIN") or ""),
                        manual_overrides=market_cap_overrides_ui,
                        large_cap_min_trim_weight=rule_overrides_ui["large_cap_min_trim_weight"],
                        large_cap_trim_target_floor_weight=rule_overrides_ui["large_cap_trim_target_floor_weight"],
                        mid_small_cap_min_trim_weight=rule_overrides_ui["mid_small_cap_min_trim_weight"],
                        mid_small_cap_trim_target_floor_weight=rule_overrides_ui["mid_small_cap_trim_target_floor_weight"],
                    )
                    cap_counts[classification["cap_source"]] += 1
                meta["trim_settings"]["classification_counts"] = cap_counts
                meta["trim_settings"]["classified_ticker_count"] = len(cap_tickers)

                # Generate the markdown report
                st.write("Generating Markdown report...")
                report_md = build_backtest_markdown_report(results_by_horizon, meta)

                # Save to file
                out_path.write_text(report_md, encoding="utf-8")

                status.update(label="AI Report generated", state="complete")

            # Store in session state for persistent download button across reruns
            st.session_state[report_state_key] = {
                "markdown": report_md,
                "filename": out_path.name,
                "path": str(out_path),
            }

            st.success(f"AI Report saved to: {out_path}")

        except Exception as exc:  # noqa: BLE001
            st.error(f"Export failed: {exc}")

    # Render download button from session state (persists across Streamlit reruns)
    if report_state_key in st.session_state:
        _report = st.session_state[report_state_key]
        st.download_button(
            label="Download AI Report (.md)",
            data=_report["markdown"],
            file_name=_report["filename"],
            mime="text/markdown",
            key=f"s4e_download_report_{person_str}",
        )

    if cache_stale:
        st.caption("⚠️ Prices or transactions updated since this run — click Run Backtest to refresh.")

    if should_run:
        with st.spinner("Simulating base portfolio..."):
            try:
                selected_presets = st.multiselect(
                    "Options to Compare Against 12.30% MF Benchmark",
                    [
                        "Zero-Sell Equal SIP (Current UI)",
                        "P&L Winners + 50% Free-Roll (No Trim)",
                        "Active Stage 4 Reference",
                    ],
                    default=[
                        "Zero-Sell Equal SIP (Current UI)",
                        "P&L Winners + 50% Free-Roll (No Trim)",
                        "Active Stage 4 Reference",
                    ],
                    key="s4e_selected_presets",
                )
                if st.button("Compare Selected Strategy Options", key="s4e_batch_run"):
                    import pandas as pd
                    preset_map = {
                        "Zero-Sell Equal SIP (Current UI)": {
                            **rule_overrides_ui,
                            "sip_sizing_mode": "equal_sip",
                            "base_unit_sip": float(base_sip_ui),
                            "free_roll_enabled": False,
                            "trim_enabled": False,
                            "laggard_exit_enabled": False,
                            "stop_loss_enabled": False,
                            "disable_all_sells": True,
                        },
                        "P&L Winners + 50% Free-Roll (No Trim)": {
                            **rule_overrides_ui,
                            "sip_sizing_mode": "pnl_tiers",
                            "base_unit_sip": float(base_sip_ui),
                            "winner_sip_inr": float(winner_sip_ui),
                            "loser_sip_inr": 0.0,
                            "winner_pnl_pct": float(win_pnl_ui),
                            "loser_cutoff_pct": float(loser_cut_ui),
                            "free_roll_enabled": True,
                            "free_roll_gain_pct": 100.0,
                            "free_roll_sell_pct": 0.50,
                            "trim_enabled": False,
                            "laggard_exit_enabled": True,
                            "stop_loss_enabled": True,
                            "disable_all_sells": False,
                        },
                        "Active Stage 4 Reference": {
                            "sip_sizing_mode": "stage4",
                            "base_unit_sip": float(base_sip_ui),
                            "free_roll_enabled": False,
                            "trim_enabled": True,
                            "trim_aer": 2.50,
                            "trim_target_mult": 1.60,
                            "laggard_exit_enabled": True,
                            "stop_loss_enabled": True,
                            "disable_all_sells": False,
                        },
                    }
                    batch_rows = []
                    for pname in selected_presets:
                        ov = preset_map.get(pname, rule_overrides_ui)
                        r_out = _run_stage4_backtest_once(
                            int(years), False, include_closed, market_db, txs_json, holdings_json,
                            enable_quarantine_reentry=bool(q_re), rule_overrides=ov,
                        )
                        sc = (r_out or {}).get("scorecard") or {}
                        pt_xirr = sc.get("post_tax_xirr_pct")
                        batch_rows.append({
                            "Option": pname,
                            "Post-Tax XIRR (%)": round(float(pt_xirr), 2) if pt_xirr is not None else None,
                            "Spread vs 12.30% MF (pp)": round(float(pt_xirr) - 12.30, 2) if pt_xirr is not None else None,
                            "Final Net Value (₹)": round(float(sc.get("final_net_value") or 0.0), 0),
                            "Taxes Paid (₹)": round(float(sc.get("taxes_paid") or 0.0), 0),
                            "Max DD (%)": round(float(sc.get("max_drawdown_pct") or 0.0), 2),
                            "Trades": int(sc.get("trade_count") or 0),
                        })
                    if batch_rows:
                        st.dataframe(pd.DataFrame(batch_rows), use_container_width=True, hide_index=True)
                res_main = _run_stage4_backtest_once(
                    int(years), False, include_closed, market_db, txs_json, holdings_json,
                    enable_quarantine_reentry=bool(q_re), rule_overrides=rule_overrides_ui)
            except Exception as e:  # noqa: BLE001
                st.error(f"Backtest unavailable: {e}")
                return

        save_backtest_result(
            res_main,
            cache_dir=cache_dir,
            person_id=person_id,
            years=years_int,
            compare_watchlist=False,
            include_closed=include_closed_bool,
            data_signature=data_signature,
            enable_quarantine_reentry=bool(q_re),
            trim_enabled=rule_overrides_ui["trim_enabled"],
            large_cap_min_trim_weight=rule_overrides_ui["large_cap_min_trim_weight"],
            large_cap_trim_target_floor_weight=rule_overrides_ui["large_cap_trim_target_floor_weight"],
            mid_small_cap_min_trim_weight=rule_overrides_ui["mid_small_cap_min_trim_weight"],
            mid_small_cap_trim_target_floor_weight=rule_overrides_ui["mid_small_cap_trim_target_floor_weight"],
            trim_cooldown_days=rule_overrides_ui["trim_cooldown_days"],
            market_cap_overrides=market_cap_overrides_ui,
        )
        res_wl = None

        if compare_wl:
            with st.spinner("Simulating with watchlist additions..."):
                try:
                    res_wl = _run_stage4_backtest_once(
                        int(years), True, include_closed, market_db, txs_json, holdings_json,
                        enable_quarantine_reentry=bool(q_re), rule_overrides=rule_overrides_ui)
                except Exception as e:  # noqa: BLE001
                    st.error(f"Watchlist comparison unavailable: {e}")
                    return

            save_backtest_result(
                res_wl,
                cache_dir=cache_dir,
                person_id=person_id,
                years=years_int,
                compare_watchlist=True,
                include_closed=include_closed_bool,
                data_signature=data_signature,
                enable_quarantine_reentry=bool(q_re),
                trim_enabled=rule_overrides_ui["trim_enabled"],
                large_cap_min_trim_weight=rule_overrides_ui["large_cap_min_trim_weight"],
                large_cap_trim_target_floor_weight=rule_overrides_ui["large_cap_trim_target_floor_weight"],
                mid_small_cap_min_trim_weight=rule_overrides_ui["mid_small_cap_min_trim_weight"],
                mid_small_cap_trim_target_floor_weight=rule_overrides_ui["mid_small_cap_trim_target_floor_weight"],
                trim_cooldown_days=rule_overrides_ui["trim_cooldown_days"],
                market_cap_overrides=market_cap_overrides_ui,
            )

    skipped = res_main.get("universe", {}).get("skipped_tickers", [])
    if skipped:
        st.caption("Skipped (delisted / no data): " + ", ".join(skipped))

    def _benchmark_series(ticker, flows, all_dates):
        """Daily index value from matched cashflows (local DB only)."""
        if not ticker:
            return []
        rows = bd.cached_price_series(ticker, market_db_path=market_db)
        price_map = {}
        for dd, pp in rows:
            try:
                price_map[_d.fromisoformat(str(dd)[:10])] = float(pp)
            except Exception:  # noqa: BLE001, S112
                continue
        units = 0.0
        out = []
        cf_idx = 0
        cfs = sorted(flows, key=lambda x: x[0])
        for d in all_dates:
            while cf_idx < len(cfs) and cfs[cf_idx][0] <= d:
                _, amt = cfs[cf_idx]
                px = price_map.get(d)
                if px and px > 0 and amt < 0:
                    units += (-amt) / px
                cf_idx += 1
            px = price_map.get(d)
            out.append((d, units * px if px else None))
        return out

    daily = res_main.get("daily_curve", [])
    port_dates = [_d.fromisoformat(r["date"]) for r in daily]
    port_values = [r["value"] for r in daily]

    fig = go.Figure()
    fig.add_trace(
        go.Scatter(
            x=port_dates, y=port_values,
            name=f"Stage 4 ({float(locals().get('trim_aer_ui', locals().get('trim_aer', 2.20))):.2f}x Trim)",
            line={"width": 2, "color": "#1f77b4"},
        )
    )

    if res_wl:
        wl_daily = res_wl.get("daily_curve", [])
        fig.add_trace(
            go.Scatter(
                x=[_d.fromisoformat(r["date"]) for r in wl_daily],
                y=[r["value"] for r in wl_daily],
                name="Stage 4 Engine (+Watchlist, Post-Tax)",
                line={"width": 2, "color": "#ff7f0e", "dash": "dot"},
            )
        )

    flows = [(_d.fromisoformat(d), -a) for d, a in res_main.get("cashflows", [])]
    bench_specs = [
        ("Equal-Weight Buy & Hold SIP", "equal_weight", "#2ca02c", None),
        ("Nifty 50 TRI (^NSEI)", "nifty50", "#d62728", bd.NIFTY50_TICKER),
        ("Nifty 500 TRI (^CRSLDX / MONIFTY500.NS)", "nifty500", "#9467bd", bd.NIFTY500_TICKERS[0]),
    ]
    bench_value_series = {}
    for label, key, color, ticker in bench_specs:
        b = res_main.get("benchmarks", {}).get(key, {})
        backend_curve = b.get("daily_curve") or []
        if backend_curve:
            series = [(_d.fromisoformat(p["date"]), p["value"])
                      for p in backend_curve if p.get("value") is not None]
        else:
            series = _benchmark_series(ticker, flows, port_dates)
        bench_value_series[label] = series
        xs = [d for d, v in series if v is not None]
        ys = [v for d, v in series if v is not None]
        if xs:
            fig.add_trace(
                go.Scatter(x=xs, y=ys, name=label, line={"width": 2, "color": color, "dash": "dash"})
            )

    # Cumulative out-of-pocket capital invested (dashed reference line) so gains
    # above invested principal are immediately visible on the growth chart.
    cf_pairs = sorted((_d.fromisoformat(d), amt) for d, amt in res_main.get("cashflows", []))
    cum_capital, cum_values, _ci = 0.0, [], 0
    for pdate in port_dates:
        while _ci < len(cf_pairs) and cf_pairs[_ci][0] <= pdate:
            cum_capital += abs(cf_pairs[_ci][1])
            _ci += 1
        cum_values.append(cum_capital)
    if port_dates:
        fig.add_trace(
            go.Scatter(
                x=port_dates, y=cum_values,
                name="Cumulative Capital Invested",
                line={"width": 2, "color": "#7f7f7f", "dash": "dash"},
            )
        )

    fig.update_layout(
        title="Portfolio Value Over Time - Strategy vs Benchmarks",
        xaxis_title="Date",
        yaxis_title="Portfolio Value (INR)",
        legend={"orientation": "h", "yanchor": "bottom", "y": 1.02, "xanchor": "right", "x": 1},
        hovermode="x unified",
        template="plotly_white",
        height=460,
        margin={"l": 10, "r": 10, "t": 60, "b": 10},
    )
    fig.update_yaxes(tickprefix="INR ")
    st.plotly_chart(fig, width="stretch")

    # Exit -> Quarantine -> Golden-Cross Re-Entry -> Two-Strikes lifecycle summary
    # (Backtester only; UI-only diagnostics when the lifecycle mode is enabled).
    if bool(q_re) and res_main is not None:
        _lg = res_main.get("lifecycle") or {}
        _q_strike1 = _lg.get("quarantined_count") or 0
        _re_entered = _lg.get("reentered_count") or 0
        _dropped_two = _lg.get("dropped_two_strikes") or 0
        _dropped_list = (res_main.get("lifecycle") or {}).get("dropped_tickers") or []
        _dropped_lbl = " (" + ", ".join(str(_t) for _t in _dropped_list) + ")" if _dropped_list else ""
        st.markdown(
            "**Lifecycle (Exit -> Quarantine -> Golden-Cross Re-Entry -> 2-Strikes):** "
            f"Quarantined (Strike 1): **{_q_strike1}** | "
            f"Re-Entered (Golden Cross): **{_re_entered}** | "
            f"Dropped (2 Strikes): **{_dropped_two}**{_dropped_lbl}"
        )

    st.markdown("#### Comparison Scorecard")
    sc_rows = []

    def _pick(sc, bench, key):
        val = sc.get(key)
        return bench.get(key) if val is None else val

    def _sc_row(label, res, bench=None):
        sc = res.get("scorecard", {}) if res else {}
        b = bench or {}
        invested = sc.get("invested")
        if invested is None:
            invested = b.get("invested")
        final = sc.get("final_net_value")
        if final is None:
            final = b.get("final_value")
        # Real Ledger carries net_invested (= gross buys - realized sells); all
        # simulated rows have no realized sells, so net invested == gross invested.
        net_invested = b.get("net_invested")
        if net_invested is None:
            net_invested = invested
        # Realized sells: Stage 4 Engine (sc) reports its own gross sell/trim
        # proceeds; the Real Ledger/bench rows fall back to their own value (or 0).
        realized_sells = sc.get("realized_sells")
        if realized_sells is None:
            realized_sells = b.get("realized_sells", 0.0) or 0.0
        return {
            "Strategy / Benchmark": label,
            "Net Invested Capital (INR)": _fmt_inr(net_invested or 0.0),
            "Realized Sells (INR)": _fmt_inr(realized_sells),
            "Final Net Value (INR)": _fmt_inr(final or 0.0),
            "Post-Tax XIRR (%)": _fmt_pct(_pick(sc, b, "post_tax_xirr_pct")),
            "Pre-Tax XIRR (%)": _fmt_pct(_pick(sc, b, "pre_tax_xirr_pct")),
            "Max Drawdown (%)": _fmt_pct(_pick(sc, b, "max_drawdown_pct")),
            "Return / Drawdown": _fmt_ratio(_pick(sc, b, "return_drawdown_ratio")),
            "Taxes & Friction (INR)": _fmt_inr(
                (sc.get("taxes_paid", b.get("taxes_paid", 0.0)) or 0.0)
                + (sc.get("friction_paid", b.get("friction_paid", 0.0)) or 0.0)),
            "Sell / Trim Trades": sc.get("trade_count", b.get("trade_count", 0)),
        }

    sc_rows.append(_sc_row(f"Stage 4 ({float(locals().get('trim_aer_ui', locals().get('trim_aer', 2.20))):.2f}x Trim)", res_main))
    if res_wl:
        sc_rows.append(_sc_row("Stage 4 Engine (+Watchlist)", res_wl))
    # Reference row: the user's real-life Direct Equity ledger over the same window.
    period = res_main.get("period") or {}
    real = _actual_ledger_metrics(
        ctx.txs, ctx.pl, getattr(ctx, "dividend_flows", None),
        getattr(ctx, "corporate_actions", None),
        getattr(ctx, "opening_positions", None),
        period.get("start"), period.get("end"))
    if real:
        sc_rows.append(_sc_row("My Actual Historical Portfolio (Real Ledger)", None, bench=real))
    for label, key, _c, _t in bench_specs:
        b = res_main.get("benchmarks", {}).get(key, {})
        if b:
            sc_rows.append(_sc_row(label, None, bench=b))
    ui.safe_dataframe(pd.DataFrame(sc_rows), key="s4e_scorecard")
    st.caption(
        "My Actual Historical Portfolio reflects your real-life cashflow timing (actual "
        "buys / sells / dividends from the ledger). All simulated rows (Stage 4 Engine, "
        "Equal-Weight Buy & Hold, Nifty 50, Nifty 500) share identical model-driven SIP "
        "cashflows over the same dates, so their performance is directly comparable."
    )

    with st.expander("Year-by-Year Capital & Value Audit", expanded=False):
        # ---- Year-by-Year Capital & Value Audit Table ---------------------------
        st.markdown("#### Year-by-Year Capital & Value Audit")

        def _curve_entries(curve):
            ents = []
            for r in curve or []:
                try:
                    ents.append((_d.fromisoformat(str(r["date"])[:10]), r))
                except Exception:  # noqa: BLE001, S112
                    continue
            ents.sort(key=lambda x: x[0])
            return ents

        def _value_at(ents, target, field="value"):
            val = None
            for dt, r in ents:
                if dt <= target:
                    val = r.get(field)
                else:
                    break
            return val

        _cf_pairs = sorted((_d.fromisoformat(d), amt) for d, amt in res_main.get("cashflows", []))

        def _cum_capital(target):
            return sum(abs(a) for dt, a in _cf_pairs if dt <= target)

        main_ents = _curve_entries(res_main.get("daily_curve", []))
        ew_ents = _curve_entries(res_main.get("benchmarks", {}).get("equal_weight", {}).get("daily_curve", []))
        n50_ents = _curve_entries(res_main.get("benchmarks", {}).get("nifty50", {}).get("daily_curve", []))
        n500_ents = _curve_entries(res_main.get("benchmarks", {}).get("nifty500", {}).get("daily_curve", []))
        audit_rows = []
        for yr in sorted({dt.year for dt, _ in main_ents}):
            year_end = _d(yr, 12, 31)
            total = _value_at(main_ents, year_end, "value")
            if total is None:
                continue
            cash_res = _value_at(main_ents, year_end, "cash") or 0.0
            # Year-end snapshot at the last traded day of the year (aligned with the
            # Dec-31 ordering of the value columns above).
            year_entries = [(dt, r) for dt, r in main_ents if dt.year == yr]
            year_end_entry = year_entries[-1][1]
            audit_rows.append({
                "Year-End": str(yr),
                "Cumulative Net Capital Invested (INR)": _fmt_inr(_cum_capital(year_end)),
                "Stage 4 Active Equity Value (INR)": _fmt_inr((total or 0.0) - cash_res),
                "Stage 4 Uninvested Cash (INR)": _fmt_inr(cash_res),
                "Stage 4 Total Net Value (INR)": _fmt_inr(total or 0.0),
                "Equal-Weight Buy & Hold Value (INR)": _fmt_inr(_value_at(ew_ents, year_end) or 0.0),
                "Nifty 50 TRI Value (INR)": _fmt_inr(_value_at(n50_ents, year_end) or 0.0),
                "Nifty 500 TRI Value (INR)": _fmt_inr(_value_at(n500_ents, year_end) or 0.0),
                "Active Holdings Count": int(year_end_entry.get("holdings_count", 0)),
                "Eligible Buy Stocks Count": int(year_end_entry.get("eligible_sip_count", 0)),
            })
        if audit_rows:
            ui.safe_dataframe(pd.DataFrame(audit_rows), key="s4e_capital_audit")
            st.caption(
                "Capital audit: cumulative net out-of-pocket rupees deployed vs. the ending "
                "equity, liquid-cash reserve and total net value each calendar year-end, "
                "alongside the Equal-Weight and Nifty TRI benchmark values (same cashflows)."
            )

    with st.expander("Sell Proceeds Breakdown by Trigger Reason", expanded=False):
        # ---- Sell Proceeds Breakdown by Trigger Reason (diagnostic) ----------------
        st.markdown("#### Sell Proceeds Breakdown by Trigger Reason")
        st.caption(
            "Exact Trade Count and Gross Proceeds (₹) for each sell trigger, summed across "
            "the full backtest window. Proceeds are recorded GROSS (before friction & tax) "
            "so the TOTAL reconciles exactly with the scorecard `realized_sells` figure. "
            "HARD_STOP_LOSS / LAGGARD_EXIT / CONCENTRATION_TRIM are the strategy rules; "
            "GTT_STOP_LOSS is the price-based dynamic stop, now evaluated monthly-only on "
            "the review day (Stage 4 Exp #6). CATASTROPHE_GTT is "
            "listed for audit completeness and stays at 0 while the blind 45% floor is "
            "disabled."
        )
        sell_breakdown = res_main.get("sell_breakdown") or {}
        _sell_rows = []
        for _r in sell_breakdown.get("rows", []):
            _sell_rows.append({
                "Sell Trigger": _r.get("reason"),
                "Trade Count": _r.get("count", 0),
                "Gross Proceeds (₹)": _fmt_inr(_r.get("gross")),
            })
        if _sell_rows:
            _sell_rows.append({
                "Sell Trigger": "TOTAL (all triggers)",
                "Trade Count": sell_breakdown.get("total_trades", 0),
                "Gross Proceeds (₹)": _fmt_inr(sell_breakdown.get("total_gross_proceeds")),
            })
            ui.safe_dataframe(pd.DataFrame(_sell_rows), key="s4e_sell_breakdown")
            st.caption(
                "TOTAL gross proceeds reconcile exactly with the scorecard "
                "`realized_sells`; rows with 0 trades simply never fired in this run."
            )

    st.markdown("#### Calendar-Year Returns")
    cy = res_main.get("calendar_year_returns", {})
    cy_wl = res_wl.get("calendar_year_returns", {}) if res_wl else {}

    def _lead_year(key):
        m = re.match(r"(\d+)", str(key))
        return int(m.group(1)) if m else 0

    def _year_index(returns):
        idx = {}
        for k in returns:
            idx.setdefault(_lead_year(k), k)
        return idx

    cy_index = _year_index(cy)
    cy_wl_index = _year_index(cy_wl)
    bench_cy = {
        label: res_main.get("benchmarks", {}).get(key, {}).get("calendar_year_returns", {})
        for label, key, _c, _t in bench_specs
    }
    year_set = set(cy_index)
    for _bcy in bench_cy.values():
        year_set.update(_year_index(_bcy))
    all_years = sorted(year_set)
    if all_years:
        cy_rows = []
        for y in all_years:
            label = cy_index.get(y, str(y))
            row = {"Year": label, f"Stage 4 ({float(locals().get('trim_aer_ui', locals().get('trim_aer', 2.20))):.2f}x Trim) (%)": cy.get(label)}
            if res_wl:
                wl_label = cy_wl_index.get(y, label)
                row["Stage 4 Engine (+Watchlist) (%)"] = cy_wl.get(wl_label)
            for bench_label, bcy in bench_cy.items():
                bkey = _year_index(bcy).get(y)
                row[bench_label + " (%)"] = bcy.get(bkey) if bkey is not None else None
            cy_rows.append(row)
        ui.safe_dataframe(pd.DataFrame(cy_rows), key="s4e_calendar")
    else:
        st.info("Calendar-year returns require cached price coverage across the window.")

    with st.expander("Per-Stock Attribution & Closed-Blowup Table", expanded=False):
        st.markdown("#### Per-Stock Attribution & Closed-Blowup Table")
        att = res_main.get("attribution", [])
        if att:
            att_rows = []
            for r in att:
                invested = r.get("invested") or 0.0
                cur_val = r.get("current_value") or 0.0
                proceeds = r.get("realized_proceeds") or 0.0
                total_val = cur_val + proceeds
                gain = total_val - invested
                att_rows.append({
                    "Ticker": r.get("ticker"),
                    "Status": r.get("status"),
                    "Total Invested (INR)": round(invested, 2),
                    "Harvested + Ending Value (INR)": round(total_val, 2),
                    "Net Gain/Loss (INR)": round(gain, 2),
                    "Gain (%)": round((gain / invested * 100.0) if invested > 0 else 0.0, 2),
                    "Sell / Trim Trades": r.get("trades", 0),
                })
            ui.safe_dataframe(pd.DataFrame(att_rows), key="s4e_attribution")
            st.caption("Closed positions (e.g., YESBANK.NS) appear with status resolved when fully exited.")
        else:
            st.info("No attribution data available.")


    _render_rule_comparison_vs_mf(ctx, years_int, include_closed_bool, bool(q_re))
def _render_held_and_sold_equity_returns(ctx: AppContext) -> None:
    """Dedicated Direct Equity tab for currently held and sold-off position returns."""
    from collections import defaultdict
    from datetime import date as _d

    import pandas as pd

    from accounting.fifo import get_fifo_lots
    from performance import equity_analytics as ea

    try:
        from app.pages.portfolio import security_name as _sec_name
    except Exception:  # noqa: BLE001
        def _sec_name(sid, txs, holdings):
            for t in reversed(txs or []):
                if str(t.get("isin") or "").strip().upper() == sid and t.get("security_name"):
                    return str(t["security_name"])
            return sid

    f = ctx.filters
    txs = ctx.txs or []
    holdings = ctx.holdings
    end = f.end_date or _d.today()
    end = end if isinstance(end, _d) else _d.fromisoformat(str(end)[:10])
    start = f.start_date
    if start is None:
        start = _d(2000, 1, 1)
    elif not isinstance(start, _d):
        start = _d.fromisoformat(str(start)[:10])

    def _idx(d):
        try:
            from market_data.prices import get_index_tri

            return get_index_tri("NIFTY50TRI", str(d)[:10], db_path=ctx.market_db_path)
        except Exception:  # noqa: BLE001
            return None

    lots = get_fifo_lots(txs, ctx.corporate_actions, as_of_date=end)
    agg = defaultdict(lambda: [0.0, 0.0])
    for lot in lots:
        agg[lot["isin"]][0] += float(lot["qty"])
        agg[lot["isin"]][1] += float(lot["cost"])

    sector_map = {}
    if holdings is not None and not getattr(holdings, "empty", True) and "isin" in holdings.columns:
        for _, rr in holdings.iterrows():
            sector_map[str(rr.get("isin") or "").strip().upper()] = rr.get("sector")

    def _cmp(sid):
        try:
            p = ctx.pl(sid, end)
        except Exception:  # noqa: BLE001
            return None
        return float(p) if p is not None else None

    current_isins = [i for i, v in agg.items() if v[0] > 1e-6]
    total_mv = 0.0
    cur = {}
    for sid in current_isins:
        q = agg[sid][0]
        cmp = _cmp(sid)
        cv = (q * cmp) if cmp is not None else None
        cur[sid] = (q, cmp, cv)
        if cv:
            total_mv += cv

    current_rows = []
    for sid in sorted(current_isins):
        q, cmp, cv = cur[sid]
        cost = agg[sid][1]
        sx = ea.stock_xirr(txs, ctx.dividend_flows, sid, start, end,
                           terminal_value=cv, terminal_date=end)
        stwr = ea.stock_twr(txs, ctx.pl, sid, start, end)
        flows = ea.stock_flows(txs, ctx.dividend_flows, sid, start, end)
        bx = ea.benchmark_xirr_for_flows(flows, _idx, start, end)
        al = ea.alpha(sx, bx)
        weight = (cv / total_mv * 100.0) if (cv and total_mv > 0) else None
        current_rows.append({
            "Stock": _sec_name(sid, txs, holdings),
            "Sector": sector_map.get(sid) or "",
            "Invested": round(cost, 2),
            "Current": round(cv, 2) if cv is not None else None,
            "Gain": (round(cv - cost, 2) if cv is not None else None),
            "Weight %": (None if weight is None else round(weight, 2)),
            "Stock XIRR %": (None if sx is None else round(sx * 100.0, 2)),
            "Stock TWR %": (None if stwr is None else round(stwr * 100.0, 2)),
            "Alpha %": (None if al is None else round(al * 100.0, 2)),
        })

    sold_isins = set()
    for t in txs:
        if str(t.get("buy_sell") or "").strip().upper() == "SELL":
            sid = str(t.get("isin") or "").strip().upper()
            if sid:
                sold_isins.add(sid)
    exited_isins = [sid for sid in sold_isins if agg.get(sid, [0.0, 0.0])[0] <= 1e-6]

    exited_rows = []
    for sid in sorted(exited_isins):
        buys, sells = [], []
        for t in txs:
            if str(t.get("isin") or "").strip().upper() != sid:
                continue
            try:
                dd = ea._to_date(ea._tx_date(t))
            except (TypeError, ValueError):
                continue
            amt = abs(float(t.get("net_amount") or 0.0))
            side = str(t.get("buy_sell") or "").strip().upper()
            if side in ("BUY", "OPENING", "OPEN", "OPENING_POSITION"):
                buys.append((dd, amt))
            elif side == "SELL":
                sells.append((dd, amt))
        if not buys or not sells:
            continue
        first_buy = min(d for d, _ in buys)
        final_sell = max(d for d, _ in sells)
        if final_sell < first_buy:
            continue
        deployed = sum(a for _, a in buys)
        exit_val = sum(a for _, a in sells)
        pnl = exit_val - deployed
        pnl_pct = (pnl / deployed * 100.0) if deployed else None
        rx = ea.stock_xirr(txs, ctx.dividend_flows, sid, first_buy, final_sell)
        exited_rows.append({
            "Stock": _sec_name(sid, txs, holdings),
            "Sector": sector_map.get(sid) or "",
            "Holding Period": f"{first_buy} to {final_sell}",
            "Deployed": round(deployed, 2),
            "Exit Value": round(exit_val, 2),
            "P&L": round(pnl, 2),
            "P&L %": (None if pnl_pct is None else round(pnl_pct, 2)),
            "Realized XIRR %": (None if rx is None else round(rx * 100.0, 2)),
        })

    st.markdown("#### Currently Held Equities")
    ui.safe_dataframe(
        pd.DataFrame(current_rows),
        key="eq_tab_held_returns",
        empty_message="No currently held equity positions.",
    )

    st.markdown("#### Sold Equities")
    ui.safe_dataframe(
        pd.DataFrame(exited_rows),
        key="eq_tab_sold_returns",
        empty_message="No sold equity positions.",
    )


def render(ctx: AppContext) -> None:
    f = ctx.filters
    st.markdown("### Direct Equity")
    people = _load_direct_equity_people(ctx.xirr_db_path)
    # ---- Person selection: checkboxes for multi-person plan building ----
    _de_all_persons = sorted({name for _pid, name in people})
    if not _de_all_persons:
        _de_all_persons = ["Deepak", "Reema"]

    _de_saved_persons = st.session_state.get("de_selected_persons", _de_all_persons[:1])
    _de_saved_persons = [p for p in _de_saved_persons if p in _de_all_persons] or _de_all_persons[:1]

    _de_cb_cols = st.columns(min(len(_de_all_persons) + 1, 5))
    _de_select_all = _de_cb_cols[0].checkbox(
        "Select All",
        value=set(_de_saved_persons) == set(_de_all_persons),
        key="de_profile_select_all_cb",
    )
    _de_selected_persons: list[str] = []
    for _i, _p in enumerate(_de_all_persons):
        _col_idx = (_i + 1) % len(_de_cb_cols)
        _default_checked = _p in _de_saved_persons
        if _de_select_all:
            _default_checked = True
        if _de_cb_cols[_col_idx].checkbox(_p, value=_default_checked, key=f"de_profile_cb_{_p}"):
            _de_selected_persons.append(_p)

    if not _de_selected_persons:
        st.warning("Select at least one person.")
        _de_selected_persons = _de_saved_persons

    st.session_state["de_selected_persons"] = _de_selected_persons

    # Single person → scoped; multiple → "All (Combined)"
    _de_selected_person_id = None
    _de_selected_person_name = _de_selected_persons[0] if len(_de_selected_persons) == 1 else "All (Combined)"
    if len(_de_selected_persons) == 1:
        for _pid, _pname in people:
            if _pname == _de_selected_persons[0]:
                _de_selected_person_id = _pid
                break

    st.session_state["direct_equity_person_id"] = _de_selected_person_id
    st.caption(
        f"Profile: {_de_selected_person_name} · Monthly Direct Equity Decision Engine - "
        "action cards, SIP planner, sector guardrails and walk-forward backtester."
    )
    if not f.show_equity:
        st.info("Select Direct Equity in the sidebar Asset type filter to view this page.")
        return

    direct_equity_ctx = _direct_equity_profile_context(
        ctx, _de_selected_person_id, _de_selected_person_name
    )
    tab_action, tab_sector, tab_backtest = st.tabs([
        "Monthly Action & SIP Engine",
        "Return and sector concentration",
        "Strategy Backtester (3Y / 4Y / 5Y / 6Y / 7Y)",
    ])
    with tab_action:
        _render_stage4_action_center(direct_equity_ctx)
        st.divider()
        _render_stage4_planner(direct_equity_ctx)
    with tab_sector:
        _render_sector_breakdowns(direct_equity_ctx)
        st.divider()
        _render_stock_attribution(direct_equity_ctx)
    with tab_backtest:
        _render_stage4_backtester(direct_equity_ctx)
