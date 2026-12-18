"""UI helpers for MF analytics: cached context loading + combined-exposure view."""
from __future__ import annotations

import pandas as pd
import streamlit as st

from app.context import AppContext


def equity_weights(holdings) -> tuple[dict[str, float], float]:
    """Return ({isin: weight_pct_of_equity}, equity_total_value)."""
    if holdings is None or getattr(holdings, "empty", True):
        return {}, 0.0
    total = 0.0
    rows = []
    for _, r in holdings.iterrows():
        try:
            cv = float(r.get("current_value") or 0)
        except (TypeError, ValueError):
            cv = 0.0
        isin = str(r.get("isin") or "").strip().upper()
        rows.append((isin, cv))
        total += cv
    weights = {isin: (cv / total * 100 if total > 0 and isin else 0.0) for isin, cv in rows}
    return weights, total


def _slug(name: str) -> str:
    import re
    return re.sub(r"[^a-z0-9]+", "_", str(name).lower()).strip("_") or "person"


def get_mf_context(ctx: AppContext, portfolio_folder: str = "data/mf") -> dict:
    """Load (and cache per session) the MF analytics context."""
    direct_weights, _ = equity_weights(ctx.holdings)
    from pathlib import Path

    from app.shared import resolve_person_name

    person = resolve_person_name(
        getattr(ctx, "xirr_db_path", "data/xirr.sqlite3"),
        getattr(ctx.filters, "person_id", None),
        getattr(ctx.filters, "person_name", None),
    )
    folder = portfolio_folder
    if person:
        folder = str(Path(portfolio_folder) / _slug(person))
    key = "mf_context_" + (_slug(person) if person else "all") + "-" + str(sum(1 for _r,_d,_fs in __import__("os").walk(folder) for _f in _fs)) + "-" + str(getattr(ctx.filters, "end_date", ""))
    if key not in st.session_state:
        try:
            from mf.service import load_mf_context
            st.session_state[key] = load_mf_context(
                folder=folder,
                fetch_nav=False,
                direct_holdings=direct_weights,
                end_date=str(ctx.filters.end_date) if ctx.filters.end_date else None,
            )
        except Exception as e:  # noqa: BLE001
            st.session_state[key] = {"has_mf_data": False, "error": str(e)}
    return st.session_state[key]


def mf_xirr_scope_caption(profile: str | None, include_closed: bool, nav_as_of_date) -> str:
    """Describe the profile and valuation scope used for a displayed MF XIRR."""
    profile_label = profile or "All people"
    mode = "active + closed" if include_closed else "active holdings"
    nav_date = str(nav_as_of_date or "unavailable")[:10]
    return f"Profile: {profile_label} · Mode: {mode} · NAV as of {nav_date}"


def combined_exposure_view(ctx: AppContext, mf: dict) -> list[dict]:
    """Return combined direct+indirect exposure as % of the total (equity+MF) portfolio."""
    from mf.overlap import combine_with_direct_equity

    direct_weights, equity_total = equity_weights(ctx.holdings)
    mf_total = float(mf.get("total_value") or 0.0)
    combined_total = equity_total + mf_total
    if combined_total <= 0:
        return []
    mf_share = mf_total / combined_total
    indirect_scaled: dict[str, dict] = {}
    for isin, rec in (mf.get("indirect_exposure") or {}).items():
        indirect_scaled[isin] = {
            "stock_name": rec.get("stock_name"),
            "sector": rec.get("sector"),
            "market_cap": rec.get("market_cap"),
            "indirect_pct": float(rec.get("indirect_pct") or 0.0) * mf_share,
        }
    direct_scaled = {isin: w * equity_total / combined_total for isin, w in direct_weights.items()}
    return combine_with_direct_equity(indirect_scaled, direct_scaled)


def scheme_table(mf: dict) -> pd.DataFrame:
    """Flatten per-scheme rows into a display DataFrame (analytics summarised)."""
    rows = []
    for r in mf.get("scheme_rows", []):
        s = r.get("analytics", {}) or {}
        tr = s.get("trailing_returns", {}) or {}
        rows.append({
            "scheme_code": r.get("scheme_code"),
            "scheme_name": r.get("scheme_name"),
            "category": r.get("category"),
            "units": r.get("units"),
            "nav": r.get("nav"),
            "current_value": r.get("current_value"),
            "invested": r.get("invested"),
            "unrealized_gain": r.get("unrealized_gain"),
            "xirr": r.get("xirr"),
            "1y": tr.get("1y"),
            "3y": tr.get("3y"),
            "5y": tr.get("5y"),
            "volatility": s.get("annualized_volatility"),
            "max_drawdown": (s.get("max_drawdown") or {}).get("max_drawdown"),
            "sharpe": s.get("sharpe_ratio"),
            "nav_status": r.get("nav_status"),
        })
    return pd.DataFrame(rows)


def get_canonical_mf_summary(ctx: AppContext, as_of_date=None) -> dict:
    """Return canonical MF valuation and true pooled XIRR scoped to the active person or all people."""
    from datetime import date as _date
    from app.context import Filters, build_context, _xirr_db
    from app.pages.holdings_research import (
        _legacy_summary_values,
        _scheme_rows,
        _load_nav_series_map,
        _portfolio_xirr,
        pp_perf,
    )
    from app.pages.portfolio import _mf_scope
    from src.people import PersonStore

    target_date = as_of_date or getattr(ctx.filters, "end_date", None) or _date.today()
    if not isinstance(target_date, _date):
        target_date = _date.fromisoformat(str(target_date)[:10])

    person_id = getattr(ctx.filters, "person_id", None)
    person_name = getattr(ctx.filters, "person_name", None)

    if person_id is not None or person_name:
        summary = _legacy_summary_values(ctx)
        summary["as_of_date"] = target_date.isoformat()
        summary["profile"] = person_name or str(person_id or "All people")
        return summary

    people: list[dict] = []
    try:
        db_path = str(getattr(ctx, "xirr_db_path", _xirr_db())).replace("sqlite:///", "", 1)
        people = PersonStore(db_path).list_people() or []
    except Exception:  # noqa: BLE001
        people = []

    if not people:
        summary = _legacy_summary_values(ctx)
        summary["as_of_date"] = target_date.isoformat()
        summary["profile"] = "All people"
        return summary

    tot_val = 0.0
    tot_inv = 0.0
    tot_gain = 0.0
    all_rows = []
    all_txs = []
    has_any = False

    for p in people:
        pid = p.get("id") if isinstance(p, dict) else getattr(p, "id", None)
        pname = p.get("name") if isinstance(p, dict) else getattr(p, "name", None)
        p_ctx = build_context(
            Filters(
                start_date=getattr(ctx.filters, "start_date", None),
                end_date=target_date,
                asset_type=getattr(ctx.filters, "asset_type", "All"),
                stock_status=getattr(ctx.filters, "stock_status", "all"),
                dividend_mode=getattr(ctx.filters, "dividend_mode", "gross"),
                person_id=pid,
                person_name=pname,
            )
        )
        s = _legacy_summary_values(p_ctx)
        if s.get("has_data"):
            has_any = True
            tot_val += float(s.get("mf_val") or 0.0)
            tot_inv += float(s.get("mf_inv") or 0.0)
            tot_gain += float(s.get("gain") or 0.0)
            _mf, _nav, mf_txs, _folder = _mf_scope(p_ctx)
            _rows, _nav2, _gains, _tc, _tm, _txs = _scheme_rows(p_ctx)
            if _rows:
                all_rows.extend(_rows)
            tx_list = _txs or mf_txs or []
            if tx_list:
                all_txs.extend(tx_list)

    if has_any and all_txs:
        pooled = pp_perf.compute_canonical_mf_summary(
            rows=all_rows,
            mf_txs=all_txs,
            nav_series_loader=_load_nav_series_map,
            fallback_portfolio_xirr=_portfolio_xirr,
            as_of_date=target_date,
            total_cost_override=tot_inv,
            total_mv_override=tot_val,
            person_id=None,
            include_closed=True,
            include_switches=True,
            include_charges=False,
        )
        pooled["as_of_date"] = target_date.isoformat()
        pooled["profile"] = "All people"
        return pooled

    return {
        "mf_val": tot_val,
        "mf_inv": tot_inv,
        "gain": tot_gain,
        "xirr": None,
        "has_data": has_any,
        "as_of_date": target_date.isoformat(),
        "profile": "All people",
    }


def _person_period_mf_xirr(p_ctx: AppContext, start_date, end_date) -> float | None:
    """Compute MF XIRR over [start_date, end_date] for a single-person context."""
    result = _person_period_mf_xirr_result(p_ctx, start_date, end_date)
    return result.get("xirr")


def _person_period_mf_xirr_result(p_ctx: AppContext, start_date, end_date) -> dict:
    """Return shared-engine MF XIRR details for one person and period."""
    from app.pages.holdings_research import _scheme_rows, _load_nav_series_map
    from src.mf.personal_performance import compute_mf_xirr

    rows, _nav, _gains, _cost, total_mv, txs = _scheme_rows(p_ctx)
    codes = sorted({
        str(row.get("scheme_code") or "").strip()
        for row in rows or [] if row.get("scheme_code")
    } | {
        str(tx.get("scheme_code") or "").strip()
        for tx in txs or [] if tx.get("scheme_code")
    })
    isins = {
        str(row.get("scheme_code") or "").strip(): str(row.get("isin") or "").strip()
        for row in rows or [] if row.get("scheme_code") and row.get("isin")
    }
    series_by_scheme = _load_nav_series_map(codes, isins) if codes else {}
    return compute_mf_xirr(
        txs,
        series_by_scheme,
        person_id=getattr(p_ctx.filters, "person_id", None),
        include_closed=True,
        as_of_date=end_date,
        include_switches=True,
        include_charges=False,
        start_date=start_date,
        total_value_override=total_mv if start_date is None else None,
    )


def get_canonical_mf_period_xirr(ctx: AppContext, start_date, end_date) -> float | None:
    """Return MF XIRR (as a decimal, e.g. 0.1509 for 15.09%) for [start_date, end_date]."""
    from src.mf.personal_performance import compute_mf_xirr

    flows = get_canonical_mf_period_flows(ctx, start_date, end_date)
    result = compute_mf_xirr(
        [],
        {},
        person_id=getattr(ctx.filters, "person_id", None),
        include_closed=True,
        as_of_date=end_date,
        include_switches=True,
        include_charges=False,
        start_date=start_date,
        cashflows_override=flows,
    )
    rate = result.get("xirr")
    return float(rate) if rate is not None else None


def _person_period_mf_flows(p_ctx: AppContext, start_date, end_date) -> list[tuple]:
    """Return MF cashflows [(date, amount), ...] over [start_date, end_date] for one person."""
    return _person_period_mf_xirr_result(p_ctx, start_date, end_date).get("cashflows", [])


def get_canonical_mf_period_flows(ctx: AppContext, start_date, end_date) -> list[tuple]:
    """Return canonical MF cashflows [(iso_date, amount), ...] over [start_date, end_date]."""
    from app.context import Filters, build_context, _xirr_db
    from src.people import PersonStore

    person_id = getattr(ctx.filters, "person_id", None)
    person_name = getattr(ctx.filters, "person_name", None)

    if person_id is not None or person_name:
        return _person_period_mf_flows(ctx, start_date, end_date)

    people: list[dict] = []
    try:
        db_path = str(getattr(ctx, "xirr_db_path", _xirr_db())).replace("sqlite:///", "", 1)
        people = PersonStore(db_path).list_people() or []
    except Exception:  # noqa: BLE001
        people = []

    if not people:
        return _person_period_mf_flows(ctx, start_date, end_date)

    combined: list[tuple] = []
    for p in people:
        pid = p.get("id") if isinstance(p, dict) else getattr(p, "id", None)
        pname = p.get("name") if isinstance(p, dict) else getattr(p, "name", None)
        p_ctx = build_context(
            Filters(
                start_date=getattr(ctx.filters, "start_date", None),
                end_date=getattr(ctx.filters, "end_date", None),
                asset_type=getattr(ctx.filters, "asset_type", "All"),
                stock_status=getattr(ctx.filters, "stock_status", "all"),
                dividend_mode=getattr(ctx.filters, "dividend_mode", "gross"),
                person_id=pid,
                person_name=pname,
            )
        )
        combined.extend(_person_period_mf_flows(p_ctx, start_date, end_date))
    return combined


def get_canonical_consolidated_xirr(
    ctx: AppContext,
    start_date=None,
    end_date=None,
    equity_xirr: float | None = None,
    mf_xirr: float | None = None,
    equity_val: float = 0.0,
    mf_val: float = 0.0,
    equity_flows=None,
    mf_flows=None,
    since_inception: bool = False,
) -> float | None:
    """Single source of truth for consolidated Equity + MF XIRR across portfolio views."""
    from datetime import date as _d
    from src.xirr import compute_xirr

    f = ctx.filters
    show_eq = bool(getattr(f, "show_equity", True))
    show_mf = bool(getattr(f, "show_mf", True))
    asset_type = getattr(f, "asset_type", "All")

    if mf_xirr is None and show_mf:
        canon = get_canonical_mf_summary(ctx, as_of_date=end_date)
        mf_x_pct = canon.get("xirr")
        if mf_x_pct is not None:
            mf_xirr = float(mf_x_pct) / 100.0
        if not mf_val:
            mf_val = float(canon.get("mf_val") or 0.0)

    if asset_type == "Mutual Funds" and mf_xirr is not None:
        return mf_xirr
    if asset_type == "Direct Equity" and equity_xirr is not None:
        return equity_xirr

    if since_inception or start_date is None:
        parts: list[tuple[float, float]] = []
        if show_eq and float(equity_val or 0.0) > 0 and equity_xirr is not None:
            parts.append((float(equity_val), float(equity_xirr)))
        if show_mf and float(mf_val or 0.0) > 0 and mf_xirr is not None:
            parts.append((float(mf_val), float(mf_xirr)))
        w_tot = sum(w for w, _ in parts)
        if w_tot > 0:
            return sum(w * r for w, r in parts) / w_tot

    combined: list[tuple] = []
    if show_eq and equity_flows:
        for item in equity_flows:
            try:
                dt_v = item[0]
                if isinstance(dt_v, _d):
                    dt_v = dt_v.isoformat()
                combined.append((str(dt_v)[:10], float(item[1])))
            except (TypeError, ValueError, IndexError):
                continue
    if show_mf and mf_flows:
        for item in mf_flows:
            try:
                dt_v = item[0]
                if isinstance(dt_v, _d):
                    dt_v = dt_v.isoformat()
                combined.append((str(dt_v)[:10], float(item[1])))
            except (TypeError, ValueError, IndexError):
                continue

    if len(combined) < 2:
        return None
    try:
        return compute_xirr(combined)
    except Exception:  # noqa: BLE001
        return None