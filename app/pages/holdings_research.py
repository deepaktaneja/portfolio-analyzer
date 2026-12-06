"""Mutual Funds Annual Review & Rebalancing (page 3 — Mutual Funds).

A legacy summary block (period-scoped MF metrics, scheme table, asset-class
concentration bar chart, fund overlap, fund quality) is rendered first,
followed by four Annual Review & Rebalancing sections, all scoped by the
active Person / Family filter:
  1. Current Allocation & Scheme XIRR
  2. AI-Assisted Target Allocation (Current vs. Desired)
  3. Interactive Allocation Backtester (Tweaks + Calendar Returns & Drawdowns)
  4. Tax-Aware Annual Rebalancing Plan (India FY 2026-27)

Reuses: mf.service, mf.analytics, mf.backtesting, mf.accounting, mf.data,
        src.xirr, copilot.engine, app.mf_ui, app.shared.

Nothing here touches Stage 4C (performance/stage4_*), the equity backtest, or
any existing equity page.
"""
from __future__ import annotations

import re
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pandas as pd
import streamlit as st
from sqlalchemy import text as sql_text

from app.components import ui
from app.context import AppContext
from app.mf_ui import get_mf_context
from app.shared import fmt_pct, inr, resolve_person_name
from copilot.config import load_copilot_config
from copilot.engine import answer as copilot_answer
from market_data.repository import MarketDataStore
from mf.accounting import calculate_realized_unrealized_gains, get_scheme_fifo_lots
from mf.backtesting import backtest_allocation
from mf.data import MFDataService
from mf.service import (
    BUY_SIDES,
    DIVIDEND_SIDES,
    SELL_SIDES,
    _load_transactions_from_folder,
)
from models.mf_analytics import get_mf_analytics_engine
from src.xirr import annualize_pct, compute_xirr

UTC = ZoneInfo("UTC")

BUCKETS: list[str] = ["Large Cap", "Mid Cap", "Small Cap", "International", "Debt"]
BUCKET_COLORS = {
    "Large Cap": "#1f77b4",
    "Mid Cap": "#ff7f0e",
    "Small Cap": "#2ca02c",
    "International": "#d62728",
    "Debt": "#9467bd",
}
LTCG_EXEMPTION = 1_25_000.0  # ₹1.25 lakh equity LTCG exemption per PAN (FY 2026-27)
EQUITY_STCG_RATE = 0.20      # equity STCG (holding <= 12 months)
INTL_LTCG_RATE = 0.125       # international MF LTCG (> 24 months), no exemption
EQUITY_LTCG_RATE = 0.125     # equity MF LTCG (> 12 months), above ₹1.25L exemption


def _mf_folder(ctx: AppContext) -> str:
    """Person-scoped MF statement folder (mirrors app/pages/portfolio.py)."""
    person = resolve_person_name(
        ctx.xirr_db_path,
        getattr(ctx.filters, "person_id", None),
        getattr(ctx.filters, "person_name", None),
    )
    if not person:
        return "data/mf"
    slug = re.sub(r"[^a-z0-9]+", "_", str(person).lower()).strip("_") or "person"
    return str(__import__("pathlib").Path("data/mf") / slug)


def _override_table(conn) -> None:
    conn.execute(
        sql_text(
            """
            CREATE TABLE IF NOT EXISTS mf_bucket_override (
                scheme_code TEXT PRIMARY KEY,
                bucket TEXT NOT NULL,
                source TEXT,
                updated_at TEXT
            )
            """
        )
    )


def load_bucket_overrides() -> dict[str, str]:
    """Return {scheme_code: bucket} manual overrides from the MF analytics DB."""
    try:
        engine = get_mf_analytics_engine()
        with engine.begin() as conn:
            _override_table(conn)
            rows = conn.execute(
                sql_text("SELECT scheme_code, bucket FROM mf_bucket_override")
            ).fetchall()
        return {str(r[0]).strip().upper(): str(r[1]) for r in rows}
    except Exception:  # noqa: BLE001 — DB may be absent/uninitialised offline
        return {}


def save_bucket_override(scheme_code: str, bucket: str, source: str = "manual") -> None:
    """Persist (upsert) a manual bucket override for a scheme code."""
    try:
        engine = get_mf_analytics_engine()
        with engine.begin() as conn:
            _override_table(conn)
            conn.execute(
                sql_text(
                    "INSERT INTO mf_bucket_override (scheme_code, bucket, source, updated_at) "
                    "VALUES (:code, :bucket, :source, :updated_at) "
                    "ON CONFLICT(scheme_code) DO UPDATE SET "
                    "bucket=excluded.bucket, source=excluded.source, "
                    "updated_at=excluded.updated_at"
                ),
                {
                    "code": str(scheme_code).strip().upper(),
                    "bucket": bucket,
                    "source": source,
                    "updated_at": datetime.now(UTC).isoformat(),
                },
            )
    except Exception:  # noqa: BLE001, S110
        pass


def delete_bucket_override(scheme_code: str) -> None:
    try:
        engine = get_mf_analytics_engine()
        with engine.begin() as conn:
            _override_table(conn)
            conn.execute(
                sql_text("DELETE FROM mf_bucket_override WHERE scheme_code=:code"),
                {"code": str(scheme_code).strip().upper()},
            )
    except Exception:  # noqa: BLE001, S110
        pass


def classify_bucket(
    scheme_code: str | None,
    category: str | None,
    scheme_name: str | None,
    overrides: dict[str, str],
) -> tuple[str, str]:
    """Classify one scheme into one of the 5 buckets.

    Resolution order: (1) manual SQLite override, (2) scheme-category metadata,
    (3) keyword fallback on scheme name. Returns (bucket, source).
    """
    code = str(scheme_code or "").strip().upper()
    if code and code in overrides:
        return overrides[code], "override"
    text = f"{category or ''} {scheme_name or ''}".lower()
    if any(k in text for k in ("international", "foreign", "overseas", "usbf", "nasdaq", "intl")):
        return "International", "metadata"
    if any(
        k in text
        for k in (
            "debt", "liquid", "overnight", "gilt", "bond", "corporate bond",
            "credit risk", "money market", "psu", "sdl",
        )
    ):
        return "Debt", "metadata"
    if any(
        k in text
        for k in ("large cap", "flexi cap", "focused", "dividend yield",
                  "value fund", "contra")
    ):
        return "Large Cap", "metadata"
    if "mid cap" in text:
        return "Mid Cap", "metadata"
    if "small cap" in text:
        return "Small Cap", "metadata"
    if any(k in text for k in ("hybrid", "balanced", "multi asset", "arbitrage",
                               "equity savings")):
        return "Debt", "metadata"
    return "Large Cap", "fallback"


def _scheme_rows(ctx: AppContext) -> tuple[list[dict], dict, dict, float, float, list]:
    """Person-scoped scheme rows enriched with bucket + FIFO cost basis.

    Returns (rows, nav_by_scheme, gains_by_code, total_cost, total_market_value).
    """
    mf = get_mf_context(ctx)
    if not mf or not mf.get("has_mf_data"):
        return [], {}, {}, 0.0, 0.0, []

    folder = _mf_folder(ctx)
    mf_txs = _load_transactions_from_folder(folder)

    nav_by_scheme: dict[str, float] = {}
    for r in mf.get("scheme_rows", []):
        code = str(r.get("scheme_code") or "")
        nav = r.get("nav")
        if code and nav:
            nav_by_scheme[code] = float(nav)

    from decimal import Decimal

    nav_data = {code: Decimal(str(v)) for code, v in nav_by_scheme.items() if v}
    gains_by_code = calculate_realized_unrealized_gains(mf_txs, nav_data) or {}

    overrides = load_bucket_overrides()
    rows: list[dict] = []
    for r in mf.get("scheme_rows", []):
        code = str(r.get("scheme_code") or "")
        name = r.get("scheme_name") or code
        category = r.get("category")
        bucket, bsrc = classify_bucket(code, category, name, overrides)
        mv = float(r.get("current_value") or 0)
        cost = float(gains_by_code.get(code, {}).get("remaining_cost") or 0)
        xirr = r.get("xirr")
        units = float(r.get("units") or 0)
        nav = float(r.get("nav") or 0)
        rows.append(
            {
                "scheme_code": code,
                "scheme_name": name,
                "category": category,
                "bucket": bucket,
                "bucket_source": bsrc,
                "units": units,
                "nav": nav,
                "cost": round(cost, 2),
                "market_value": round(mv, 2),
                "unrealized": round(mv - cost, 2),
                "xirr": xirr,
                "xirr_pct": annualize_pct(xirr) if xirr is not None else None,
                "weight_cost": 0.0,
                "weight_mv": 0.0,
            }
        )

    total_cost = sum(r["cost"] for r in rows)
    total_mv = sum(r["market_value"] for r in rows)
    for r in rows:
        r["weight_cost"] = round(r["cost"] / total_cost * 100, 2) if total_cost else 0.0
        r["weight_mv"] = round(r["market_value"] / total_mv * 100, 2) if total_mv else 0.0
    return rows, nav_by_scheme, gains_by_code, total_cost, total_mv, mf_txs


def _bucket_pie_figure(bucket_values: dict[str, float]):
    """Build a plotly pie figure for {bucket: value} allocation data."""
    import plotly.graph_objects as go

    labels = list(bucket_values)
    values = [float(bucket_values[b]) for b in labels]
    fig = go.Figure(
        go.Pie(
            labels=labels,
            values=values,
            hole=0.55,
            marker={"colors": [BUCKET_COLORS[b] for b in labels]},
            textinfo="percent+label",
            textposition="inside",
        )
    )
    fig.update_layout(
        height=230, margin={"t": 10, "b": 10, "l": 10, "r": 10}, showlegend=False
    )
    return fig


def _render_section1_allocation(ctx: AppContext) -> None:
    """Section 1: bucket-wise + scheme-wise cost vs market value and scheme XIRR."""
    ui.section("1 · Current Allocation & Scheme XIRR",
               "Bucket-wise and scheme-wise cost vs market value, plus scheme-level XIRR.")
    rows, _nav, _gains, total_cost, total_mv, mf_txs = _scheme_rows(ctx)
    if not rows:
        st.info(
            "No mutual fund data found for the selected person. "
            "Import MF statements (and NAVs) in Data & Settings to view this section."
        )
        return

    # ---- Bucket breakdown ----
    bucket_data = {b: {"cost": 0.0, "market_value": 0.0} for b in BUCKETS}
    for r in rows:
        bucket_data[r["bucket"]]["cost"] += r["cost"]
        bucket_data[r["bucket"]]["market_value"] += r["market_value"]

    st.markdown("##### Asset-bucket breakdown (cost vs market value)")
    c1, c2 = st.columns([0.55, 0.45])
    with c1:
        bdf = pd.DataFrame(
            [
                {
                    "Bucket": b,
                    "Cost (₹)": round(bucket_data[b]["cost"], 2),
                    "Market Value (₹)": round(bucket_data[b]["market_value"], 2),
                    "Cost %": round(bucket_data[b]["cost"] / total_cost * 100, 1)
                    if total_cost
                    else 0.0,
                    "MV %": round(bucket_data[b]["market_value"] / total_mv * 100, 1)
                    if total_mv
                    else 0.0,
                }
                for b in BUCKETS
                if bucket_data[b]["market_value"] > 0
            ]
        )
        ui.safe_dataframe(bdf, empty_message="No bucket data.")
    with c2:
        cost_series = pd.Series(
            {b: bucket_data[b]["cost"] for b in BUCKETS if bucket_data[b]["cost"] > 0}
        )
        mv_series = pd.Series(
            {b: bucket_data[b]["market_value"] for b in BUCKETS
             if bucket_data[b]["market_value"] > 0}
        )
        st.caption("Allocated by invested (cost) amount")
        if not cost_series.empty:
            st.plotly_chart(_bucket_pie_figure(dict(cost_series)), width="stretch")
        else:
            st.caption("No cost data.")
        st.caption("Allocated by market value")
        if not mv_series.empty:
            st.plotly_chart(_bucket_pie_figure(dict(mv_series)), width="stretch")
        else:
            st.caption("No market value data.")

    # ---- Blended portfolio XIRR from combined MF cash flows ----
    end_s = (
        str(ctx.filters.end_date)[:10]
        if getattr(ctx.filters, "end_date", None)
        else date.today().isoformat()
    )
    flows: list[tuple[str, float]] = []
    for t in (mf_txs or []):
        d = str(t.get("trade_date") or "")[:10]
        if not d:
            continue
        side = str(t.get("side") or "").upper()
        amt = abs(float(t.get("amount") or 0))
        if amt <= 0:
            continue
        if side in BUY_SIDES:
            flows.append((d, -amt))
        elif side in SELL_SIDES or side in DIVIDEND_SIDES:
            flows.append((d, amt))
    if total_mv > 0:
        flows.append((end_s, total_mv))
    blended_xirr = compute_xirr(flows) if flows else None

    k1, k2, k3, k4 = st.columns(4)
    k1.metric("Total Cost (₹)", inr(total_cost))
    k2.metric("Market Value (₹)", inr(total_mv))
    k3.metric("Unrealized P&L (₹)", inr(total_mv - total_cost))
    k4.metric("Portfolio Blended XIRR",
              fmt_pct(blended_xirr) if blended_xirr is not None else "N/A")

    # ---- Scheme-level detail ----
    st.markdown("##### Scheme-level detail (cost vs market value & XIRR)")
    show_nil = st.checkbox(
        "Show nil-holding funds (default: only currently held MF)",
        value=False,
        key="mf_show_nil_holding",
    )
    display_rows = rows if show_nil else [
        r for r in rows if float(r.get("market_value") or 0) > 0
    ]
    sdf = pd.DataFrame(display_rows)
    if not sdf.empty:
        sdf = sdf.sort_values("market_value", ascending=False)
        show = sdf[
            ["scheme_name", "bucket", "bucket_source", "cost", "market_value",
             "unrealized", "weight_cost", "weight_mv", "xirr_pct", "units", "nav"]
        ].copy()
        show.columns = [
            "Scheme", "Bucket", "Source", "Cost (₹)", "Mkt Value (₹)",
            "Unrealized P&L (₹)", "Weight % (Cost)", "Weight % (MV)",
            "XIRR %", "Units", "NAV",
        ]
        for col in ("Cost (₹)", "Mkt Value (₹)", "Unrealized P&L (₹)"):
            show[col] = show[col].map(lambda v: f"{v:,.0f}")
        for col in ("Weight % (Cost)", "Weight % (MV)", "XIRR %"):
            show[col] = show[col].map(lambda v: f"{v:.2f}" if v is not None else "N/A")
        ui.safe_dataframe(show, empty_message="No schemes to display.")
        st.caption(
            "Source = classification provenance (override / category metadata / fallback). "
            "Cost = FIFO cost of units still held (per mf.accounting)."
        )


def _rule_based_target_allocation(age: int, risk: str, horizon: int,
                                  target_return: float) -> dict[str, float]:
    """Deterministic rule-based target allocation (always reproducible)."""
    equity = max(20, min(90, 110 - int(age)))
    if horizon >= 10:
        equity = min(90, equity + 5)
    elif horizon <= 3:
        equity = max(20, equity - 10)
    debt = 100 - equity
    splits = {
        "Conservative": {"Large Cap": 0.60, "Mid Cap": 0.20, "Small Cap": 0.10, "International": 0.10},
        "Moderate": {"Large Cap": 0.50, "Mid Cap": 0.25, "Small Cap": 0.15, "International": 0.10},
        "Aggressive": {"Large Cap": 0.40, "Mid Cap": 0.30, "Small Cap": 0.20, "International": 0.10},
    }.get(risk, {"Large Cap": 0.50, "Mid Cap": 0.25, "Small Cap": 0.15, "International": 0.10})
    alloc = {b: round(equity * splits[b], 1) for b in
             ("Large Cap", "Mid Cap", "Small Cap", "International")}
    alloc["Debt"] = round(debt, 1)
    total = round(sum(alloc.values()), 1)
    if total != 100:
        key = max(alloc, key=alloc.get)
        alloc[key] = round(alloc[key] + round(100 - total, 1), 1)
    return alloc


def _deterministic_rationale(age: int, risk: str, horizon: int, target_return: float,
                             alloc: dict[str, float]) -> str:
    return (
        f"Rule-based glide path: equity ≈ {110 - age}% (age-based), "
        f"{'raised' if horizon >= 10 else 'moderated'} for a {horizon}-year horizon. "
        f"'{risk}' profile splits equity "
        f"{alloc['Large Cap']}/{alloc['Mid Cap']}/{alloc['Small Cap']}/{alloc['International']}% "
        f"across Large/Mid/Small/International; debt {alloc['Debt']}%. "
        f"Target {target_return}% p.a. is a sanity reference only "
        f"({'above typical long-term equity expectations' if target_return > 12 else 'within a reasonable band'})."
    )


def _llm_available() -> bool:
    try:
        cfg = load_copilot_config()
        if not cfg.get("llm", {}).get("enabled", False):
            return False
        from research.llm import LLMClient
        settings = getattr(LLMClient(), "settings", None)
        return bool(getattr(settings, "gemini_api_key", None)
                    or getattr(settings, "openrouter_api_key", None))
    except Exception:  # noqa: BLE001
        return False


def _ai_recommend_allocation(age: int, risk: str, horizon: int, target_return: float,
                             ctx: AppContext) -> tuple[dict[str, float], str, bool]:
    """Return (allocation, rationale, used_llm). Numbers are always rule-based.

    The copilot LLM backend is asked for the rationale only when an API key is
    configured; this mirrors the copilot design (figures come from deterministic
    code, the LLM only phrases the explanation). Falls back to a deterministic
    rationale when no key is configured.
    """
    alloc = _rule_based_target_allocation(age, risk, horizon, target_return)
    rationale = _deterministic_rationale(age, risk, horizon, target_return, alloc)
    used_llm = False
    if _llm_available():
        try:
            question = (
                "Give a short 2-3 sentence rationale for this mutual fund allocation: "
                f"Large Cap {alloc['Large Cap']}%, Mid Cap {alloc['Mid Cap']}%, "
                f"Small Cap {alloc['Small Cap']}%, International {alloc['International']}%, "
                f"Debt {alloc['Debt']}%, for a {age}-year-old {risk.lower()} investor "
                f"with a {horizon}-year horizon targeting {target_return}% p.a."
            )
            resp = copilot_answer(question, app_ctx=ctx)
            md = getattr(resp, "answer_markdown", None) or ""
            if md.strip():
                rationale = md
                used_llm = True
        except Exception:  # noqa: BLE001, S110
            pass
    return alloc, rationale, used_llm


def _render_section2_ai_target(ctx: AppContext) -> None:
    """Section 2: investor profile -> target allocation -> current vs desired drift."""
    ui.section("2 · AI-Assisted Target Allocation (Current vs. Desired)",
               "Set a target allocation and see the per-bucket / per-fund drift.")
    rows, _nav, _gains, _total_cost, total_mv, _mf_txs = _scheme_rows(ctx)
    if not rows:
        st.info("Add MF data to set a target allocation.")
        return

    st.markdown("##### Investor profile")
    c1, c2, c3, c4 = st.columns(4)
    with c1:
        age = st.number_input("Age", min_value=18, max_value=100,
                              value=int(st.session_state.get("mf_age", 35)), step=1, key="mf_age")
    with c2:
        risk = st.selectbox("Risk tolerance", ["Conservative", "Moderate", "Aggressive"],
                            index=["Conservative", "Moderate", "Aggressive"].index(
                                st.session_state.get("mf_risk", "Moderate")),
                            key="mf_risk")
    with c3:
        horizon = st.selectbox("Horizon (years)", [3, 5, 7, 10, 15, 20],
                               index=[3, 5, 7, 10, 15, 20].index(
                                   int(st.session_state.get("mf_horizon", 7))),
                               key="mf_horizon")
    with c4:
        target_return = st.number_input("Target expected return (% p.a.)", min_value=0.0,
                                        max_value=30.0,
                                        value=float(st.session_state.get("mf_target_return", 12.0)),
                                        step=0.5, key="mf_target_return")

    col_btn, col_info = st.columns([0.4, 0.6])
    with col_btn:
        ask_ai = st.button("Ask AI for Recommended Allocation", key="mf_ask_ai",
                           type="primary", use_container_width=True)
    with col_info:
        st.caption("Calls the copilot LLM backend for the rationale when an API key is "
                   "configured; otherwise uses a deterministic rule-based glide path.")

    if ask_ai:
        alloc, rationale, used_llm = _ai_recommend_allocation(int(age), risk, int(horizon),
                                                              float(target_return), ctx)
        st.session_state["mf_target_allocation"] = alloc
        st.session_state["mf_target_rationale"] = rationale
        st.session_state["mf_target_used_llm"] = used_llm
        st.success(("LLM-based" if used_llm else "Rule-based") + " recommendation generated.")

    alloc = st.session_state.get("mf_target_allocation")
    rationale = st.session_state.get("mf_target_rationale")
    if not alloc:
        return

    st.markdown("##### Recommended target allocation")
    if rationale:
        st.write(rationale)
    st.caption(f"Method: {'LLM (copilot backend)' if st.session_state.get('mf_target_used_llm') else 'Deterministic rule-based'}; "
               "percentages are rule-based and reproducible.")

    cur_bucket_mv = {b: 0.0 for b in BUCKETS}
    for r in rows:
        cur_bucket_mv[r["bucket"]] += r["market_value"]
    cur_bucket_pct = {b: (cur_bucket_mv[b] / total_mv * 100) if total_mv else 0.0 for b in BUCKETS}

    st.markdown("###### Current vs. desired — by bucket")
    bucket_cmp = []
    for b in BUCKETS:
        target_pct = float(alloc.get(b, 0))
        target_amt = total_mv * target_pct / 100.0
        cur_amt = cur_bucket_mv[b]
        bucket_cmp.append({
            "Bucket": b,
            "Current ₹": round(cur_amt, 0),
            "Current %": round(cur_bucket_pct[b], 1),
            "Target %": target_pct,
            "Target ₹": round(target_amt, 0),
            "Drift ₹": round(target_amt - cur_amt, 0),
            "Drift %": round(target_pct - cur_bucket_pct[b], 1),
        })
    ui.safe_dataframe(pd.DataFrame(bucket_cmp), empty_message="No bucket data.")

    st.markdown("###### Current vs. desired — mapped to your funds")
    fund_rows = []
    for b in BUCKETS:
        bucket_funds = [r for r in rows if r["bucket"] == b]
        bucket_mv = sum(r["market_value"] for r in bucket_funds)
        target_pct = float(alloc.get(b, 0))
        target_amt = total_mv * target_pct / 100.0
        if bucket_funds:
            for r in bucket_funds:
                share = (r["market_value"] / bucket_mv) if bucket_mv > 0 else (1.0 / len(bucket_funds))
                fund_target = target_amt * share
                fund_rows.append({
                    "Bucket": b,
                    "Scheme": r["scheme_name"],
                    "Current ₹": round(r["market_value"], 0),
                    "Target ₹": round(fund_target, 0),
                    "Drift ₹": round(fund_target - r["market_value"], 0),
                })
        fund_rows.append({
            "Bucket": b, "Scheme": "── bucket subtotal ──",
            "Current ₹": round(bucket_mv, 0),
            "Target ₹": round(target_amt, 0),
            "Drift ₹": round(target_amt - bucket_mv, 0),
        })
    ui.safe_dataframe(pd.DataFrame(fund_rows), empty_message="No funds to display.")


BUCKET_INDEX_PROXY = {
    "Large Cap": ["NIFTY100TRI", "NIFTY50TRI"],
    "Mid Cap": ["NIFTYMIDCAP150TRI", "NIFTY500TRI"],
    "Small Cap": ["NIFTYSMALLCAP250TRI", "NIFTY500TRI"],
    "International": [],
    "Debt": [],
}
HORIZON_YEARS = {"3Y": 3, "5Y": 5, "7Y": 7, "Max available": None}


def _cached_nav_series(code: str) -> list[tuple[str, float]]:
    """Read cached AMFI NAV history for a scheme (offline, no network)."""
    try:
        svc = MFDataService(provider="mfapi")
        return svc.cached_nav_history(code) or []
    except Exception:  # noqa: BLE001
        return []


def _index_series(index_id: str, start: str, end: str, market_db: str) -> list[tuple[str, float]]:
    """Return (date, level) series for an index from the local market-data DB."""
    try:
        rows = MarketDataStore(market_db).get_benchmark_history(index_id, str(start)[:10], str(end)[:10])
        out = []
        for r in (rows or []):
            lvl = r.get("level") if r.get("level") is not None else r.get("close")
            if lvl is None:
                continue
            out.append((str(r["trade_date"])[:10], float(lvl)))
        out.sort()
        return out
    except Exception:  # noqa: BLE001
        return []


def _proxy_series_for_bucket(bucket: str, start: str, end: str,
                             market_db: str) -> tuple[list[tuple[str, float]] | None, str | None]:
    for index_id in BUCKET_INDEX_PROXY.get(bucket, []):
        s = _index_series(index_id, start, end, market_db)
        if s:
            return s, index_id
    return None, None


def _first_date(series: list[tuple[str, float]]) -> str | None:
    return series[0][0] if series else None


def _run_allocation_backtest(rows: list[dict], bucket_weights: dict[str, float],
                             horizon_label: str, end_date_s: str,
                             market_db: str) -> dict:
    """Backtest bucket weights -> per-fund weights using cached NAVs + index proxies."""
    end_d = date.fromisoformat(str(end_date_s)[:10])
    years = HORIZON_YEARS.get(horizon_label)
    if years:
        start_d = date(end_d.year - years, end_d.month, min(end_d.day, 28))
    else:
        start_d = date(end_d.year - 15, end_d.month, min(end_d.day, 28))
    start_s = start_d.isoformat()

    scheme_bucket = {str(r["scheme_code"]): r["bucket"] for r in rows if r.get("scheme_code")}
    scheme_mv = {str(r["scheme_code"]): float(r["market_value"] or 0) for r in rows if r.get("scheme_code")}

    nav_series_by_code: dict[str, list[tuple[str, float]]] = {}
    proxy_used: dict[str, str] = {}
    for code, bucket in scheme_bucket.items():
        series = _cached_nav_series(code)
        covers = bool(series) and _first_date(series) <= start_s
        if not covers:
            psrc, pname = _proxy_series_for_bucket(bucket, start_s, str(end_d), market_db)
            if psrc:
                series = psrc
                proxy_used[code] = pname or "index"
        if series:
            nav_series_by_code[code] = series

    bucket_mv = {b: sum(float(r["market_value"] or 0) for r in rows if r["bucket"] == b) for b in BUCKETS}
    bucket_n = {b: sum(1 for r in rows if r["bucket"] == b and r.get("scheme_code") in nav_series_by_code) for b in BUCKETS}

    weights: dict[str, float] = {}
    for code in nav_series_by_code:
        b = scheme_bucket[code]
        bweight = float(bucket_weights.get(b, 0)) / 100.0
        same_bucket_included = bucket_n[b]
        if same_bucket_included > 0:
            share = (scheme_mv.get(code, 0) / bucket_mv[b]) if bucket_mv.get(b, 0) > 0 else (1.0 / same_bucket_included)
        else:
            share = 0.0
        weights[code] = bweight * share

    tw = sum(weights.values())
    if tw > 0:
        weights = {c: w / tw for c, w in weights.items()}

    res = backtest_allocation(nav_series_by_code, weights, start_s, str(end_d), rebalance="monthly")
    res["start"] = start_s
    res["end"] = str(end_d)
    res["proxy_used"] = proxy_used
    res["weights"] = weights
    return res


def _drawdown_series(curve: list[tuple[str, float]]) -> list[tuple[str, float]]:
    out = []
    running_max = 0.0
    for d, v in curve:
        running_max = max(running_max, v)
        dd = (v / running_max - 1.0) * 100.0 if running_max > 0 else 0.0
        out.append((d, round(dd, 2)))
    return out


def _render_section3_backtester(ctx: AppContext) -> None:
    """Section 3: interactive bucket-weight backtester (current vs tweaked)."""
    ui.section("3 · Interactive Allocation Backtester",
               "Tweak bucket weights and backtest current vs. tweaked allocation over 3Y/5Y/7Y/Max.")
    rows, _nav, _gains, _total_cost, total_mv, _mf_txs = _scheme_rows(ctx)
    if not rows:
        st.info("Add MF data to use the backtester.")
        return

    cur_bucket_mv = {b: 0.0 for b in BUCKETS}
    for r in rows:
        cur_bucket_mv[r["bucket"]] += r["market_value"]
    cur_bucket_pct = {b: (cur_bucket_mv[b] / total_mv * 100) if total_mv else 0.0 for b in BUCKETS}

    if "mf_bw" not in st.session_state:
        src = st.session_state.get("mf_target_allocation") or cur_bucket_pct
        st.session_state["mf_bw"] = {b: float(src.get(b, 0.0)) for b in BUCKETS}
    bw = st.session_state["mf_bw"]

    st.markdown("##### Tweak allocation (bucket weights must total 100%)")
    cols = st.columns(5)
    new_bw: dict[str, float] = {}
    for i, b in enumerate(BUCKETS):
        with cols[i]:
            new_bw[b] = st.slider(b, 0.0, 100.0, float(bw.get(b, 0.0)), step=5.0,
                                  key=f"mf_bw_{b}")
    st.session_state["mf_bw"] = new_bw
    total = round(sum(new_bw.values()), 1)
    kcol, ncol = st.columns([0.5, 0.5])
    with kcol:
        if abs(total - 100.0) < 1e-6:
            st.metric("Total weight", f"{total:.1f}% ✔")
        else:
            st.metric("Total weight", f"{total:.1f}%", delta="adjust to 100%")
    with ncol:
        if (
            st.button("Normalize to 100%", key="mf_normalize", use_container_width=True)
            and total > 0
        ):
            st.session_state["mf_bw"] = {b: round(new_bw[b] / total * 100, 1) for b in BUCKETS}
            st.rerun()

    end_date_s = (str(ctx.filters.end_date)[:10]
                  if getattr(ctx.filters, "end_date", None)
                  else date.today().isoformat())
    hcol, _ = st.columns([0.35, 0.65])
    with hcol:
        horizon_opts = list(HORIZON_YEARS.keys())
        cur_h = st.session_state.get("mf_horizon_bt", "7Y")
        if cur_h not in horizon_opts:
            cur_h = "7Y"
        horizon = st.selectbox("Horizon", horizon_opts,
                               index=horizon_opts.index(cur_h),
                               key="mf_horizon_bt")
    run = st.button("Run backtest — current vs tweaked", key="mf_run_backtest",
                    type="primary", use_container_width=True)

    if run:
        cur_weights_bucket = {b: cur_bucket_pct[b] for b in BUCKETS}
        st.session_state["mf_res_cur"] = _run_allocation_backtest(
            rows, cur_weights_bucket, horizon, end_date_s, ctx.market_db_path)
        st.session_state["mf_res_twk"] = _run_allocation_backtest(
            rows, new_bw, horizon, end_date_s, ctx.market_db_path)
        st.session_state["mf_bt_horizon"] = horizon

    res_cur = st.session_state.get("mf_res_cur")
    res_twk = st.session_state.get("mf_res_twk")
    if not (res_cur or res_twk):
        return

    ok_cur = res_cur and res_cur.get("reason") is None
    ok_twk = res_twk and res_twk.get("reason") is None
    if not ok_cur and not ok_twk:
        st.warning("Backtest could not run: insufficient cached NAV/index history for the selected window. "
                   "Import NAVs in Data & Settings, or choose a shorter horizon.")
        if res_cur:
            st.caption(f"Current: {res_cur.get('reason')}")
        if res_twk:
            st.caption(f"Tweaked: {res_twk.get('reason')}")
        return


    st.markdown(f"###### Horizon: {st.session_state.get('mf_bt_horizon', horizon)} "
                f"({res_cur.get('start') if res_cur else res_twk.get('start')} → "
                f"{res_cur.get('end') if res_cur else res_twk.get('end')})")

    # ---- KPI comparison ----
    kcur = (res_cur or {}).get("kpis", {})
    ktwk = (res_twk or {}).get("kpis", {})
    krows = [
        {"Metric": "CAGR %", "Current": kcur.get("cagr_pct"), "Tweaked": ktwk.get("cagr_pct")},
        {"Metric": "Max Drawdown %", "Current": kcur.get("max_drawdown_pct"), "Tweaked": ktwk.get("max_drawdown_pct")},
        {"Metric": "Annualised Volatility %", "Current": kcur.get("annualized_volatility_pct"),
         "Tweaked": ktwk.get("annualized_volatility_pct")},
        {"Metric": "Sharpe Ratio", "Current": kcur.get("sharpe_ratio"), "Tweaked": ktwk.get("sharpe_ratio")},
        {"Metric": "Total Return %", "Current": kcur.get("total_return_pct"), "Tweaked": ktwk.get("total_return_pct")},
    ]
    ui.safe_dataframe(pd.DataFrame(krows), empty_message="No KPI data.")

    # ---- Calendar-year returns ----
    st.markdown("###### Calendar-year returns (%)")
    years = sorted(set(list((res_cur or {}).get("calendar_returns", {}).keys()) +
                       list((res_twk or {}).get("calendar_returns", {}).keys())))
    cy_rows = [{"Year": y,
                "Current %": (res_cur or {}).get("calendar_returns", {}).get(y),
                "Tweaked %": (res_twk or {}).get("calendar_returns", {}).get(y)} for y in years]
    ui.safe_dataframe(pd.DataFrame(cy_rows), empty_message="No calendar-year data.")

    # ---- Equity curve + drawdown ----
    import plotly.graph_objects as go
    fig = go.Figure()
    if ok_cur and res_cur.get("curve"):
        fig.add_trace(go.Scatter(x=[d for d, _ in res_cur["curve"]],
                                 y=[v for _, v in res_cur["curve"]],
                                 mode="lines", name="Current allocation",
                                 line={"color": "#1f77b4"}))
    if ok_twk and res_twk.get("curve"):
        fig.add_trace(go.Scatter(x=[d for d, _ in res_twk["curve"]],
                                 y=[v for _, v in res_twk["curve"]],
                                 mode="lines", name="Tweaked allocation",
                                 line={"color": "#ff7f0e"}))
    fig.update_layout(title="Equity curve (base 100, monthly rebalanced)", yaxis_title="Value",
                      height=360, margin={"t": 40, "b": 40, "l": 55, "r": 30},
                      legend={"orientation": "h"}, plot_bgcolor="rgba(0,0,0,0)")
    st.plotly_chart(fig, width="stretch")

    fig2 = go.Figure()
    if ok_cur and res_cur.get("curve"):
        dd = _drawdown_series(res_cur["curve"])
        fig2.add_trace(go.Scatter(x=[d for d, _ in dd], y=[v for _, v in dd],
                                  mode="lines", name="Current drawdown",
                                  line={"color": "#1f77b4"}, fill="tozeroy"))
    if ok_twk and res_twk.get("curve"):
        dd = _drawdown_series(res_twk["curve"])
        fig2.add_trace(go.Scatter(x=[d for d, _ in dd], y=[v for _, v in dd],
                                  mode="lines", name="Tweaked drawdown",
                                  line={"color": "#ff7f0e"}, fill="tozeroy"))
    fig2.update_layout(title="Drawdown (%)", yaxis_title="Drawdown %", height=300,
                       margin={"t": 40, "b": 40, "l": 55, "r": 30},
                       legend={"orientation": "h"}, plot_bgcolor="rgba(0,0,0,0)")
    st.plotly_chart(fig2, width="stretch")

    proxies = {}
    for rres in (res_cur, res_twk):
        if rres:
            proxies.update(rres.get("proxy_used", {}))
    if proxies:
        st.caption("Index proxy used for scheme(s): " + "; ".join(
            f"{c} → {p}" for c, p in proxies.items()) +
            " (a fund's own cached NAV was too short for the window).")


DEBT_POST_APRIL_2023 = date(2023, 4, 1)


def _as_date(v) -> date | None:
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v)[:10])
    except (TypeError, ValueError):
        return None


def _lot_tax_category(bucket: str, lot_date, end_date: date) -> tuple[str, float | None, bool]:
    """Return (tax description, rate-or-None, is_warning) for redeeming one lot.

    India FY 2026-27 rules:
      - Equity MF: LTCG >12m @12.5% above ₹1.25L/PAN; STCG ≤12m @20%.
      - International MF: LTCG >24m @12.5% (no ₹1.25L exemption); ≤24m at slab.
      - Debt MF: units acquired on/after 1 Apr 2023 taxed at slab (no indexation).
    """
    ld = _as_date(lot_date)
    years = (end_date - ld).days / 365.0 if ld else 0.0
    if bucket == "Debt":
        if ld and ld >= DEBT_POST_APRIL_2023:
            return "Debt — slab rate (post-Apr-2023 units; no indexation)", None, True
        return "Debt — pre-Apr-2023 units (indexation LTCG rules apply)", None, False
    if bucket == "International":
        if years > 2:
            return "International LTCG (>24m) — 12.5%, no ₹1.25L exemption", 0.125, True
        return "International — ≤24m (taxed at slab)", None, True
    if years > 1:
        return "Equity LTCG (>12m) — 12.5% above ₹1.25L PAN exemption", 0.125, True
    return "Equity STCG (≤12m) — 20%", 0.20, True


def _lot_tax_rows(ctx: AppContext, rows: list[dict], mf_txs: list[dict],
                  end_date: date) -> list[dict]:
    """One row per FIFO lot with its tax category, for tax-aware planning."""
    out: list[dict] = []
    for r in rows:
        code = str(r.get("scheme_code") or "")
        if not code:
            continue
        nav = float(r.get("nav") or 0)
        lots = get_scheme_fifo_lots(mf_txs, code, end_date.isoformat()) or []
        for lot in lots:
            ld = _as_date(lot.get("date"))
            units = float(lot.get("units") or 0)
            unit_cost = float(lot.get("unit_cost") or 0)
            gain_per_unit = nav - unit_cost
            desc, rate, warning = _lot_tax_category(r["bucket"], ld, end_date)
            gain = gain_per_unit * units
            est_tax = None
            if rate is not None and gain > 0:
                est_tax = round(gain * rate, 2)
            out.append({
                "scheme_code": code,
                "scheme_name": r.get("scheme_name") or code,
                "bucket": r["bucket"],
                "lot_date": ld.isoformat() if ld else "",
                "units": round(units, 4),
                "unit_cost": round(unit_cost, 2),
                "nav": round(nav, 2),
                "holding_years": round(((end_date - ld).days / 365.0) if ld else 0.0, 2),
                "gain_per_unit": round(gain_per_unit, 2),
                "gain_if_redeemed": round(gain, 2),
                "tax_category": desc,
                "rate": rate,
                "est_tax_if_redeemed": est_tax,
                "warning": warning,
            })
    return out


def _render_section4_tax_plan(ctx: AppContext) -> None:
    """Section 4: tax-aware annual rebalancing plan (FY 2026-27)."""
    ui.section("4 · Tax-Aware Annual Rebalancing Plan (India FY 2026-27)",
               "Move Current → Desired while minimising capital-gains tax. Read-only plan; nothing is executed.")
    rows, _nav, _gains, _total_cost, total_mv, mf_txs = _scheme_rows(ctx)
    if not rows:
        st.info("Add MF data to build a rebalancing plan.")
        return

    alloc = st.session_state.get("mf_target_allocation")
    if not alloc:
        st.info("Set a target allocation in Section 2 first so Steps A & B know where to move money. "
                "Step C tax warnings still apply to your current lots below.")
    end_date = (_as_date(ctx.filters.end_date)
                if getattr(ctx.filters, "end_date", None)
                else date.today())

    cur_bucket_mv = {b: 0.0 for b in BUCKETS}
    for r in rows:
        cur_bucket_mv[r["bucket"]] += r["market_value"]
    cur_bucket_pct = {b: (cur_bucket_mv[b] / total_mv * 100) if total_mv else 0.0 for b in BUCKETS}

    # ---------------- Step A ----------------
    st.markdown("###### Step A — Zero-tax cash-flow rebalancing (fresh investment)")
    st.caption("Route new money into underweight buckets first; closes drift without selling a single unit.")
    budget = st.number_input("Fresh Annual/Monthly Investment Budget (₹)", min_value=0.0,
                             value=float(st.session_state.get("mf_rebal_budget", 0.0)),
                             step=1000.0, key="mf_rebal_budget")
    step_a = []
    remaining = float(budget)
    if alloc:
        for b in BUCKETS:
            under_pct = max(0.0, float(alloc.get(b, 0)) - cur_bucket_pct[b])
            under_amt = total_mv * under_pct / 100.0
            alloc_amt = min(remaining, under_amt)
            remaining -= alloc_amt
            step_a.append({
                "Bucket": b, "Current %": round(cur_bucket_pct[b], 1),
                "Target %": round(float(alloc.get(b, 0)), 1),
                "Underweight ₹": round(under_amt, 0),
                "Fresh investment ₹": round(alloc_amt, 0),
                "Drift closed ₹": round(alloc_amt, 0),
                "Remaining drift ₹": round(under_amt - alloc_amt, 0),
            })
    else:
        for b in BUCKETS:
            step_a.append({"Bucket": b, "Current %": round(cur_bucket_pct[b], 1),
                           "Target %": "—", "Underweight ₹": 0, "Fresh investment ₹": 0,
                           "Drift closed ₹": 0, "Remaining drift ₹": 0})
    ui.safe_dataframe(pd.DataFrame(step_a), empty_message="No buckets.")
    if alloc and budget > 0:
        st.success(f"Step A closes ₹{sum(r['Drift closed ₹'] for r in step_a):,.0f} of drift "
                   f"using fresh investment (₹0 capital-gains tax).")
    elif alloc:
        st.caption("Enter a budget above to see Step A in action.")


    # ---------------- Step B ----------------
    st.markdown("###### Step B — Tax-free LTCG harvesting (equity, held > 12 months)")
    st.caption(f"Redeem units from overweight equity schemes while staying within the "
               f"₹{LTCG_EXEMPTION:,.0f} equity LTCG exemption per PAN this FY "
               f"(assumes ₹0 of this exemption already used; 12.5% tax applies above it).")
    if alloc:
        overweight_buckets = {b for b in ("Large Cap", "Mid Cap", "Small Cap")
                              if cur_bucket_pct[b] > float(alloc.get(b, 0)) + 0.5}
        candidates = [lot for lot in _lot_tax_rows(ctx, rows, mf_txs, end_date)
                      if lot["bucket"] in overweight_buckets
                      and lot["tax_category"].startswith("Equity LTCG")]
        candidates.sort(key=lambda l: l["gain_per_unit"])
        headroom = LTCG_EXEMPTION
        plan_b = []
        used = 0.0
        for lot in candidates:
            if used >= headroom:
                break
            gain = lot["gain_if_redeemed"]
            if gain <= 0:
                continue
            space = headroom - used
            if gain <= space:
                units = lot["units"]
                used += gain
            else:
                units = round(lot["units"] * space / gain, 4) if gain > 0 else 0.0
                used = headroom
            if units <= 0:
                continue
            proceeds = round(units * lot["nav"], 0)
            gain_r = round(units * lot["gain_per_unit"], 2)
            plan_b.append({
                "Scheme": lot["scheme_name"],
                "Bucket": lot["bucket"],
                "Lot acquired": lot["lot_date"],
                "Units to redeem": units,
                "Unit cost ₹": lot["unit_cost"],
                "NAV ₹": lot["nav"],
                "Proceeds ₹": proceeds,
                "Gain ₹": gain_r,
                "Tax ₹ (within exemption)": 0.0,
            })
        ui.safe_dataframe(pd.DataFrame(plan_b), empty_message="No LTCG headroom / no overweight equity lots.")
        if plan_b:
            st.success(f"Step B redeems up to ₹{sum(r['Proceeds ₹'] for r in plan_b):,.0f} "
                       f"of LTCG gains within the ₹{LTCG_EXEMPTION:,.0f} exemption (₹0 tax).")
        else:
            st.caption("No overweight equity LTCG lots available to harvest within the exemption.")
    else:
        st.caption("Set a target allocation in Section 2 to enable Step B.")

    # ---------------- Step C ----------------
    st.markdown("###### Step C — Tax impact warnings (before you redeem)")
    st.caption("Estimated tax if each lot were redeemed today. Actual tax depends on your full FY "
               "gain/loss position across the PAN.")
    tax_rows = _lot_tax_rows(ctx, rows, mf_txs, end_date)
    warn_rows = [t for t in tax_rows if t["warning"]]
    if warn_rows:
        st.warning(f"{len(warn_rows)} lot(s) would trigger tax on redemption — review before selling:")
        wdf = pd.DataFrame(warn_rows)[[
            "scheme_name", "bucket", "lot_date", "units", "unit_cost", "nav",
            "holding_years", "gain_if_redeemed", "tax_category", "est_tax_if_redeemed",
        ]]
        wdf.columns = ["Scheme", "Bucket", "Lot date", "Units", "Unit cost ₹", "NAV ₹",
                       "Holding (yrs)", "Gain if redeemed ₹", "Tax category", "Est. tax ₹"]
        for c in ("Units", "Unit cost ₹", "NAV ₹", "Gain if redeemed ₹", "Est. tax ₹"):
            wdf[c] = wdf[c].map(lambda v: f"{v:,.2f}" if isinstance(v, (int, float)) else v)
        wdf["Holding (yrs)"] = wdf["Holding (yrs)"].map(lambda v: f"{v:.2f}")
        ui.safe_dataframe(wdf)
        st.caption("Red flags: Equity STCG (≤12m @20%), International LTCG (>24m @12.5%, no ₹1.25L "
                   "exemption), Debt units acquired on/after 1 Apr 2023 (slab rate, no indexation).")
    else:
        st.success("No lots in the current portfolio would trigger immediate tax on redemption "
                   "(based on FY 2026-27 rules and lot-level holding periods).")


def _render_legacy_summary(ctx: AppContext) -> None:
    """Original page-3 Mutual Funds summary block.

    Period-scoped metrics (MF Value / Invested / Gain / MF XIRR), the scheme
    table, the asset-class concentration bar chart, fund overlap and the
    fund quality assessment.
    """
    import pandas as pd

    from app.mf_ui import scheme_table
    from app.pages.portfolio import (
        _MF_DIV,
        _MF_IN,
        _MF_OUT,
        _blended_xirr,
        _mf_cost_basis_upto,
        _mf_scope,
        _mf_value_at,
        _period_bounds,
        _year_options,
    )

    f = ctx.filters
    st.markdown("### Mutual Funds")
    st.caption("Mutual fund returns, holdings, overlap and quality.")
    mf, nav_by_scheme, mf_txs, _folder = _mf_scope(ctx)
    if not mf.get("has_mf_data"):
        st.info("Import MF statements + NAVs in Data & Settings to view MF analytics.")
    else:
        opts = _year_options(ctx.txs, mf_txs, f)
        if st.session_state.get("mf3_period") not in opts:
            st.session_state["mf3_period"] = "Since inception"
        sel = st.selectbox("Period", opts, key="mf3_period")
        ps, pe = _period_bounds(f, sel)
        valid = ps is not None and pe is not None and ps <= pe
        mf_val = float(mf.get("total_value") or 0)
        mf_inv = float(mf.get("total_invested") or 0)
        mf_xirr = None
        if valid:
            mf_val = _mf_value_at(mf_txs, nav_by_scheme, pe)
            mf_inv = _mf_cost_basis_upto(mf_txs, pe)
            me_s = str(pe)[:10]
            flows: list[tuple[str, float]] = []
            for t in mf_txs or []:
                d = str(t.get("trade_date") or "")[:10]
                if not d or d > me_s:
                    continue
                side = str(t.get("side") or "").upper()
                amt = abs(float(t.get("amount") or 0))
                if side in _MF_IN:
                    flows.append((d, -amt))
                elif side in _MF_OUT or side in _MF_DIV:
                    flows.append((d, amt))
            if mf_val > 0:
                flows.append((me_s, mf_val))
            mf_xirr = _blended_xirr([], flows)
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("MF Value", inr(mf_val))
        c2.metric("Invested", inr(mf_inv))
        c3.metric("Gain", inr(mf_val - mf_inv))
        c4.metric("MF XIRR", fmt_pct(mf_xirr) if mf_xirr is not None else "N/A")
        if valid:
            st.caption(f"Values as of {str(pe)[:10]} (cost basis + latest NAV).")
        df = scheme_table(mf)
        if not df.empty:
            disp = df.copy()
            for col in ("xirr", "1y", "3y", "5y", "volatility", "max_drawdown"):
                if col in disp.columns:
                    disp[col] = disp[col].map(
                        lambda v: f"{v * 100:.1f}%" if isinstance(v, (int, float)) else v
                    )
            ui.safe_dataframe(disp)
        ac = mf.get("asset_class_concentration", {}).get("buckets", {})
        if ac:
            st.markdown("##### Asset-class concentration")
            st.bar_chart(pd.Series(ac))
        pairs = mf.get("overlap", {}).get("pairs", [])
        if pairs:
            st.markdown("##### Fund overlap")
            odf = pd.DataFrame(pairs)[
                ["scheme_a", "scheme_b", "common_count", "jaccard", "weight_overlap_pct"]
            ]
            ui.safe_dataframe(odf)
            for p in mf.get("overlap_flagged", []):
                st.warning(
                    f"High overlap: {p.get('scheme_a')} / {p.get('scheme_b')} "
                    f"({p.get('weight_overlap_pct', 0):.1f}%)."
                )
        qrows = mf.get("quality", [])
        if qrows:
            st.markdown("##### Fund quality assessment")
            qdf = pd.DataFrame([
                {
                    "scheme": q.get("scheme_name") or q.get("scheme_code"),
                    "rating": q.get("rating"),
                    "score": q.get("overall_score"),
                }
                for q in qrows
            ])
            ui.safe_dataframe(qdf)


def render(ctx: AppContext) -> None:
    """Entry point for the Mutual Funds Annual Review & Rebalancing page."""
    person = getattr(ctx.filters, "person_name", None) or "All people"
    st.caption(
        f"Person / Family scope: **{person}**. All sections reuse the cached MF context "
        "(mf.service / mf.data) and are read-only except the manual bucket-override map below."
    )
    _render_legacy_summary(ctx)

    with st.expander("Manual bucket overrides (SQLite) — correct any misclassified scheme",
                     expanded=False):
        ov = load_bucket_overrides()
        if ov:
            ui.safe_dataframe(
                pd.DataFrame([{"Scheme code": k, "Bucket": v} for k, v in sorted(ov.items())]),
                empty_message="No manual overrides yet.",
            )
            for code, bucket in list(ov.items()):
                c1, c2, c3 = st.columns([0.45, 0.3, 0.25])
                c1.write(f"{code} → {bucket}")
                if c3.button("Delete", key=f"mf_ov_del_{code}"):
                    delete_bucket_override(code)
                    st.rerun()
        c1, c2, c3 = st.columns([0.3, 0.35, 0.35])
        with c1:
            ov_code = st.text_input("Scheme code", key="mf_ov_code")
        with c2:
            ov_bucket = st.selectbox("Bucket", BUCKETS, key="mf_ov_bucket")
        with c3:
            st.write("")
            if st.button("Save override", key="mf_ov_save", use_container_width=True) and ov_code.strip():
                save_bucket_override(ov_code.strip(), ov_bucket, "manual")
                st.success(f"Override saved: {ov_code.strip().upper()} → {ov_bucket}")
                st.rerun()
        st.caption("Overrides persist in the MF analytics DB (data/mf_analytics.sqlite3) and take "
                   "precedence over category metadata and keyword fallback.")

    tabs = st.tabs([
        "1 · Allocation & XIRR",
        "2 · Target Allocation (AI)",
        "3 · Allocation Backtester",
        "4 · Tax-Aware Rebalancing",
    ])
    with tabs[0]:
        _render_section1_allocation(ctx)
    with tabs[1]:
        _render_section2_ai_target(ctx)
    with tabs[2]:
        _render_section3_backtester(ctx)
    with tabs[3]:
        _render_section4_tax_plan(ctx)