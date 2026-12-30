"""Mutual Funds Annual Review & Rebalancing (page 3 — Mutual Funds).

A legacy summary block (period dropdown + period-scoped MF metrics:
MF Value / Invested / Gain / MF XIRR) is rendered first, followed by four
Annual Review & Rebalancing sections, all scoped by the active Person /
Family filter:
  1. Current Allocation & Scheme XIRR
  2. AI-Assisted Target Allocation (Current vs. Desired)
  3. Interactive Allocation Backtester (Tweaks + Calendar Returns & Drawdowns)
  4. Tax-Aware Annual Rebalancing Plan (India FY 2026-27)

Reuses: mf.service, mf.analytics, mf.backtesting, mf.accounting, mf.data,
        src.xirr, copilot.engine, app.mf_ui, app.shared.

Nothing here touches Stage 4C (performance/stage4_*), the equity backtest, or
any existing equity page.

The page also renders the Mutual Funds (MF) feature documentation
(docs/MUTUAL_FUNDS.md) in a "Mutual Funds (MF) — Documentation" expander.
"""
from __future__ import annotations

import math
import re
import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import streamlit as st
from sqlalchemy import text as sql_text

from app.components import ui
from app.context import AppContext
from app.mf_ui import get_mf_context
from app.shared import resolve_person_name
from copilot.config import load_copilot_config
from copilot.engine import answer as copilot_answer
from market_data.repository import MarketDataStore
from mf.accounting import (
    DUST_UNITS,
    calculate_realized_unrealized_gains,
    clamp_open_units,
    get_scheme_fifo_lots,
    is_active_units,
)
from mf.backtesting import backtest_allocation
from mf.data import MFDataService
from mf.importers import resolve_kfintech_amfi, _normalize_cams_amc
from mf.portfolio import refresh_all_holdings
from mf.service import _is_closed_from_tx_balances, _load_transactions_from_folder
from models.mf_analytics import get_mf_analytics_engine
from src.mf import personal_performance as pp_perf
from src.xirr import annualize_pct, to_date

UTC = ZoneInfo("UTC")

BUCKETS: list[str] = ["Large Cap", "Mid Cap", "Small Cap", "Hybrid", "International", "Debt", "Arbitrage", "Gold"]
EXPOSURE_BUCKETS: list[str] = ["Large Cap", "Mid Cap", "Small Cap", "International", "Debt & Arbitrage", "Gold"]
BUCKET_COLORS = {
    "Large Cap": "#1f77b4",
    "Mid Cap": "#ff7f0e",
    "Small Cap": "#2ca02c",
    "Hybrid": "#17becf",
    "International": "#d62728",
    "Debt": "#9467bd",
    "Arbitrage": "#8c564b",  # brown/orange for arbitrage (cash-like equity)
    "Gold": "#d4af37",
}
ASSET_CLASS_COLORS = {
    "Equity": "#1f77b4",
    "Debt": "#9467bd",
    "Gold": "#d4af37",
    "International fund": "#d62728",
    "Cash/Other": "#8c564b",
    "Cash": "#8c564b",
    "International": "#d62728",
}
LTCG_EXEMPTION = 1_25_000.0  # ₹1.25 lakh equity LTCG exemption per PAN (FY 2026-27)
EQUITY_STCG_RATE = 0.20      # equity STCG (holding <= 12 months)
INTL_LTCG_RATE = 0.125       # international MF LTCG (> 24 months), no exemption
EQUITY_LTCG_RATE = 0.125     # equity MF LTCG (> 12 months), above ₹1.25L exemption

# Annualised XIRR is not meaningful below ~1 year of history; bucket/group
# XIRRs with shorter tenure are suppressed (N/A) instead of being annualised
# into explosive per-scheme figures (e.g. +2,087% over a 297-day tenure).
MIN_XIRR_TENURE_DAYS = 365


# ---------------------------------------------------------------------------
# Range helpers — target allocation now uses min/max ranges instead of fixed
# single-point percentages everywhere in Section 2 (Target Allocation).
# ---------------------------------------------------------------------------
RangeDict = dict[str, float]  # {"min": x, "max": y}


def _as_range(v: float | RangeDict | None) -> RangeDict:
    """Normalise a fixed float or {min, max} dict into a {min, max} range dict.

    Backward-compatible: a plain float becomes {"min": v, "max": v}.
    """
    if v is None:
        return {"min": 0.0, "max": 0.0}
    if isinstance(v, dict):
        return {
            "min": round(float(v.get("min", v.get("value", 0.0))), 1),
            "max": round(float(v.get("max", v.get("value", 0.0))), 1),
        }
    f = float(v)
    return {"min": round(f, 1), "max": round(f, 1)}


def _range_midpoint(v: float | RangeDict | None) -> float:
    """Return the midpoint of a range (or the value itself if it's a float)."""
    r = _as_range(v)
    return round((r["min"] + r["max"]) / 2.0, 1)


def _range_display(v: float | RangeDict | None) -> str:
    """Human-readable ``min–max%`` string (or just ``x%`` if min == max)."""
    r = _as_range(v)
    if r["min"] == r["max"]:
        return f"{r['min']:.1f}%"
    return f"{r['min']:.1f}%–{r['max']:.1f}%"


def _ranges_sum_min(ranges: dict[str, float | RangeDict]) -> float:
    return round(sum(_as_range(v)["min"] for v in ranges.values()), 1)


def _ranges_sum_max(ranges: dict[str, float | RangeDict]) -> float:
    return round(sum(_as_range(v)["max"] for v in ranges.values()), 1)


def _normalize_person_scope(scope: str | None) -> str:
    """Normalise a person_scope string so saves and loads use the same key.

    Splits on common separators, sorts names alphabetically, and joins with
    ``" + "``.  This ensures ``"deepak"``, ``"Deepak + Reema"``, and
    ``"Reema + Deepak"`` all normalise to the same key.
    """
    if not scope or str(scope).strip().lower() in ("", "all people", "all"):
        return "All people"
    parts = re.split(r"\s*\+\s*|\s*,\s*|\s+", str(scope).strip())
    parts = [p for p in parts if p]
    parts.sort(key=str.lower)
    return " + ".join(parts)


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


def _readonly_sqlite_connection(db_path: str) -> sqlite3.Connection:
    """Read-only SQLite connection (mirrors app/pages/performance.py). No writes."""
    path = str(db_path).replace("sqlite:///", "", 1)
    uri = Path(path).expanduser().resolve().as_uri() + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    connection.row_factory = sqlite3.Row
    return connection


@st.cache_data(max_entries=8)
def _load_mf_people(
    db_path: str,
    person_id: int | None = None,
    include_closed: bool = True,
    include_switches: bool = True,
    as_of_date=None,
    db_mtime: int | None = None,
    nav_cache_mtime: int | None = None,
    recalc_version: int = 0,
) -> list[tuple[int, str]]:
    """Read-only list of distinct people (id, name) from data/xirr.sqlite3.

    Cached persistently (no TTL) — invalidated only when db_mtime,
    nav_cache_mtime, or recalc_version changes.  Recalculation is
    user-triggered via the "Recalculate MF Analytics" button, not on
    every page load.
    """
    with closing(_readonly_sqlite_connection(db_path)) as connection:
        rows = connection.execute(
            "SELECT DISTINCT id, name FROM people ORDER BY name COLLATE NOCASE, id"
        ).fetchall()
    return [(int(row["id"]), str(row["name"])) for row in rows]


def _mf_profile_context(
    ctx: AppContext, selected_person_id: int | None, profile_name: str
) -> AppContext:
    """Return a person-scoped copy of ``ctx`` for the Mutual Funds page.

    Mirrors Page 2 Direct Equity's ``_direct_equity_profile_context``: the
    selection is read-only (no writes to data/xirr.sqlite3) and flows into
    ``ctx.filters``, so ``_scheme_rows``, ``get_mf_context``, folio tables and
    MF XIRR calls all use the selected ``person_id`` — including their
    mtime-keyed ``@st.cache_data`` keys — and switching profiles updates
    immediately.
    """
    filters = replace(
        ctx.filters,
        person_id=selected_person_id,
        person_name=profile_name if selected_person_id is not None else None,
    )
    return replace(ctx, filters=filters)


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


def _load_bucket_overrides_uncached() -> dict[str, str]:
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


@st.cache_data(max_entries=8)
def load_bucket_overrides(
    nav_cache_mtime: int | None = None,
) -> dict[str, str]:
    """Return {scheme_code: bucket} manual overrides from the MF analytics DB.

    Cached persistently — invalidated when the MF analytics DB mtime changes.
    ``nav_cache_mtime`` is passed as a cache-input key so any DB/table change
    forces a refresh.
    """
    return _load_bucket_overrides_uncached()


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



def _allocation_plan_table(conn) -> None:
    conn.execute(
        sql_text(
            """
            CREATE TABLE IF NOT EXISTS mf_allocation_plan (
                person_scope TEXT NOT NULL,
                plan_label TEXT NOT NULL DEFAULT 'Default',
                weights_json TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (person_scope, plan_label)
            )
            """
        )
    )


def _load_allocation_plan_uncached(person_scope: str, plan_label: str = "Default") -> dict | None:
    """Return saved allocation plan metadata/weights for ``person_scope``/``plan_label``, or None.

    Tries the exact scope first, then normalised scope, then reversed-name scope
    as fallbacks, since historic rows may have been saved with inconsistent
    person_scope formatting (e.g. ``"deepak"`` vs ``"Deepak + Reema"``).
    """
    try:
        engine = get_mf_analytics_engine()
        with engine.begin() as conn:
            _allocation_plan_table(conn)
            # Try exact scope first
            row = conn.execute(
                sql_text(
                    "SELECT weights_json, updated_at FROM mf_allocation_plan "
                    "WHERE person_scope = :scope AND plan_label = :label"
                ),
                {"scope": str(person_scope or "All people"), "label": plan_label},
            ).fetchone()
            if not row:
                # Fallback: try normalised scope
                norm_scope = _normalize_person_scope(person_scope)
                if norm_scope != str(person_scope or "All people"):
                    row = conn.execute(
                        sql_text(
                            "SELECT weights_json, updated_at FROM mf_allocation_plan "
                            "WHERE person_scope = :scope AND plan_label = :label"
                        ),
                        {"scope": norm_scope, "label": plan_label},
                    ).fetchone()
            if not row:
                # Fallback: try reversed name order (e.g. "Reema + Deepak" vs "Deepak + Reema")
                parts = [p.strip() for p in str(person_scope or "").split(" + ") if p.strip()]
                if len(parts) == 2:
                    reversed_scope = " + ".join(reversed(parts))
                    row = conn.execute(
                        sql_text(
                            "SELECT weights_json, updated_at FROM mf_allocation_plan "
                            "WHERE person_scope = :scope AND plan_label = :label"
                        ),
                        {"scope": reversed_scope, "label": plan_label},
                    ).fetchone()
        if not row:
            return None
        return {"weights_json": row[0], "updated_at": row[1]}
    except Exception:  # noqa: BLE001
        return None


@st.cache_data(max_entries=8)
def load_allocation_plan(
    person_scope: str,
    plan_label: str = "Default",
    nav_cache_mtime: int | None = None,
) -> dict | None:
    """Return saved allocation plan metadata/weights for ``person_scope``/``plan_label``, or None.

    Cached persistently — invalidated when the MF analytics DB mtime changes.
    ``nav_cache_mtime`` is passed as a cache-input key so any DB/table change
    forces a refresh.
    """
    return _load_allocation_plan_uncached(person_scope, plan_label)


def list_allocation_plans(person_scope: str) -> list[dict]:
    """Return list of {plan_label, updated_at} for all saved plans of ``person_scope``.

    Falls back to normalised and reversed scope if exact match yields no rows,
    since historic rows may have inconsistent person_scope formatting.
    """
    try:
        engine = get_mf_analytics_engine()
        with engine.begin() as conn:
            _allocation_plan_table(conn)
            rows = conn.execute(
                sql_text(
                    "SELECT plan_label, updated_at FROM mf_allocation_plan "
                    "WHERE person_scope = :scope ORDER BY updated_at DESC"
                ),
                {"scope": str(person_scope or "All people")},
            ).fetchall()
        if not rows:
            # Fallback: try normalised scope
            norm_scope = _normalize_person_scope(person_scope)
            if norm_scope != str(person_scope or "All people"):
                with engine.begin() as conn:
                    _allocation_plan_table(conn)
                    rows = conn.execute(
                        sql_text(
                            "SELECT plan_label, updated_at FROM mf_allocation_plan "
                            "WHERE person_scope = :scope ORDER BY updated_at DESC"
                        ),
                        {"scope": norm_scope},
                    ).fetchall()
        if not rows:
            # Fallback: try reversed name order
            parts = [p.strip() for p in str(person_scope or "").split(" + ") if p.strip()]
            if len(parts) == 2:
                reversed_scope = " + ".join(reversed(parts))
                with engine.begin() as conn:
                    _allocation_plan_table(conn)
                    rows = conn.execute(
                        sql_text(
                            "SELECT plan_label, updated_at FROM mf_allocation_plan "
                            "WHERE person_scope = :scope ORDER BY updated_at DESC"
                        ),
                        {"scope": reversed_scope},
                    ).fetchall()
        return [{"plan_label": r[0], "updated_at": r[1]} for r in rows]
    except Exception:  # noqa: BLE001
        return []


def save_allocation_plan(
    person_scope: str,
    plan_label: str,
    weights: dict[str, float | RangeDict],
    updated_at: str | None = None,
) -> None:
    """Persist (upsert) target allocation plan weights for ``person_scope``/``plan_label``.

    Accepts both flat floats and {min, max} range dicts — ranges are serialized
    as-is (they are already JSON-serialisable dicts).
    """
    try:
        person_scope = _normalize_person_scope(person_scope)
        engine = get_mf_analytics_engine()
        ts = updated_at or datetime.now(UTC).isoformat()
        serialisable = {}
        for k, v in weights.items():
            if isinstance(v, dict):
                serialisable[str(k)] = {"min": float(v["min"]), "max": float(v["max"])}
            else:
                serialisable[str(k)] = float(v)
        with engine.begin() as conn:
            _allocation_plan_table(conn)
            conn.execute(
                sql_text(
                    "INSERT INTO mf_allocation_plan (person_scope, plan_label, weights_json, updated_at) "
                    "VALUES (:scope, :label, :weights, :updated_at) "
                    "ON CONFLICT(person_scope, plan_label) DO UPDATE SET "
                    "weights_json=excluded.weights_json, updated_at=excluded.updated_at"
                ),
                {
                    "scope": str(person_scope or "All people"),
                    "label": plan_label,
                    "weights": json.dumps(serialisable),
                    "updated_at": ts,
                },
            )
        load_allocation_plan.clear()  # Invalidate Streamlit cache so next read gets fresh weights
    except Exception:  # noqa: BLE001
        pass


def delete_allocation_plan(person_scope: str, plan_label: str = "Default") -> None:
    """Remove saved allocation plan for ``person_scope``/``plan_label``."""
    try:
        person_scope = _normalize_person_scope(person_scope)
        engine = get_mf_analytics_engine()
        with engine.begin() as conn:
            _allocation_plan_table(conn)
            conn.execute(
                sql_text(
                    "DELETE FROM mf_allocation_plan WHERE person_scope = :scope AND plan_label = :label"
                ),
                {
                    "scope": str(person_scope or "All people"),
                    "label": plan_label,
                },
            )
        load_allocation_plan.clear()  # Invalidate Streamlit cache so next read gets fresh weights
    except Exception:  # noqa: BLE001
        pass


def _saved_plan_table(conn) -> None:
    conn.execute(
        sql_text(
            """
            CREATE TABLE IF NOT EXISTS mf_saved_plan (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                person_scope TEXT NOT NULL,
                plan_label TEXT NOT NULL,
                plan_type TEXT NOT NULL,
                plan_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE (person_scope, plan_label)
            )
            """
        )
    )
    conn.execute(
        sql_text(
            "CREATE INDEX IF NOT EXISTS idx_mf_saved_plan_person_label "
            "ON mf_saved_plan (person_scope, plan_label)"
        )
    )
    conn.execute(
        sql_text(
            "CREATE INDEX IF NOT EXISTS idx_mf_saved_plan_person "
            "ON mf_saved_plan (person_scope)"
        )
    )


def _lumpsum_deployment_table(conn) -> None:
    conn.execute(
        sql_text(
            """
            CREATE TABLE IF NOT EXISTS mf_lumpsum_deployment (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                person_scope TEXT NOT NULL,
                deployment_date TEXT NOT NULL,
                amount REAL NOT NULL,
                duration_months INTEGER NOT NULL,
                bucket_allocation TEXT NOT NULL,
                fund_allocation TEXT NOT NULL,
                stp_schedule TEXT NOT NULL,
                status TEXT NOT NULL,
                notes TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
    )
    conn.execute(
        sql_text(
            "CREATE INDEX IF NOT EXISTS idx_mf_lumpsum_deployment_person_date "
            "ON mf_lumpsum_deployment (person_scope, deployment_date)"
        )
    )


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


def save_saved_plan(
    person_scope: str,
    plan_label: str,
    plan_type: str,
    plan_data: dict,
    updated_at: str | None = None,
) -> int:
    """Persist a complete plan snapshot (allocation + STP + lumpsum).

    Returns the new/updated row id, or -1 on failure.
    """
    try:
        person_scope = _normalize_person_scope(person_scope)
        engine = get_mf_analytics_engine()
        ts = updated_at or datetime.now(UTC).isoformat()
        with engine.begin() as conn:
            _saved_plan_table(conn)
            conn.execute(
                sql_text(
                    "DELETE FROM mf_saved_plan WHERE person_scope = :scope AND plan_label = :label"
                ),
                {"scope": str(person_scope or "All people"), "label": plan_label},
            )
            cur = conn.execute(
                sql_text(
                    "INSERT INTO mf_saved_plan "
                    "(person_scope, plan_label, plan_type, plan_json, created_at, updated_at) "
                    "VALUES (:scope, :label, :type, :json, :created, :updated)"
                ),
                {
                    "scope": str(person_scope or "All people"),
                    "label": plan_label,
                    "type": plan_type,
                    "json": json.dumps(plan_data, default=str),
                    "created": ts,
                    "updated": ts,
                },
            )
            return int(cur.lastrowid or 0)
    except Exception:  # noqa: BLE001
        return -1


def list_saved_plans(person_scope: str) -> list[dict]:
    """Return list of saved plans for ``person_scope``."""
    try:
        person_scope = _normalize_person_scope(person_scope)
        engine = get_mf_analytics_engine()
        with engine.begin() as conn:
            _saved_plan_table(conn)
            rows = conn.execute(
                sql_text(
                    "SELECT id, plan_label, plan_type, created_at, updated_at "
                    "FROM mf_saved_plan WHERE person_scope = :scope "
                    "ORDER BY updated_at DESC"
                ),
                {"scope": str(person_scope or "All people")},
            ).fetchall()
        return [
            {
                "id": r[0],
                "plan_label": r[1],
                "plan_type": r[2],
                "created_at": r[3],
                "updated_at": r[4],
            }
            for r in rows
        ]
    except Exception:  # noqa: BLE001
        return []


def load_saved_plan(plan_id: int) -> dict | None:
    """Return a single saved plan's full data by id, or None."""
    try:
        engine = get_mf_analytics_engine()
        with engine.begin() as conn:
            _saved_plan_table(conn)
            row = conn.execute(
                sql_text(
                    "SELECT person_scope, plan_label, plan_type, plan_json, created_at, updated_at "
                    "FROM mf_saved_plan WHERE id = :pid"
                ),
                {"pid": plan_id},
            ).fetchone()
        if not row:
            return None
        return {
            "id": plan_id,
            "person_scope": row[0],
            "plan_label": row[1],
            "plan_type": row[2],
            "plan_data": json.loads(row[3]) if row[3] else {},
            "created_at": row[4],
            "updated_at": row[5],
        }
    except Exception:  # noqa: BLE001
        return None


def delete_saved_plan(plan_id: int) -> None:
    """Remove a saved plan by id."""
    try:
        engine = get_mf_analytics_engine()
        with engine.begin() as conn:
            _saved_plan_table(conn)
            conn.execute(
                sql_text("DELETE FROM mf_saved_plan WHERE id = :pid"),
                {"pid": plan_id},
            )
    except Exception:  # noqa: BLE001
        pass


def save_lumpsum_deployment(
    person_scope: str,
    deployment_date: str,
    amount: float,
    duration_months: int,
    bucket_allocation: dict,
    fund_allocation: list[dict],
    stp_schedule: dict,
    status: str = "planned",
    notes: str | None = None,
) -> int:
    """Record an actual/planned lumpsum deployment for audit history."""
    try:
        person_scope = _normalize_person_scope(person_scope)
        engine = get_mf_analytics_engine()
        ts = datetime.now(UTC).isoformat()
        with engine.begin() as conn:
            _lumpsum_deployment_table(conn)
            cur = conn.execute(
                sql_text(
                    "INSERT INTO mf_lumpsum_deployment "
                    "(person_scope, deployment_date, amount, duration_months, "
                    "bucket_allocation, fund_allocation, stp_schedule, status, notes, created_at) "
                    "VALUES (:scope, :date, :amt, :dur, :buck, :fund, :stp, :status, :notes, :created)"
                ),
                {
                    "scope": str(person_scope or "All people"),
                    "date": deployment_date,
                    "amt": float(amount),
                    "dur": int(duration_months),
                    "buck": json.dumps(bucket_allocation, default=str),
                    "fund": json.dumps(fund_allocation, default=str),
                    "stp": json.dumps(stp_schedule, default=str),
                    "status": status,
                    "notes": notes,
                    "created": ts,
                },
            )
            return int(cur.lastrowid or 0)
    except Exception:  # noqa: BLE001
        return -1


def load_lumpsum_deployments(person_scope: str, days: int = 365) -> list[dict]:
    """Return lumpsum deployments for ``person_scope`` within the last ``days`` days."""
    try:
        person_scope = _normalize_person_scope(person_scope)
        engine = get_mf_analytics_engine()
        with engine.begin() as conn:
            _lumpsum_deployment_table(conn)
            from datetime import date, timedelta

            cutoff = (date.today() - timedelta(days=days)).isoformat()
            rows = conn.execute(
                sql_text(
                    "SELECT id, deployment_date, amount, duration_months, "
                    "bucket_allocation, fund_allocation, stp_schedule, status, notes, created_at "
                    "FROM mf_lumpsum_deployment "
                    "WHERE person_scope = :scope AND deployment_date >= :cutoff "
                    "ORDER BY deployment_date DESC"
                ),
                {"scope": str(person_scope or "All people"), "cutoff": cutoff},
            ).fetchall()
        return [
            {
                "id": r[0],
                "deployment_date": r[1],
                "amount": r[2],
                "duration_months": r[3],
                "bucket_allocation": json.loads(r[4]) if r[4] else {},
                "fund_allocation": json.loads(r[5]) if r[5] else [],
                "stp_schedule": json.loads(r[6]) if r[6] else {},
                "status": r[7],
                "notes": r[8],
                "created_at": r[9],
            }
            for r in rows
        ]
    except Exception:  # noqa: BLE001
        return []


def get_lumpsum_context(person_scope: str) -> dict:
    """Return aggregated context from prior lumpsum deployments (last 365 days).

    Keys:
      total_deployed_365d, deployed_to_debt_arb_365d, deployed_to_equity_365d,
      active_stp_monthly_by_bucket (dict bucket->₹/mo still running),
      deployment_count
    """
    ctx = {
        "total_deployed_365d": 0.0,
        "deployed_to_debt_arb_365d": 0.0,
        "deployed_to_equity_365d": 0.0,
        "active_stp_monthly_by_bucket": {},
        "deployment_count": 0,
    }
    try:
        deps = load_lumpsum_deployments(person_scope, days=365)
        debt_buckets = {
            b for b in EXPOSURE_BUCKETS if "debt" in b.lower() or "arbitrage" in b.lower()
        }
        for d in deps:
            amt = float(d.get("amount", 0.0) or 0.0)
            ctx["total_deployed_365d"] += amt
            ctx["deployment_count"] += 1
            buck_alloc = d.get("bucket_allocation") or {}
            for b, mv in buck_alloc.items():
                mv = float(mv or 0.0)
                if b in debt_buckets:
                    ctx["deployed_to_debt_arb_365d"] += mv
                else:
                    ctx["deployed_to_equity_365d"] += mv
            stp_sched = d.get("stp_schedule") or {}
            for b, monthly_amt in stp_sched.items():
                ctx["active_stp_monthly_by_bucket"][b] = (
                    ctx["active_stp_monthly_by_bucket"].get(b, 0.0)
                    + float(monthly_amt or 0.0)
                )
    except Exception:  # noqa: BLE001
        pass
    return ctx


def _load_fund_house_map_uncached() -> dict[str, str]:
    """Return {scheme_code: fund_house} from the MF analytics DB."""
    try:
        engine = get_mf_analytics_engine()
        with engine.begin() as conn:
            rows = conn.execute(
                sql_text("SELECT scheme_code, fund_house FROM mf_fund_metadata")
            ).fetchall()
        return {str(r[0]).strip().upper(): str(r[1]).strip() for r in rows if r[1]}
    except Exception:  # noqa: BLE001
        return {}


@st.cache_data(max_entries=8)
def load_fund_house_map(
    nav_cache_mtime: int | None = None,
) -> dict[str, str]:
    """Return {scheme_code: fund_house} from the MF analytics DB.

    Cached persistently — invalidated when the MF analytics DB mtime changes.
    """
    return _load_fund_house_map_uncached()


def classify_bucket(
    scheme_code: str | None,
    category: str | None,
    scheme_name: str | None,
    overrides: dict[str, str],
) -> tuple[str, str]:
    """Classify one scheme into a bucket.

    Resolution order: (1) manual SQLite override, (2) scheme-category
    metadata, (3) keyword rules on scheme name. Schemes that match no
    rule are returned as ``(None, "unmapped")`` — they are never
    silently dumped into the "Large Cap" bucket.
    """
    code = str(scheme_code or "").strip().upper()
    if code and code in overrides:
        return overrides[code], "override"
    cat = (category or "").strip()
    name = (scheme_name or "").strip()
    cat_l = cat.lower()
    name_l = name.lower()
    text = f"{cat_l} {name_l}"
    # Normalise punctuation so dotted RTA abbreviations (e.g. "Dyn.Ass.Alloc.")
    # still match the keyword rules below.
    text = re.sub(r"[^a-z0-9]+", " ", text)
    # (0) gold / silver schemes — standalone Gold asset class
    if any(k in text for k in ("gold", "silver")):
        return "Gold", "metadata"
    # (1) international keywords
    if any(k in text for k in ("international", "foreign", "overseas", "usbf", "nasdaq", "intl")):
        return "International", "metadata"
    # (2) SEBI category-first mapping.
    if "debt scheme" in cat_l:
        return "Debt", "metadata"
    if "hybrid scheme" in cat_l:
        if "conservative" in text:
            return "Debt", "metadata"
        return "Hybrid", "metadata"
    if any(k in cat_l for k in ("large cap", "mid cap", "small cap")):
        if "large cap" in cat_l:
            return "Large Cap", "metadata"
        if "mid cap" in cat_l:
            return "Mid Cap", "metadata"
        return "Small Cap", "metadata"
    # (3) keyword fallbacks (scheme-name based).
    if any(k in text for k in ("debt", "liquid", " lf ", " lf-", "overnight", "gilt", "bond", "corporate bond",
                               "credit risk", "money market", "psu", "sdl",
                               "short term", "ultra short term", "dynamic term",
                               "medium term", "low duration", "mip")):
        return "Debt", "metadata"
    if any(k in text for k in ("large cap", "flexi cap", "focused", "dividend yield",
                               "value fund", "contra",
                               "nifty 50", "nifty 100", "nifty 200", "nifty 500")):
        return "Large Cap", "metadata"
    if "mid cap" in text:
        return "Mid Cap", "metadata"
    if "small cap" in text:
        return "Small Cap", "metadata"
    if any(k in text for k in ("hybrid", "balanced", "multi asset",
                               "equity savings", "asset alloc", "ass alloc")):
        if "conservative" in text:
            return "Debt", "metadata"
        return "Hybrid", "metadata"
    if "arbitrage" in text:
        # Arbitrage funds are equity-style (relative value) schemes,
        # not debt-style. Map to "Arbitrage" bucket to avoid overstating
        # Debt allocation.
        return "Arbitrage", "metadata"
    return None, "unmapped"


def _aggregate_by_scheme_code(rows: list[dict]) -> list[dict]:
    """Aggregate scheme rows that share the same canonical AMFI ``scheme_code``.

    Multiple folios or variant scheme names (e.g. ``(Non Demat)`` vs plain name)
    that resolve to one canonical AMFI code are merged into a single row so the
    same fund never appears twice in any table.  Units, cost and market value
    are summed; the first non-empty name / category is kept.
    """
    by_code: dict[str, dict] = {}
    order: list[str] = []
    for r in rows or []:
        code = str(r.get("scheme_code") or "").strip()
        if not code:
            continue
        code = code.upper()
        if code not in by_code:
            by_code[code] = dict(r)
            order.append(code)
        else:
            agg = by_code[code]
            for k in ("units", "cost", "market_value", "unrealized"):
                try:
                    agg[k] = float(agg.get(k) or 0) + float(r.get(k) or 0)
                except (TypeError, ValueError):
                    pass
            # Keep the first non-empty name / category / amc.
            if not agg.get("scheme_name") and r.get("scheme_name"):
                agg["scheme_name"] = r.get("scheme_name")
            if not agg.get("category") and r.get("category"):
                agg["category"] = r.get("category")
            if not agg.get("nav") and r.get("nav"):
                agg["nav"] = r.get("nav")
            if not agg.get("amc") and r.get("amc"):
                agg["amc"] = r.get("amc")
    return [by_code[c] for c in order]


def _scheme_rows_uncached(
    ctx: AppContext,
    *,
    include_closed: bool,
    include_switches: bool,
    include_charges: bool,
    as_of_date: date,
    nav_cache_mtime: int | None = None,
) -> tuple[list[dict], dict, dict, float, float, list]:
    """Person-scoped scheme rows enriched with bucket + FIFO cost basis.

    Returns (rows, nav_by_scheme, gains_by_code, total_cost, total_market_value).

    Rows are aggregated by canonical AMFI ``scheme_code`` so the same fund
    never appears twice (even when held under multiple folios or variant
    names).  Negative orphaned unit balances from partial-history statements
    are clamped to zero for active market valuation and any affected folios are
    surfaced in a warning banner.
    """
    mf = get_mf_context(ctx)
    if not mf or not mf.get("has_mf_data"):
        return [], {}, {}, 0.0, 0.0, []

    folder = _mf_folder(ctx)
    mf_txs = []
    folder_path = Path(folder)
    if str(folder) == "data/mf":
        # Viewing all people - load transactions per-person and tag each with
        # the person's name so STP/SIP entries can show who they belong to.
        for person_folder in sorted(folder_path.iterdir()):
            if person_folder.is_dir():
                person_txs = _load_transactions_from_folder(str(person_folder))
                person_name = person_folder.name
                for t in person_txs:
                    t["person_name"] = person_name
                mf_txs.extend(person_txs)
    else:
        # Viewing specific person - load from their folder directly
        mf_txs = _load_transactions_from_folder(folder)
        person_name = folder_path.name
        for t in mf_txs:
            t["person_name"] = person_name
    mf_txs = resolve_kfintech_amfi(
        mf_txs, resolve_fn=MFDataService(provider="mfapi").resolve_amfi_code
    )

    nav_by_scheme: dict[str, float] = {}
    for r in mf.get("scheme_rows", []):
        code = str(r.get("scheme_code") or "")
        nav = r.get("nav")
        if code and nav:
            nav_by_scheme[code] = float(nav)

    nav_data = {code: Decimal(str(v)) for code, v in nav_by_scheme.items() if v}
    gains_by_code = calculate_realized_unrealized_gains(mf_txs, nav_data) or {}

    overrides = load_bucket_overrides(nav_cache_mtime=nav_cache_mtime)
    fund_houses = load_fund_house_map(nav_cache_mtime=nav_cache_mtime)
    rows: list[dict] = []
    clamped_folios: list[str] = []
    for r in mf.get("scheme_rows", []):
        code = str(r.get("scheme_code") or "")
        name = r.get("scheme_name") or code
        # Prefer the per-row AMC (from CAMS MF_NAME / KFintech AMC_NAME) so
        # scheme names always show the fund house even when the DB metadata
        # lacks it.
        amc = r.get("amc") or fund_houses.get(code.upper()) or ""
        # Normalize: strip "Mutual Fund" from AMC name (case-insensitive)
        amc_norm = _normalize_cams_amc(amc)
        # Check if scheme_name already starts with the normalized AMC prefix
        # (case-insensitive). If so, don't prepend again.
        name_starts_with_amc = False
        if amc_norm and name:
            name_upper = name.upper()
            amc_upper = amc_norm.upper()
            if name_upper.startswith(amc_upper):
                name_starts_with_amc = True
        # Handle "(formerly ...)" suffix: extract original AMC and resolve
        formerly_match = re.search(r"\(formerly\s+([^)]+)\)", name, re.IGNORECASE)
        if formerly_match and not name_starts_with_amc and not amc_norm:
            former_amc = formerly_match.group(1).strip()
            for known in ("ICICI Prudential", "HDFC", "SBI", "Axis", "Kotak", "Aditya Birla Sun Life", "Nippon India", "UTI", "DSP", "Mirae Asset", "Tata", "Franklin Templeton", "Motilal Oswal"):
                if former_amc.upper().startswith(known.upper()):
                    amc_norm = known
                    break
        # Prepend AMC only if it doesn't already start with the normalized prefix
        if amc_norm and not name_starts_with_amc:
            name = f"{amc_norm} - {name}"
        category = r.get("category")
        bucket, bsrc = classify_bucket(code, category, name, overrides)
        mv = float(r.get("current_value") or 0)
        cost = float(gains_by_code.get(code, {}).get("remaining_cost") or 0)
        xirr = r.get("xirr")
        units = float(r.get("units") or 0)
        nav = float(r.get("nav") or 0)
        # Clamp negative / dust orphaned unit balances to zero for active
        # market valuation and record affected folios for the warning banner.
        if units < 0 or abs(units) <= float(DUST_UNITS):
            if units < 0:
                folio = str(r.get("folio") or code)
                clamped_folios.append(folio)
            units = float(clamp_open_units(Decimal(str(units))))
            mv = units * nav
        rows.append(
            {
                "scheme_code": code,
                "scheme_name": name,
                "scheme_name_original": str(r.get("scheme_name") or ""),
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

    # Aggregate multiple folios / variant names under one canonical scheme_code.
    rows = _aggregate_by_scheme_code(rows)
    # --- Valuation-snapshot reconciliation (active vs exited schemes) ---
    # When the registrar valuation snapshot is available, it is ground truth for
    # which schemes are currently held. A scheme is Active iff its canonical
    # scheme_code exists in valuation_holdings with units > 0.01 or
    # market_value > 100. Schemes in transaction history but NOT active per the
    # valuation snapshot (exited / redeemed / switched out) are zeroed out so
    # they drop from Active Holdings, Asset Allocation, Total Current Value and
    # Rebalancing — while ALL historical transactions stay in the pooled XIRR
    # stream (mf_txs is returned unfiltered).
    import mf.service as _mf_svc
    valuation = (
        _mf_svc.load_valuation_holdings(folder)
        or _mf_svc.load_valuation_holdings("data/mf")
        or mf.get("valuation_holdings")
        or {}
    )
    def _scheme_key_norm(s: str) -> str:
        u = (s or "").upper()
        if " - " in u:
            u = u.split(" - ", 1)[1]
        u = re.sub(r"\(.*?\)", " ", u)
        u = re.sub(r"[^A-Z0-9]+", " ", u)
        u = re.sub(r"\b(DIRECT|DIR|REGULAR|REG|PLAN|PL|GROWTH|GR|OPTION|FUND|MUTUAL)\b", " ", u)
        return re.sub(r"[^A-Z0-9]", "", u)[:24]

    def _base_scheme_name(s: str) -> str:
        """Scheme name before any '(formerly ...)' suffix, normalized for matching."""
        name = (s or "").strip()
        idx = name.find("(formerly")
        if idx >= 0:
            name = name[:idx]
        name = re.sub(r"\([^)]*\)", "", name)
        return re.sub(r"[^a-z0-9]+", "", name.lower())

    # Net units from transaction ledger per canonical scheme_code AND normalized scheme name
    tx_net_units: dict[str, float] = {}
    tx_net_units_by_name: dict[str, float] = {}
    for t in (mf_txs or []):
        tc = str(t.get("scheme_code") or "").strip().upper()
        tn = _scheme_key_norm(str(t.get("scheme_name") or ""))
        side = str(t.get("side") or "").strip().upper()
        u = abs(float(t.get("units") or 0))
        delta = 0.0
        if any(k in side for k in ("PURCHASE", "SIP", "SWITCH_IN", "STP_IN", "MERGER_IN", "BUY", "BONUS", "REINVEST", "ALLOT")):
            delta = u
        elif any(k in side for k in ("REDEMP", "SWITCH_OUT", "STP_OUT", "MERGER_OUT", "SWP", "SELL", "WITHDRAW")):
            delta = -u
        if tc:
            tx_net_units[tc] = tx_net_units.get(tc, 0.0) + delta
        if tn:
            tx_net_units_by_name[tn] = tx_net_units_by_name.get(tn, 0.0) + delta

    def _amc_norm_key(s: str) -> str:
        u = (s or "").upper()
        for alias, key in (
            ("PPFAS", "PPFAS"), ("PARAG PARIKH", "PPFAS"),
            ("ADITYA BIRLA", "ABSL"), ("ABSL", "ABSL"),
            ("NIPPON", "NIPPON"), ("RELIANCE", "NIPPON"),
            ("ICICI", "ICICI"), ("HDFC", "HDFC"), ("SBI", "SBI"),
            ("AXIS", "AXIS"), ("KOTAK", "KOTAK"), ("MIRAE", "MIRAE"),
            ("UTI", "UTI"), ("DSP", "DSP"), ("TATA", "TATA"),
            ("MOTILAL", "MOTILAL"), ("FRANKLIN", "FRANKLIN"),
        ):
            if alias in u:
                return key
        return (u.split(" - ")[0]).strip()

    val_amcs = {
        _amc_norm_key(str(v.get("scheme_name") or "") + " " + str(v.get("amc") or ""))
        for v in (valuation or {}).values()
        if isinstance(v, dict)
    }
    val_amcs.discard("")

    for r in rows:
        code = str(r.get("scheme_code") or "").strip().upper()
        r_name_key = _scheme_key_norm(str(r.get("scheme_name") or ""))

        # PRIORITY 1: Valuation snapshot is ground truth from the registrar.
        # If valuation shows active units (> 0.01) and market value (> 100),
        # trust it over transaction-based calculation (which can be wrong due
        # to partial-history statements or mismatched switch-in/switch-out rows).
        vh = None
        if valuation:
            vh = valuation.get(code)
            if vh is None and len(code) > 2 and code.startswith("H"):
                vh = valuation.get(code[1:])
            if vh is None and r_name_key:
                for v in valuation.values():
                    if not isinstance(v, dict):
                        continue
                    v_name_key = _scheme_key_norm(str(v.get("scheme_name") or ""))
                    if v_name_key and v_name_key == r_name_key:
                        vh = v
                        break
            if vh is None:
                # Fallback: match by base scheme name (before "(formerly ..." suffix)
                r_base = _base_scheme_name(str(r.get("scheme_name_original") or r.get("scheme_name") or ""))
                if r_base:
                    for v in valuation.values():
                        if not isinstance(v, dict):
                            continue
                        v_base = _base_scheme_name(str(v.get("scheme_name") or ""))
                        if v_base and r_base == v_base:
                            vh = v
                            break
        if vh is not None:
            v_units = float(vh.get("units") or 0)
            v_mv = float(vh.get("market_value") or 0)
            v_nav = vh.get("nav")
            is_active = (v_units > 0.01) and (v_mv > 100 or not v_nav)
            if is_active:
                r["units"] = round(v_units, 4)
                if v_mv > 0:
                    r["market_value"] = round(v_mv, 2)
                elif v_nav and v_units > 0:
                    r["market_value"] = round(v_units * v_nav, 2)
                if v_nav:
                    r["nav"] = v_nav
                r["unrealized"] = round(float(r["market_value"]) - float(r["cost"]), 2)
                continue
            # Valuation shows inactive — zero out and skip transaction-based check
            r["units"] = 0.0
            r["market_value"] = 0.0
            r["cost"] = 0.0
            r["unrealized"] = 0.0
            r["nav"] = 0.0
            continue

        # PRIORITY 2: No valuation data — fall back to transaction-based check.
        # If transaction ledger exists for this scheme and shows net <= 0.01 units, it is fully sold.
        if _is_closed_from_tx_balances(
            code, r_name_key, tx_net_units, tx_net_units_by_name
        ):
            r["units"] = 0.0
            r["market_value"] = 0.0
            r["cost"] = 0.0
            r["unrealized"] = 0.0
            r["nav"] = 0.0
            continue

        # PRIORITY 3: Scheme not in valuation — check folio/AMC coverage
        if valuation:
            # Only zero out an absent scheme if its specific folio (or its exact AMC
            # present in `valuation`, e.g., HDFC) is covered by the loaded valuation snapshot.
            # Separate CAMS/KFintech statements for other folios/AMCs (e.g., PPFAS) keep
            # their transaction-derived units (and are still filtered by tx_net_units <= 0.01).
            r_amc = _amc_norm_key(str(r.get("scheme_name") or ""))
            r_folio = str(r.get("folio") or "").strip()
            val_folios = {
                str(folio).strip()
                for v in valuation.values()
                if isinstance(v, dict)
                for folio in (v.get("folios") or [v.get("folio")])
                if folio
            }
            if (r_folio and r_folio in val_folios) or (r_amc and r_amc in val_amcs):
                r["units"] = 0.0
                r["market_value"] = 0.0
                r["cost"] = 0.0
                r["unrealized"] = 0.0
                r["nav"] = 0.0
            continue
        # No valuation at all — keep transaction-derived units as-is
        continue

    def _clean_nil_name(raw_name: str) -> str:
        s = re.sub(r"\s+", " ", (raw_name or "").strip())
        s = re.sub(r"\s*-\s*(REG|REGULAR)\b.*$", " - Regular Plan", s, flags=re.IGNORECASE)
        s = re.sub(r"\s*-\s*(DIR|DIRE|DIRECT)\b.*$", " - Direct Plan", s, flags=re.IGNORECASE)
        s = re.sub(r"\s*-\s*GF\b$", " - Growth", s, flags=re.IGNORECASE)
        if s.isupper():
            s = s.title()
            for acr in ("Icici", "Hdfc", "Sbi", "Uti", "Dsp", "Idfc", "Hsbc", "Psu", "Etf", "Fof", "Idcw", "Pl", "Stip", "Dhf", "Ldf", "Mip"):
                s = re.sub(rf"\b{acr}\b", acr.upper(), s)
        return s

    def _nil_stem(name: str) -> str:
        n = name.lower()
        plan_tag = "dir" if re.search(r"\b(direct|dire)\b", n) else ("reg" if re.search(r"\b(regular|reg)\b", n) else "")
        n = re.sub(r"\b(direct|dire|regular|reg|plan|growth|option|fund|non demat|dp|segregated|portfolio|idcw|dividend|cumulative|gr|pl)\b", " ", n)
        n = re.sub(r"[^a-z0-9]", "", n)
        return f"{n[:24]}_{plan_tag}" if plan_tag else n[:24]

    def _infer_nil_bucket(code: str, cat, name: str) -> tuple[str, str]:
        b, src = classify_bucket(code, cat, name, overrides)
        if b != "Unmapped":
            return b, src
        nl = name.lower()
        if any(k in nl for k in ("greater china", "us equity", "nasdaq", "global", "international", "world", "asean", "emerging")):
            return "International", "keyword"
        if any(k in nl for k in ("small cap", "smallcap")):
            return "Small Cap", "keyword"
        if any(k in nl for k in ("mid cap", "midcap", "growth mid")):
            return "Mid Cap", "keyword"
        if any(k in nl for k in ("multi cap", "multicap", "flexi cap", "flexicap", "l&t flexicap", "large", "bluechip", "contra", "value", "dividend", "pharma", "healthcare", "banking", "technology", "infra", "elss", "tax", "focused", "equity", "opportunity", "opportunities")):
            return "Large Cap", "keyword"
        if any(k in nl for k in ("liquid", "overnight", "ultra short", "money market", "short term", "short duration", "corporate bond", "gilt", "dynamic", "debt", "credit", "treasury", "stip", "dhf", "ldf", "low durat", "mip")):
            return "Debt", "keyword"
        if "arbitrage" in nl:
            return "Arbitrage", "keyword"
        if any(k in nl for k in ("hybrid", "balanced", "equity savings", "multi asset", "ass.all", "asset alloc")):
            return "Hybrid", "keyword"
        return b, src

    from app.mf_ui import cached_mf_xirr
    from app.pages.portfolio import _MF_IN, _MF_OUT
    # External cash-flow sets mirror app/pages/portfolio.py exactly:
    #   _MF_IN  = SIP, PURCHASE, BUY, LUMP_SUM, ...  (money INTO the fund)
    #   _MF_OUT = REDEMPTION, SWP, WITHDRAW, SELL    (money OUT of the fund)
    # IDCW / DIVIDEND payouts are NOT external outflows: they are cash received
    # by the investor, and app/pages/portfolio.py (_mf_netflow) excludes them
    # from external flows altogether.  Switches/STPs/mergers are INTERNAL
    # recycled capital, NOT external flows.
    in_sides = set(_MF_IN)
    out_sides = set(_MF_OUT)
    internal_in_sides = {"SWITCH_IN", "STP_IN", "MERGER_IN"}
    internal_out_sides = {"SWITCH_OUT", "STP_OUT", "MERGER_OUT"}

    def _mf_abs_amt(amount) -> float:
        """Normalize a raw MF amount to a non-negative magnitude.

        Side classification (BUY vs SELL vs DIVIDEND) determines the cash-flow
        direction; the raw ``amount`` sign is unreliable (e.g. Deepak's 84
        negative REDEMPTION rows and Reema's 8 negative REDEMPTION rows).  Always
        use abs() so a negative redemption amount never flips the flow direction.
        """
        try:
            return abs(float(amount or 0))
        except (TypeError, ValueError):
            return 0.0

    def _is_internal_switch(side: str) -> bool:
        return side in internal_in_sides or side in internal_out_sides

    def _is_external_inflow(side: str) -> bool:
        return side in in_sides

    def _is_external_outflow(side: str) -> bool:
        return side in out_sides

    tx_stats_by_code: dict[str, dict] = {}
    tx_stats_by_stem: dict[str, dict] = {}
    # Internal (recycled) switch totals, tracked separately from external flows.
    internal_in_total = 0.0
    internal_out_total = 0.0
    for t in (mf_txs or []):
        tcode = str(t.get("scheme_code") or "").strip()
        tname = str(t.get("scheme_name") or tcode).strip()
        if not tcode and not tname:
            continue
        side = re.sub(r"[\s\-]+", "_", str(t.get("side") or "").strip().upper())
        amt = _mf_abs_amt(t.get("amount"))
        key = (tcode or tname).upper()
        rec = tx_stats_by_code.setdefault(
            key,
            {
                "in": 0.0,
                "out": 0.0,
                "internal_in": 0.0,
                "internal_out": 0.0,
                "transactions": [],
                "name": tname,
                "cat": t.get("category"),
                "code": tcode or tname,
            },
        )
        stem_k = _nil_stem(_clean_nil_name(tname))
        srec = tx_stats_by_stem.setdefault(stem_k, {"in": 0.0, "out": 0.0, "internal_in": 0.0, "internal_out": 0.0, "transactions": []}) if stem_k else None
        if _is_external_inflow(side):
            rec["in"] += amt
            rec["transactions"].append(t)
            if srec is not None:
                srec["in"] += amt
                srec["transactions"].append(t)
        elif _is_external_outflow(side):
            rec["out"] += amt
            rec["transactions"].append(t)
            if srec is not None:
                srec["out"] += amt
                srec["transactions"].append(t)
        if side in internal_in_sides:
            rec["internal_in"] += amt
            internal_in_total += amt
            if srec is not None:
                srec["internal_in"] += amt
        elif side in internal_out_sides:
            rec["internal_out"] += amt
            internal_out_total += amt
            if srec is not None:
                srec["internal_out"] += amt

    active_rows = [r for r in rows if float(r.get("units") or 0) > 0.01]
    active_codes = {str(r.get("scheme_code") or "").strip().upper() for r in active_rows}

    exited_by_stem: dict[str, dict] = {}
    all_exited_codes = set(tx_stats_by_code.keys()) - active_codes
    for r in rows:
        uc = str(r.get("scheme_code") or "").strip().upper()
        if uc and uc not in active_codes:
            all_exited_codes.add(uc)

    existing_row_by_code = {str(r.get("scheme_code") or "").strip().upper(): r for r in rows}
    for ucode in sorted(all_exited_codes):
        st_rec = tx_stats_by_code.get(ucode)
        ex_row = existing_row_by_code.get(ucode)
        raw_name = (ex_row.get("scheme_name") if ex_row else None) or (st_rec["name"] if st_rec else ucode)
        clean_name = _clean_nil_name(str(raw_name))
        cat = (ex_row.get("category") if ex_row else None) or (st_rec["cat"] if st_rec else None)
        code = (ex_row.get("scheme_code") if ex_row else None) or (st_rec["code"] if st_rec else ucode)
        stem = _nil_stem(clean_name) or ucode
        if stem in exited_by_stem:
            continue
        srec = tx_stats_by_stem.get(stem) if stem in tx_stats_by_stem else st_rec
        in_amt = float(srec["in"]) if srec else 0.0
        out_amt = float(srec["out"]) if srec else 0.0
        internal_in_amt = float(srec["internal_in"]) if srec else 0.0
        internal_out_amt = float(srec["internal_out"]) if srec else 0.0
        transactions = list(srec["transactions"]) if srec else []
        g_rec = gains_by_code.get(code) or gains_by_code.get(ucode) or {}
        if in_amt == 0.0 and g_rec.get("realized_gain") is not None:
            out_amt = float(g_rec.get("realized_gain") or 0)
        tbucket, tbsrc = _infer_nil_bucket(code, cat, clean_name)
        exited_by_stem[stem] = {
            "scheme_code": code,
            "scheme_name": clean_name,
            "category": cat,
            "bucket": tbucket,
            "bucket_source": tbsrc,
            "in": in_amt,
            "out": out_amt,
            "internal_in": internal_in_amt,
            "internal_out": internal_out_amt,
            "transactions": transactions,
        }

    exited_rows: list[dict] = []
    for grp in sorted(exited_by_stem.values(), key=lambda g: g["scheme_name"]):
        in_amt = round(grp["in"], 2)
        out_amt = round(grp["out"], 2)
        internal_in_amt = round(grp.get("internal_in", 0.0), 2)
        internal_out_amt = round(grp.get("internal_out", 0.0), 2)
        realized = round(out_amt - in_amt, 2)
        realized_xirr = cached_mf_xirr(
            grp["transactions"],
            {},
            person_id=None,
            include_closed=include_closed,
            as_of_date=as_of_date,
            include_switches=include_switches,
            include_charges=include_charges,
            total_value_override=0.0,
            db_path=ctx.xirr_db_path,
        )
        rxirr_pct = realized_xirr.get("xirr_pct")
        exited_rows.append({
            "scheme_code": grp["scheme_code"],
            "scheme_name": grp["scheme_name"],
            "category": grp["category"],
            "bucket": grp["bucket"],
            "bucket_source": grp["bucket_source"],
            "units": 0.0,
            "nav": 0.0,
            "cost": in_amt,
            "market_value": 0.0,
            "unrealized": realized,
            "xirr": None,
            "xirr_pct": rxirr_pct,
            "weight_cost": 0.0,
            "weight_mv": 0.0,
            "_is_exited": True,
            "internal_in": internal_in_amt,
            "internal_out": internal_out_amt,
        })

    rows = active_rows + exited_rows

    total_cost = sum(r["cost"] for r in active_rows)
    total_mv = sum(r["market_value"] for r in active_rows)
    for r in rows:
        r["weight_cost"] = round(r["cost"] / total_cost * 100, 2) if total_cost else 0.0
        r["weight_mv"] = round(r["market_value"] / total_mv * 100, 2) if total_mv else 0.0

    # Stamp clamped-folio info on the rows so the caller can render a banner.
    for r in rows:
        r["_clamped_folios"] = clamped_folios
    return rows, nav_by_scheme, gains_by_code, total_cost, total_mv, mf_txs


@st.cache_data(max_entries=24)
def _cached_scheme_rows(
    _ctx: AppContext,
    person_id: int | None,
    folder: str,
    as_of_date: str,
    include_closed: bool,
    include_switches: bool,
    include_charges: bool,
    db_mtime: int | None,
    nav_cache_mtime: int | None,
    source_stamp: tuple,
    cache_schema_version: int,
) -> tuple[list[dict], dict, dict, float, float, list]:
    from app.mf_ui import MF_ANALYTICS_CACHE_SCHEMA

    if cache_schema_version != MF_ANALYTICS_CACHE_SCHEMA:
        raise ValueError("Unsupported MF analytics cache schema")
    return _scheme_rows_uncached(
        _ctx,
        include_closed=include_closed,
        include_switches=include_switches,
        include_charges=include_charges,
        as_of_date=date.fromisoformat(as_of_date),
        nav_cache_mtime=nav_cache_mtime,
    )


def _scheme_rows(
    ctx: AppContext,
    *,
    include_closed: bool = True,
    include_switches: bool = False,
    include_charges: bool = False,
    as_of_date=None,
) -> tuple[list[dict], dict, dict, float, float, list]:
    if not isinstance(ctx, AppContext):
        target_date = as_of_date or getattr(ctx.filters, "end_date", None) or date.today()
        if not isinstance(target_date, date):
            target_date = date.fromisoformat(str(target_date)[:10])
        return _scheme_rows_uncached(
            ctx,
            include_closed=include_closed,
            include_switches=include_switches,
            include_charges=include_charges,
            as_of_date=target_date,
        )

    from app.mf_ui import MF_ANALYTICS_CACHE_SCHEMA, _mf_cache_inputs

    folder = _mf_folder(ctx)
    target_date = as_of_date or getattr(ctx.filters, "end_date", None) or date.today()
    if not isinstance(target_date, date):
        target_date = date.fromisoformat(str(target_date)[:10])
    db_mtime, nav_cache_mtime, source_stamp = _mf_cache_inputs(
        folder, getattr(ctx, "xirr_db_path", None)
    )
    return _cached_scheme_rows(
        ctx,
        getattr(ctx.filters, "person_id", None),
        folder,
        target_date.isoformat(),
        include_closed,
        include_switches,
        include_charges,
        db_mtime,
        nav_cache_mtime,
        source_stamp,
        MF_ANALYTICS_CACHE_SCHEMA,
    )


def _pie_color(label: str) -> str:
    """Color lookup for pie slices (bucket labels or asset-class labels)."""
    return BUCKET_COLORS.get(label) or ASSET_CLASS_COLORS.get(label) or "#1f77b4"


def _bucket_pie_figure(bucket_values: dict[str, float], top_margin: int = 10):
    """Build a plotly pie figure for {bucket: value} allocation data."""
    import plotly.graph_objects as go

    labels = list(bucket_values)
    values = [float(bucket_values[b]) for b in labels]
    fig = go.Figure(
        go.Pie(
            labels=labels,
            values=values,
            hole=0.55,
            marker={"colors": [_pie_color(b) for b in labels]},
            textinfo="percent+label",
            textposition="inside",
        )
    )
    fig.update_layout(
        height=230,
        margin={"t": top_margin, "b": 10, "l": 10, "r": 10},
        showlegend=False,
    )
    return fig


# Slice labels for the two donut chart sets.
# Arbitrage is now a separate bucket (not Debt), shown in SET1 alongside Equity/Debt/Cash.
# Gold is a standalone asset class (not part of Equity/Debt).
SET1_PIE_LABELS = ("Equity", "Arbitrage", "Debt", "Cash", "Gold")
SET2_PIE_LABELS = ("Large Cap", "Mid Cap", "Small Cap", "International")

# Look-through per-scheme allocation keys, per bucket label.
ALLOCATION_REC_KEYS = {
    "Equity": "equity_pct",
    "Debt": "debt_pct",
    "Cash": "cash_other_pct",
    "Gold": "gold_pct",
    "Large Cap": "large_cap_pct",
    "Mid Cap": "mid_cap_pct",
    "Small Cap": "small_cap_pct",
    "International": "international_pct",
}


def _weighted_bucket_allocations(
    fund_recs: list[dict] | None, rows: list[dict], value_key: str
) -> dict[str, float]:
    """Portfolio-level weighted allocation buckets.

    Weighted Bucket % = SUM(scheme_weight * scheme_bucket_percentage)
    where scheme_weight = scheme invested (``cost``) or market value
    share. Every scheme with a look-through allocation contributes
    (funds with 0% equity, e.g. arbitrage funds, are included).
    ``fund_recs`` are the per-scheme look-through records (keys from
    ``ALLOCATION_REC_KEYS``); ``rows`` carry ``cost`` / ``market_value``
    per scheme.
    """
    def _amount(r: dict) -> float:
        if value_key == "cost":
            return float(r.get("cost") or 0)
        return float(r.get("market_value") or 0)

    row_by_code = {r.get("scheme_code"): r for r in rows or []}
    total = sum(_amount(r) for r in row_by_code.values())
    alloc = {k: 0.0 for k in ALLOCATION_REC_KEYS}
    wsum = 0.0
    for rec in fund_recs or []:
        code = rec.get("scheme_code")
        row = row_by_code.get(code)
        if row is None:
            continue
        x = _amount(row)
        if total <= 0 or x <= 0:
            continue
        w = x / total
        wsum += w
        for k, rec_key in ALLOCATION_REC_KEYS.items():
            pct = rec.get(rec_key)
            if pct is not None:
                alloc[k] += w * float(pct)
    if wsum > 0:
        # Renormalize when some schemes had no amount (their share is
        # otherwise lost), so the buckets still sum to 100%.
        for k in alloc:
            alloc[k] /= wsum
    return alloc


def _set1_pie_series(alloc: dict | None) -> dict[str, float]:
    """Set 1 pie series: Equity, Debt and Cash (only slices > 0).

    ``alloc`` is the portfolio-level weighted allocation
    (``Weighted Bucket %`` per bucket label). International is
    intentionally not a top-level slice here: the international
    equity is already part of the Equity %.
    """
    if not alloc:
        return {}
    out: dict[str, float] = {}
    for l in SET1_PIE_LABELS:
        v = float(alloc.get(l) or 0)
        if v > 0:
            out[l] = v
    return out


def _set2_pie_series(alloc: dict | None) -> dict[str, float]:
    """Set 2 pie series: Large, Mid, Small, International, normalized
    so they sum to 100% of the Equity portion."""
    if not alloc:
        return {}
    eq = float(alloc.get("Equity") or 0.0)
    out: dict[str, float] = {}
    for b in SET2_PIE_LABELS:
        v = float(alloc.get(b) or 0.0)
        if v > 0:
            out[b] = (v / eq * 100.0) if eq > 0 else v
    return out


_DONUT_DEBT_HINTS = (
    "debt", "bond", "gilt", "money market", "sdl", "overnight",
    "fixed income", "credit risk", "ncd", "debenture", "commercial paper",
    "certificate of deposit", "fixed deposit", "bank deposit", "treasury",
    "t-bill", "government", "govt", "goi", "g-sec", "gsec", "sovereign",
    "strips", "fixed maturity",
)
_DONUT_DEBT_ISIN_CODES = frozenset({"07", "08", "14", "15", "16"})


def _is_donut_debt_holding(holding: dict) -> bool:
    """Recognize disclosed debt without treating unknown ISINs as foreign."""
    text = " ".join(
        str(holding.get(key) or "")
        for key in (
            "sector", "stock_name", "name", "instrument_type", "asset_type",
            "security_type", "asset_class", "classification_hint",
        )
    ).lower()
    if any(hint in text for hint in _DONUT_DEBT_HINTS):
        return True

    isin = str(holding.get("stock_isin") or holding.get("isin") or "").strip().upper()
    if isin.startswith("INE") and len(isin) == 12 and isin[7:9] in _DONUT_DEBT_ISIN_CODES:
        return True
    return (
        isin.startswith("IN")
        and not isin.startswith("INE")
        and len(isin) == 12
        and re.search(r"\b(?:mat|isd)\b", text) is not None
    )


def _donut_holding_weight(holding: dict) -> float:
    try:
        return max(0.0, float(holding.get("weight_pct") or 0.0))
    except (TypeError, ValueError):
        return 0.0


def _donut_scheme_fallback_bucket(
    scheme_code: str, scheme_name: str, category: str, scheme_bucket: str
) -> str:
    """Use a scheme's stated mandate when a constituent cap is unavailable."""
    if (
        scheme_code == "149219"
        or (
            "icici" in scheme_name.lower()
            and "nasdaq" in scheme_name.lower()
            and "100" in scheme_name
        )
    ):
        return "International"

    text = f"{scheme_name} {category} {scheme_bucket}".lower()
    if any(
        marker in text
        for marker in ("international", "overseas", "foreign", "nasdaq", "usbf")
    ):
        return "International"
    if "small cap" in text:
        return "Small Cap"
    if "mid cap" in text and "large & mid" not in text and "large and mid" not in text:
        return "Mid Cap"
    if "large cap" in text or any(
        marker in text for marker in ("flexi cap", "contra", "focused", "multi cap")
    ):
        return "Large Cap"
    return "Large Cap"


@st.cache_data(max_entries=16)
def _load_donut_constituents(
    fund_recs: list[dict], rows: list[dict] | None = None
) -> dict[str, list[dict]]:
    """Read chart constituents without adding them to MF analytics inputs."""
    from src.mf import lookthrough as lt_mod

    row_by_code = {
        str(row.get("scheme_code") or ""): row
        for row in rows or []
        if row.get("scheme_code")
    }
    cache = lt_mod.SchemeAllocationCache()
    try:
        constituents_by_code = {}
        for fund in fund_recs:
            code = str(fund.get("scheme_code") or "")
            if not code or fund.get("source") == lt_mod.SOURCE_CATEGORY:
                continue
            constituents = cache.load_constituents(code)
            if not constituents:
                scheme_name = str(
                    fund.get("scheme_name")
                    or row_by_code.get(code, {}).get("scheme_name")
                    or ""
                )
                canonical_code = lt_mod.resolve_amfi_scheme_code(code, scheme_name)
                if canonical_code != code:
                    constituents = cache.load_constituents(canonical_code)
            constituents_by_code[code] = constituents
        return constituents_by_code
    finally:
        cache.close()


@st.cache_data(max_entries=16)
def _donut_fund_allocations(
    fund_recs: list[dict] | None,
    rows: list[dict] | None,
    constituents_by_code: dict[str, list[dict]] | None = None,
) -> list[dict]:
    """Build chart-only records using debt-first and scheme-category fallbacks."""
    from src.mf import lookthrough as lt_mod

    fund_by_code = {
        str(fund.get("scheme_code")): fund
        for fund in fund_recs or []
        if fund.get("scheme_code")
    }
    constituents_by_code = constituents_by_code or {}
    donut_funds = []

    for row in rows or []:
        code = str(row.get("scheme_code") or "")
        if not code:
            continue
        # Skip exited / redeemed / switched-out schemes. They are flagged
        # with `_is_exited = True` in _scheme_rows_uncached and must not
        # inflate the donut-chart equity %; only active schemes should
        # contribute. This keeps Section 1 donut charts in sync with Section 2
        # target-allocation actuals. Active schemes without live look-through
        # data still get category-based fallbacks below.
        if row.get("_is_exited"):
            continue
        fund = fund_by_code.get(code, {})
        name = str(row.get("scheme_name") or "")
        category = str(row.get("category") or "")
        scheme_bucket = str(row.get("bucket") or "")
        fallback_bucket = _donut_scheme_fallback_bucket(
            code, name, category, scheme_bucket
        )
        holdings = constituents_by_code.get(code) or []
        is_pure_nasdaq = (
            code == "149219"
            or (
                "icici" in name.lower()
                and "nasdaq" in name.lower()
                and "100" in name
            )
        )
        scheme_is_debt = scheme_bucket.lower() in {"debt", "arbitrage"}

        try:
            debt_pct = float(fund.get("debt_pct") or 0.0)
        except (TypeError, ValueError):
            debt_pct = 0.0
        if scheme_is_debt:
            debt_pct = 100.0
        elif fund.get("source") == lt_mod.SOURCE_API and holdings:
            debt_pct = sum(
                _donut_holding_weight(holding)
                for holding in holdings
                if _is_donut_debt_holding(holding)
            )
        if is_pure_nasdaq:
            debt_pct = 0.0
        debt_pct = min(100.0, max(0.0, debt_pct))
        equity_pct = 100.0 - debt_pct

        caps = {
            "Large Cap": 0.0,
            "Mid Cap": 0.0,
            "Small Cap": 0.0,
            "International": 0.0,
        }
        if is_pure_nasdaq:
            caps["International"] = 100.0
        elif fallback_bucket == "International":
            caps["International"] = equity_pct
        else:
            for holding in holdings:
                if _is_donut_debt_holding(holding):
                    continue
                weight = _donut_holding_weight(holding)
                if weight <= 0:
                    continue
                bucket = lt_mod.holding_market_cap_bucket(holding)
                if bucket not in {"Large Cap", "Mid Cap", "Small Cap"}:
                    bucket = fallback_bucket
                caps[bucket] += weight

            cap_total = sum(caps.values())
            if cap_total < equity_pct:
                caps[fallback_bucket] += equity_pct - cap_total
            elif cap_total > equity_pct and cap_total > 0:
                scale = equity_pct / cap_total
                caps = {bucket: value * scale for bucket, value in caps.items()}

        donut_funds.append({
            "scheme_code": code,
            "equity_pct": equity_pct,
            "debt_pct": debt_pct,
            "cash_other_pct": 0.0,
            "large_cap_pct": caps["Large Cap"],
            "mid_cap_pct": caps["Mid Cap"],
            "small_cap_pct": caps["Small Cap"],
            "international_pct": caps["International"],
        })
    return donut_funds


def _is_zero_balance_row(r) -> bool:
    """True when a scheme row has no active units (sold out / dust / negative).

    Redeemed / switched-out schemes (``units <= 0.01`` dust or negative
    orphaned balances, ``current_value <= 0``) must never show up in the
    look-through table.
    """
    if not isinstance(r, dict):
        return False
    mv = r.get("current_value")
    if mv is not None:
        try:
            if float(mv) <= 0:
                return True
        except (TypeError, ValueError):
            pass
    u = r.get("units")
    if u is not None:
        try:
            if not is_active_units(Decimal(str(float(u)))):
                return True
        except (TypeError, ValueError):
            pass
    return False


def _is_active_holding(r) -> bool:
    """True when a scheme row represents a currently held position.

    A row is active only when it has ``units > 0.01`` (open_units above the
    dust threshold), positive ``market_value`` and a positive ``weight_mv``
    (redeemed / switched-out schemes have ``units <= 0.01`` or
    ``market_value <= 0``).
    """
    if not isinstance(r, dict):
        return False
    try:
        if not is_active_units(Decimal(str(float(r.get("units") or 0)))):
            return False
        if float(r.get("market_value") or 0) <= 0:
            return False
        if float(r.get("weight_mv") or 0) <= 0:
            return False
    except (TypeError, ValueError):
        return False
    return True


def _active_holding_rows(rows: list[dict] | None) -> list[dict]:
    """Filter to currently held schemes, sorted by market-value weight desc."""
    out = [r for r in (rows or []) if _is_active_holding(r)]
    out.sort(key=lambda r: -(float(r.get("weight_mv") or 0)))
    return out


def _filter_transactions_by_codes(txs: list[dict] | None,
                                  codes: list[str] | None) -> list[dict]:
    """Keep transactions for known scheme codes plus rows without a code."""
    allowed = {str(c).strip().upper() for c in (codes or [])}
    kept: list[dict] = []
    for t in txs or []:
        if not isinstance(t, dict):
            continue
        c = t.get("scheme_code")
        if c is None or str(c).strip().upper() in allowed:
            kept.append(t)
    return kept


# ---------------------------------------------------------------------------
# Indian Rupee / percent formatting helpers (Section 1 "clean" numbers)
# ---------------------------------------------------------------------------

def _indian_group(n: int) -> str:
    """Indian comma grouping: 49858208 -> '4,98,58,208'."""
    s = str(int(n))
    if len(s) <= 3:
        return s
    parts = [s[-3:]]
    s = s[:-3]
    while len(s) > 2:
        parts.append(s[-2:])
        s = s[:-2]
    parts.append(s)
    return ",".join(reversed(parts))


def _format_inr(amount) -> str:
    """Indian-format a Rupee amount, rounded to whole rupees.

    None / non-numeric -> '—'.
    """
    try:
        v = float(amount)
    except (TypeError, ValueError):
        return "—"
    if math.isnan(v):
        return "—"
    sign = "-" if v < 0 else ""
    return f"{sign}₹{_indian_group(round(abs(v)))}"


def _format_inr_compact(amount) -> str:
    """Compact Rupee format for KPI cards: '₹4.99 Cr'."""
    try:
        v = float(amount)
    except (TypeError, ValueError):
        return "N/A"
    if math.isnan(v):
        return "N/A"
    return f"₹{v / 1e7:.2f} Cr"


def _format_pct(value, digits: int = 1) -> str:
    """Format a percentage, e.g. 23.9 -> '23.9%'."""
    if value is None:
        return "—"
    try:
        return f"{float(value):.{digits}f}%"
    except (TypeError, ValueError):
        return "—"


def _format_signed_inr(delta) -> str:
    """Signed Rupee format: '+₹2,06,00,000' / '-₹...'; None -> '—'."""
    if delta is None:
        return "—"
    try:
        d = float(delta)
    except (TypeError, ValueError):
        return "—"
    sign = "+" if d >= 0 else "-"
    return f"{sign}{_format_inr(abs(d))}"


def _unrealized_gain_headline(total_unreal) -> str:
    """Compact headline for the Unrealized Gain KPI card: '+₹2.06 Cr'."""
    if total_unreal is None:
        return "—"
    try:
        v = float(total_unreal)
    except (TypeError, ValueError):
        return "—"
    if v >= 0:
        return f"+{_format_inr_compact(v)}"
    return f"-{_format_inr_compact(-v)}"


def _asset_split_headline(lt: dict | None) -> str:
    """Compact headline for the True Asset Split KPI card:
    '73.6% Eq / 26.4% Debt'."""
    if lt is None or not lt.get("total"):
        return "—"
    t = lt["total"]
    eq = float(t.get("equity_pct") or 0.0)
    de = float(t.get("debt_pct") or 0.0)
    return f"{eq:.1f}% Eq / {de:.1f}% Debt"


def _compute_lookthrough_uncached(
    ctx: AppContext, preloaded_rows: list[dict] | None = None
) -> dict | None:
    """Compute the look-through allocation without rendering.

    Uses the look-through engine (src.mf.lookthrough) with the disclosed
    scheme holdings; schemes without live holdings data fall back to a
    clearly-labelled category estimate (or are flagged missing).

    Returns a dict with ``funds`` (per-scheme look-through records),
    ``total`` (portfolio totals), ``missing`` and ``est_codes``,
    or None when no usable data exists.

    If ``preloaded_rows`` is supplied (e.g. aggregated multi-person rows),
    those rows are used directly instead of re-loading via ``_scheme_rows(ctx)``.
    """
    from src.mf import lookthrough as lt

    mf = get_mf_context(ctx)
    if not isinstance(mf, dict) or not mf.get("has_mf_data"):
        return None
    if preloaded_rows is not None:
        rows = preloaded_rows
    else:
        rows, _nav, _gains, _cost, _market_value, _transactions = _scheme_rows(ctx)
    # Exclude zero-balance / sold schemes: they must never appear in the
    # look-through tables (redeemed / switched-out funds). Use the reconciled
    # scheme rows so weights reflect registrar valuation, not ledger estimates.
    rows = [
        r for r in rows
        if not _is_zero_balance_row(r)
        and float(r.get("market_value") or 0) > 0
    ]
    codes = [r.get("scheme_code") for r in rows if r.get("scheme_code")]
    if not codes:
        return None
    total_market_value = sum(float(r.get("market_value") or 0) for r in rows)
    if total_market_value <= 0:
        return None
    scheme_names = {
        r.get("scheme_code"): (r.get("scheme_name") or "")
        for r in rows
        if r.get("scheme_code")
    }
    try:
        lt.import_monthly_disclosures_from_dir("data/disclosures")
    except Exception:  # noqa: BLE001
        pass
    try:
        data = lt.fetch_scheme_allocations(codes, scheme_names=scheme_names)
    except Exception:  # noqa: BLE001
        data = {code: None for code in codes}
    funds: list[dict] = []
    weights: dict[str, float] = {}
    missing: list[str] = []
    for r in rows:
        code = r.get("scheme_code")
        rec = data.get(code)
        if rec is None or not rec.get("allocation"):
            # No live holdings record: fall back to a category-based
            # estimate (clearly labelled in the UI).
            est = lt.scheme_allocation_from_category(
                r.get("category"), r.get("scheme_name") or code
            )
            if est is None:
                if code:
                    missing.append(code)
                continue
            rec = {
                "scheme_code": code,
                "as_of_date": None,
                "allocation": est,
                "constituents": [],
                "source": lt.SOURCE_CATEGORY,
            }
        else:
            rec.setdefault("source", lt.SOURCE_AMFI)
        w = float(r.get("market_value") or 0) / total_market_value
        weights[code] = w
        funds.append({
            "scheme_code": code,
            "allocation": rec["allocation"],
            "market_cap": rec["allocation"].get("market_cap") or {},
            "weight": w,
            "as_of_date": rec.get("as_of_date"),
            "source": rec.get("source") or lt.SOURCE_AMFI,
        })
    if not funds:
        return None
    result = lt.compute_look_through(funds, weights=weights)
    total = result["total"]
    # Surface where each fund's numbers came from (holdings vs. category estimate).
    source_by_code = {f.get("scheme_code"): f.get("source") for f in funds}
    for rec in result["funds"]:
        rec["source"] = source_by_code.get(rec.get("scheme_code"))
    est_codes = sorted({
        f["scheme_code"] for f in funds if f.get("source") == lt.SOURCE_CATEGORY
    })
    return {
        "funds": result["funds"],
        "total": total,
        "missing": missing,
        "est_codes": est_codes,
        "codes": codes,
    }


@st.cache_data(max_entries=8)
def _cached_compute_lookthrough(
    _ctx: AppContext,
    person_id: int | None,
    folder: str,
    as_of_date: str,
    db_mtime: int | None,
    nav_cache_mtime: int | None,
    source_stamp: tuple,
) -> dict | None:
    """Cached wrapper around ``_compute_lookthrough_uncached``.

    Cache inputs keyed on MF statement files, analytics DB mtime, nav cache
    mtime, and the as-of date so the expensive look-through computation is
    only re-run when underlying data changes.
    """
    return _compute_lookthrough_uncached(_ctx)


def _compute_lookthrough(ctx: AppContext) -> dict | None:
    """Compute the look-through allocation (cached).

    Thin wrapper that computes cache-input keys and delegates to
    ``_cached_compute_lookthrough`` so the expensive look-through computation
    is not repeated on every page load.  Non-``AppContext`` callers (e.g.
    unit tests with a simple namespace) bypass the cache and call the
    uncached implementation directly.
    """
    from app.mf_ui import _mf_cache_inputs

    if not isinstance(ctx, AppContext):
        return _compute_lookthrough_uncached(ctx)

    mf = get_mf_context(ctx)
    if not isinstance(mf, dict) or not mf.get("has_mf_data"):
        return None

    folder = _mf_folder(ctx)
    target_date = getattr(ctx.filters, "end_date", None) or date.today()
    if not isinstance(target_date, date):
        target_date = date.fromisoformat(str(target_date)[:10])
    db_mtime, nav_cache_mtime, source_stamp = _mf_cache_inputs(
        folder, getattr(ctx, "xirr_db_path", None)
    )
    return _cached_compute_lookthrough(
        ctx,
        getattr(ctx.filters, "person_id", None),
        folder,
        target_date.isoformat(),
        db_mtime,
        nav_cache_mtime,
        source_stamp,
    )


def _render_bucket_overrides_ui() -> None:
    """Manual bucket override inputs (shown in the bottom expander)."""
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


def _render_data_health_expander(ctx: AppContext, lt: dict | None) -> None:
    """Bottom collapsible 'Data Health & Manual Overrides': the manual
    bucket overrides UI plus the data-health debug info (Refresh
    Holdings, category-estimate caption and the source badges legend)."""
    with st.expander("Data Health & Manual Overrides", expanded=False):
        _render_bucket_overrides_ui()
        if lt is None:
            return
        if st.button("Refresh Holdings"):
            res = refresh_all_holdings(lt.get("codes") or [])
            parts: list[str] = []
            if res.get("api"):
                parts.append(f"{res['api']} scheme(s) from the MF Forecast API")
            if res.get("amfi"):
                parts.append(f"{res['amfi']} holding row(s) from the AMFI file source")
            if parts:
                st.success("; ".join(parts) + ".")
            st.rerun()
        if lt.get("est_codes"):
            st.caption(
                "Category estimates (no live holdings data) for: "
                + ", ".join(lt["est_codes"])
                + " — figures are approximations from scheme category/name."
            )
        st.caption(
            "Source badges: API Holdings (live MF Forecast), AMFI File (imported "
            "AMFI/AMC disclosure), Category Estimate (rule-based fallback)."
        )
        if lt.get("missing"):
            st.caption(f"No live holdings data for: {', '.join(lt['missing'])}")


def _latest_cached_nav_date() -> str | None:
    """Latest NAV date in the local NAV cache (read-only), e.g. '2026-12-15'.

    Used to display an honest ``NAV as of ...`` date when the cache lags
    ``date.today()``. Never writes to any database.
    """
    try:
        nav_db = Path("data/mf_analytics.sqlite3")
        if not nav_db.exists():
            return None
        uri = nav_db.resolve().as_uri() + "?mode=ro"
        with sqlite3.connect(uri, uri=True) as connection:
            row = connection.execute(
                "SELECT MAX(as_of_date) FROM mf_nav_cache"
            ).fetchone()
        return str(row[0]) if row and row[0] else None
    except Exception:  # noqa: BLE001 — cache may be absent/offline
        return None


def _portfolio_xirr(
    mf_txs: list[dict] | None,
    total_mv: float,
    *,
    person_id: int | None = None,
    as_of_date=None,
    include_closed: bool = True,
    include_switches: bool = False,
    include_charges: bool = False,
    db_path: str | None = None,
) -> float | None:
    """Compatibility wrapper using the shared pooled MF XIRR engine.

    Passes the latest cached NAV series per scheme so terminal values are
    valued at the real latest NAV and ``nav_as_of_date`` reflects the cache
    rather than ``date.today()``. Read-only: data/xirr.sqlite3 is not written.
    """
    from app.mf_ui import cached_mf_xirr

    codes = sorted({
        str(t.get("scheme_code") or "").strip()
        for t in mf_txs or [] if t.get("scheme_code")
    })
    isin_by_code = {
        str(t.get("scheme_code") or "").strip(): str(t.get("isin") or "").strip()
        for t in mf_txs or []
        if t.get("scheme_code") and t.get("isin")
    }
    nav_series_by_code = _load_nav_series_map(
        codes,
        isin_by_code,
        person_id=person_id,
        include_closed=include_closed,
        include_switches=include_switches,
        as_of_date=as_of_date,
        db_path=db_path,
    )

    return cached_mf_xirr(
        mf_txs,
        nav_series_by_code,
        person_id=person_id,
        include_closed=include_closed,
        as_of_date=as_of_date or date.today(),
        include_switches=include_switches,
        include_charges=include_charges,
        total_value_override=total_mv,
        db_path=db_path,
    ).get("xirr_pct")


def _render_kpi_strip(ctx: AppContext, rows: list[dict], total_cost: float,
                      total_mv: float, lt: dict | None,
                      xirr: float | None,
                      mf_txs: list[dict] | None = None,
                      as_of_date: date | None = None) -> None:
    """Section A: net-new active-portfolio KPIs (no duplication with top header).

    All figures are scoped to ``ctx.filters.person_id`` (the top-of-page
    profile selector) and read-only: data/xirr.sqlite3 is never written.
    """
    from app.mf_ui import cached_mf_kpi_analytics, mf_xirr_scope_caption

    as_of = as_of_date or ctx.filters.end_date or date.today()

    # Latest cached NAV series per scheme: terminal values and the "NAV as
    # of" date then reflect the real cache rather than falling back to
    # date.today() when NAVs lag.
    codes = sorted({
        str(row.get("scheme_code") or "").strip()
        for row in rows or [] if row.get("scheme_code")
    })
    isin_by_code = {
        str(tx.get("scheme_code") or "").strip(): str(tx.get("isin") or "").strip()
        for tx in mf_txs or []
        if tx.get("scheme_code") and tx.get("isin")
    }
    nav_series_by_code = _load_nav_series_map(
        codes,
        isin_by_code,
        person_id=ctx.filters.person_id,
        include_closed=False,
        include_switches=True,
        as_of_date=as_of,
        db_path=ctx.xirr_db_path,
    )

    analytics = cached_mf_kpi_analytics(
        mf_txs,
        rows,
        lt,
        nav_series_by_code,
        person_id=ctx.filters.person_id,
        include_closed=True,
        include_switches=False,
        as_of_date=as_of,
        db_path=ctx.xirr_db_path,
    )
    active_xirr = analytics["active_xirr"].get("xirr_pct")
    nav_as_of = analytics["active_xirr"].get("nav_as_of_date") or _latest_cached_nav_date()
    eq_xirr = analytics["equity_xirr"]
    de_xirr = analytics["debt_xirr"]
    ltcg_free_total = analytics["corpus"]
    ltcg_pct = analytics["percent"]
    if ltcg_free_total > analytics["denominator"]:
        raise AssertionError("LTCG corpus exceeds its eligible active market value")

    # --- Unrealized XIRR on active/current holdings (matches c1 Active Holdings XIRR) ---
    # Pooled cash-flow XIRR over active schemes only, using current market value as
    # the terminal inflow at the as-of date (computed via compute_mf_active_xirr).
    # Person-scoped, include_switches=False (switches are internal at portfolio level).
    unrealized_xirr_pct = active_xirr

    # --- Realized XIRR on exited/sold schemes (replaces True Asset Split in ribbon) ---
    # Filtering: exclude schemes with XIRR > 50% or XIRR < 0% (or None) so that
    from app.mf_ui import cached_mf_xirr  # local import to avoid circular import
    # Person-scoped pooled realized XIRR on exited/sold schemes.
    # Pool all exited scheme transactions together (person-scoped) and solve one
    # XIRR — cashflow magnitude naturally weights each scheme, so tiny extreme
    # schemes cannot distort the pool. Same pooling approach as unrealized XIRR.
    person_id = ctx.filters.person_id

    # Identify exited scheme codes from rows (units <= 0.01 means fully sold).
    # Fall back to transaction-based detection if rows has no exited schemes
    # (can happen when the @st.cache_data cache returns stale rows).
    exited_codes: set[str] = {
        str(r.get("scheme_code") or "").strip().upper()
        for r in rows
        if float(r.get("units") or 0) <= 0.01 and str(r.get("scheme_code") or "").strip()
    }
    if not exited_codes and mf_txs:
        # Fallback: schemes with net sell > buy in transactions are exited
        from collections import defaultdict
        net_by_code: dict[str, float] = defaultdict(float)
        for t in mf_txs:
            code = str(t.get("scheme_code") or "").strip().upper()
            side = str(t.get("side") or "").strip().upper()
            amt = abs(float(t.get("amount") or 0))
            if not code:
                continue
            if any(k in side for k in ("REDEMP", "SWITCH_OUT", "STP_OUT", "MERGER_OUT", "SWP", "SELL", "WITHDRAW")):
                net_by_code[code] -= amt
            elif any(k in side for k in ("PURCHASE", "SIP", "SWITCH_IN", "STP_IN", "MERGER_IN", "BUY", "BONUS", "REINVEST", "ALLOT")):
                net_by_code[code] += amt
        exited_codes = {c for c, net in net_by_code.items() if net < 0}

    pooled_tx_list: list[dict] = []
    excluded_none: list[str] = []
    for t in (mf_txs or []):
        code = str(t.get("scheme_code") or "").strip().upper()
        tx_person = t.get("person_id")
        if (
            code
            and code in exited_codes
            and (person_id is None or tx_person is None or str(tx_person) == str(person_id))
        ):
            pooled_tx_list.append(t)

    realized_xirr_pct = None
    if pooled_tx_list:
        _rx = cached_mf_xirr(
            pooled_tx_list,
            {},
            person_id=person_id,
            include_closed=True,
            as_of_date=as_of_date,
            include_switches=True,
            include_charges=False,
            total_value_override=0.0,
            db_path=ctx.xirr_db_path,
        )
        realized_xirr_pct = _rx.get("xirr_pct")

    # Stamp exclusion info on ctx for potential debugging banners
    ctx._mf_realized_xirr_excluded_high = []
    ctx._mf_realized_xirr_excluded_neg = []
    ctx._mf_realized_xirr_excluded_none = excluded_none

    nav_age_days = None
    if nav_as_of:
        try:
            nav_age_days = (date.today() - to_date(nav_as_of)).days
        except (TypeError, ValueError):
            pass

    c1, c2, c3, c4 = st.columns([1, 1, 1, 1])
    with c1:
        st.metric("Active Holdings XIRR",
                  _format_pct(unrealized_xirr_pct) if unrealized_xirr_pct is not None else "N/A")
        scope_caption = mf_xirr_scope_caption(
            ctx.filters.person_name, False, nav_as_of)
        if nav_age_days is not None and nav_age_days > 0:
            scope_caption += (
                f" · NAVs {nav_age_days} day(s) behind {date.today().isoformat()}"
            )
        st.caption(scope_caption)
    with c2:
        eq_txt = _format_pct(eq_xirr) if eq_xirr is not None else "N/A"
        de_txt = _format_pct(de_xirr) if de_xirr is not None else "N/A"
        st.metric("Equity / Debt XIRR", f"{eq_txt} / {de_txt}",
                  help="Pooled cash-flow XIRR of the active schemes in each "
                       "look-through bucket (Equity / Debt), scoped to the "
                       "selected profile. A bucket shows N/A when it has fewer "
                       f"than {MIN_XIRR_TENURE_DAYS} days of history or when "
                       "the XIRR solver fails to converge. This replaces the "
                       "per-scheme weighted average, which annualised "
                       "short-tenure schemes (e.g. +2,087% over a 297-day "
                       "tenure) and distorted the group print "
                       "(108.6% / -40%).")
        st.caption("Pooled cash-flow XIRR by look-through bucket · "
                   f"N/A if history < {MIN_XIRR_TENURE_DAYS} days or no solution")
    with c3:
        ux_txt = _format_pct(unrealized_xirr_pct) if unrealized_xirr_pct is not None else "N/A"
        rx_txt = _format_pct(realized_xirr_pct) if realized_xirr_pct is not None else "N/A"
        st.metric("Realized / Unrealized XIRR", f"{rx_txt} / {ux_txt}",
                  help="Realized: pooled XIRR on exited/sold schemes · Unrealized: pooled XIRR on active/current holdings")
        st.caption("Realized on exited · Unrealized on active holdings")
    with c4:
        st.metric("LTCG & Load-Free Corpus", _format_inr_compact(ltcg_free_total))
        st.caption(f"{ltcg_pct:.1f}% of eligible active MF value "
                   "eligible for exit-load-free / LTCG redemption")


# Cap bucket labels (used for the look-through split text).
CAP_LABELS = ("Large Cap", "Mid Cap", "Small Cap", "International")

MASTER_FILTER_OPTIONS = ["All", "Large Cap", "Mid Cap", "Small Cap",
                          "Hybrid", "International", "Debt", "Unmapped"]

# Column widths for the unified master holdings table (keeps the
# Scheme XIRR % and Look-Through Split columns visible).
MASTER_TABLE_COLUMN_CONFIG = {
    "Scheme": {"minWidth": 3.5},
    "Bucket": {"minWidth": 1.2},
    "Cost (₹)": {"minWidth": 1.8},
    "Market Value (₹)": {"minWidth": 1.8},
    "Unrealized P&L (₹ & %)": {"minWidth": 1.9},
    "Weight %": {"minWidth": 0.9},
    "Look-Through Split": {"minWidth": 2.2},
    "LTCG / Load-Free ₹": {"minWidth": 1.9},
    "Next Lot Unlock": {"minWidth": 1.6},
}


def _fund_allocation(f: dict) -> dict | None:
    """Return the look-through allocation for a fund record.

    Accepts either the flat per-scheme record (from
    ``compute_look_through``: ``equity_pct`` / ``debt_pct`` /
    ``cash_other_pct`` plus flat cap pcts) or a record with an
    ``allocation`` dict (with ``market_cap``).
    """
    alloc = f.get("allocation")
    if isinstance(alloc, dict) and alloc:
        return alloc
    if (f.get("equity_pct") is None and f.get("debt_pct") is None
           ):
        return None
    result = {
        "equity_pct": f.get("equity_pct") or 0.0,
        "debt_pct": f.get("debt_pct") or 0.0,
        "gold_pct": f.get("gold_pct") or 0.0,
        "market_cap": {
            "Large Cap": f.get("large_cap_pct") or 0.0,
            "Mid Cap": f.get("mid_cap_pct") or 0.0,
            "Small Cap": f.get("small_cap_pct") or 0.0,
            "International": f.get("international_pct") or 0.0,
        },
    }
    return result


def _lookthrough_alloc_from_total(total: dict | None) -> dict | None:
    """Normalize a flat look-through total (TOTAL_KEYS) into the per-scheme
    allocation shape (with ``market_cap``)."""
    if not total:
        return None
    if total.get("market_cap"):
        result = dict(total)
        result["gold_pct"] = total.get("gold_pct") or 0.0
    else:
        result = {
            "equity_pct": total.get("equity_pct") or 0.0,
            "debt_pct": total.get("debt_pct") or 0.0,
            "gold_pct": total.get("gold_pct") or 0.0,
            "market_cap": {
                "Large Cap": total.get("large_cap_pct") or 0.0,
                "Mid Cap": total.get("mid_cap_pct") or 0.0,
                "Small Cap": total.get("small_cap_pct") or 0.0,
                "International": total.get("international_pct") or 0.0,
            },
        }
    return result


def _lookthrough_split_text(alloc: dict | None) -> str:
    """Compact inline look-through split, e.g.
    'Eq 78.9% | Debt 21.1% | L 20.1% / M 8.7% / S 3.2% / Intl 5.9%'."""
    if not alloc:
        return "—"
    eq = float(alloc.get("equity_pct") or 0)
    debt = float(alloc.get("debt_pct") or 0)
    caps = alloc.get("market_cap") or {}
    cap_txt = " / ".join(
        f"{b} {float(caps.get(b) or 0):.1f}%" for b in CAP_LABELS
    )
    return f"Eq {eq:.1f}% | Debt {debt:.1f}% | {cap_txt}"


def _master_holdings_rows(rows: list[dict] | None, total_cost: float,
                          total_mv: float, lt: dict | None,
                          portfolio_xirr: float | None = None,
                          mf_txs: list[dict] | None = None,
                          as_of_date: date | None = None) -> list[dict]:
    """Unified Master Holdings & XIRR table rows.

    One per scheme (clean scheme names, no source badge), plus a bold
    Total / Portfolio Weighted Average footer row that always reflects the
    full, unfiltered portfolio dataset. When ``mf_txs`` and ``as_of_date``
    are provided, LTCG / exit-load-free unlock columns are appended.
    """
    alloc_by_code: dict[str, dict] = {}
    for f in (lt or {}).get("funds") or []:
        alloc_by_code[f.get("scheme_code")] = _fund_allocation(f)
    total_alloc = _lookthrough_alloc_from_total((lt or {}).get("total"))
    out: list[dict] = []
    sorted_rows = sorted(
        rows or [],
        key=lambda r: (
            0 if float(r.get("units") or 0) > 0.01 else 1,
            -float(r.get("market_value") or 0),
            str(r.get("scheme_name") or ""),
        ),
    )
    for r in sorted_rows:
        code = r.get("scheme_code")
        is_exited = (r.get("units") is not None) and (float(r.get("units") or 0) <= 0.01)
        alloc = None if is_exited else alloc_by_code.get(code)
        name = r.get("scheme_name") or code
        mv = float(r.get("market_value") or 0)
        cost = float(r.get("cost") or 0)
        nav = float(r.get("nav") or 0)
        bucket = r.get("bucket")
        unreal = r.get("unrealized")
        if unreal is None:
            unreal_txt = "—"
        else:
            unreal = float(unreal)
            unreal_pct = (unreal / cost * 100.0) if cost else 0.0
            prefix = "Realized: " if is_exited and cost > 0 else ""
            unreal_txt = f"{prefix}{_format_signed_inr(unreal)} ({unreal_pct:+.1f}%)"
        total_mv_f = float(total_mv or 0)
        weight = (mv / total_mv_f * 100.0) if total_mv_f > 0 else 0.0
        xirr = r.get("xirr_pct")
        row = {
            "Scheme": name,
            "Bucket": bucket or "Unmapped",
            "Cost (₹)": _format_inr(cost),
            "Market Value (₹)": _format_inr(mv),
            "Unrealized P&L (₹ & %)": unreal_txt,
            "Weight %": f"{weight:.2f}%",
            "Look-Through Split": (f"Realized XIRR: {_format_pct(xirr)}" if is_exited and xirr is not None else (_lookthrough_split_text(alloc) if alloc else "—")),
        }
        # LTCG / exit-load-free unlock columns (Section 1).
        if is_exited:
            row["LTCG / Load-Free ₹"] = "—"
            row["Next Lot Unlock"] = "Exited"
        elif mf_txs is not None and as_of_date is not None and code:
            prof = pp_perf.scheme_lot_unlock_profile(
                mf_txs, str(code), nav, as_of_date, bucket)
            row["LTCG / Load-Free ₹"] = _fmt_ltcg_free(
                prof["ltcg_free_value"], prof["ltcg_free_pct"])
            row["Next Lot Unlock"] = _fmt_next_unlock(
                prof["next_unlock_date"], prof["next_unlock_value"])
        else:
            row["LTCG / Load-Free ₹"] = "—"
            row["Next Lot Unlock"] = "—"
        out.append(row)
    # Total / Portfolio Weighted Average row (always the full dataset).
    total_cost_f = float(total_cost or 0)
    total_mv_f = float(total_mv or 0)
    total_unreal = total_mv_f - total_cost_f
    total_unreal_pct = (total_unreal / total_cost_f * 100.0) if total_cost_f else 0.0
    out.append({
        "Scheme": "Total / Portfolio Weighted Average",
        "Bucket": "",
        "Cost (₹)": _format_inr(total_cost),
        "Market Value (₹)": _format_inr(total_mv),
        "Unrealized P&L (₹ & %)": f"{_format_signed_inr(total_unreal)} ({total_unreal_pct:+.1f}%)",
        "Weight %": "100.00%",
        "Look-Through Split": _lookthrough_split_text(total_alloc) if total_alloc else "—",
        "LTCG / Load-Free ₹": "—",
        "Next Lot Unlock": "—",
    })
    return out


def _active_stp_sip_entries(
    mf_txs: list[dict] | None,
    bucket_by_code: dict[str, str],
    lookback_days: int = 180,
) -> tuple[list[dict], list[dict]]:
    """Infer active SIPs and STPs into equity & hybrid funds from transaction history.

    Only schemes whose bucket is equity (Large/Mid/Small/International) or
    Hybrid are included — Arbitrage and Debt buckets are ignored.  There is
    no explicit STP/SIP registry, so "active" is inferred from recent
    systematic transactions:

    - **SIP**: schemes with >= 2 SIP transactions, most recent within
      ``lookback_days``.
    - **STP**: source→destination scheme pairs where an outflow (REDEMPTION /
      SWITCH_OUT / STP_OUT) from a non-equity source (Debt / Arbitrage) matches
      an inflow (PURCHASE / SWITCH_IN / STP_IN) to an equity/hybrid destination
      by amount and date.  Most recent within ``lookback_days``.

    Returns ``(sip_entries, stp_entries)`` where each entry is a dict with
    keys: ``type``, ``scheme`` (or ``source``/``dest`` for STP), ``amount``,
    ``count``, ``first_date``, ``last_date``, ``next_est``.
    """
    from datetime import date as _date, timedelta as _td

    EQUITY_HYBRID = {"Large Cap", "Mid Cap", "Small Cap", "International", "Hybrid"}

    # Outflow sides (money leaving a scheme) usable as STP sources.
    stp_out_sides = {"REDEMPTION", "SWITCH_OUT", "STP_OUT"}
    # Inflow sides (money entering a scheme) usable as STP destinations or SIPs.
    stp_in_sides = {"PURCHASE", "SWITCH_IN", "STP_IN"}
    sip_sides = {"SIP"}
    systematic_sides = stp_out_sides | stp_in_sides | sip_sides
    txs = [t for t in (mf_txs or []) if t.get("side") in systematic_sides]
    if not txs:
        return [], []

    cutoff = _date.today() - _td(days=lookback_days)

    def _tx_date(t) -> _date | None:
        d = t.get("trade_date")
        if isinstance(d, _date):
            return d
        if isinstance(d, str):
            try:
                return _date.fromisoformat(d[:10])
            except ValueError:
                return None
        return None

    def _amt(t) -> float:
        """Absolute transaction amount (SWITCH_OUT can be negative)."""
        try:
            return abs(float(t.get("amount") or 0))
        except (TypeError, ValueError):
            return 0.0

    def _is_equity_hybrid(code: str) -> bool:
        return bucket_by_code.get(code, "") in EQUITY_HYBRID

    def _is_non_equity(code: str) -> bool:
        b = bucket_by_code.get(code, "")
        return b not in EQUITY_HYBRID and b != ""

    # ---- SIPs: group SIP transactions by scheme ----
    by_scheme: dict[str, list[dict]] = {}
    for t in txs:
        if t.get("side") not in sip_sides:
            continue
        code = str(t.get("scheme_code") or "").strip().upper()
        if not code or not _is_equity_hybrid(code):
            continue
        by_scheme.setdefault(code, []).append(t)

    sip_entries: list[dict] = []
    for code, entries in by_scheme.items():
        # Only consider recent transactions for "active" determination
        recent = [e for e in entries if _tx_date(e) and _tx_date(e) >= cutoff]
        if len(entries) < 2 or not recent:
            continue
        # Installment = median of recent amounts (not all-time amounts)
        recent_amounts = [_amt(e) for e in recent]
        sorted_amt = sorted(recent_amounts)
        installment = sorted_amt[len(sorted_amt) // 2]
        dates = [_tx_date(e) for e in recent if _tx_date(e)]
        last_date = max(dates) if dates else None
        first_date = min(dates) if dates else None
        sip_entries.append({
            "type": "SIP",
            "scheme_code": code,
            "scheme": str(entries[0].get("scheme_name") or code),
            "person_name": str(entries[0].get("person_name", "")),
            "amount": round(installment, 2),
            "count": len(recent),
            "first_date": first_date.isoformat() if first_date else "",
            "last_date": last_date.isoformat() if last_date else "",
            "next_est": "",
        })

    # ---- STPs: match outflows (REDEMPTION/SWITCH_OUT/STP_OUT) from a
    # non-equity source to inflows (PURCHASE/SWITCH_IN/STP_IN) into an
    # equity/hybrid destination by amount (±2%) and date (±3 days). ----
    stp_outs: list[dict] = []
    stp_ins: list[dict] = []
    for t in txs:
        d = _tx_date(t)
        if d and d < cutoff:
            continue
        side = t.get("side")
        code = str(t.get("scheme_code") or "").strip().upper()
        if side in stp_out_sides and code and _is_non_equity(code):
            stp_outs.append(t)
        elif side in stp_in_sides and code and _is_equity_hybrid(code):
            stp_ins.append(t)

    # ---- STPs: match outflows to inflows (source→dest pairs) ---
    stp_entries: list[dict] = []
    used_in: set[int] = set()
    for out in stp_outs:
        out_amt = _amt(out)
        out_code = str(out.get("scheme_code") or "").strip().upper()
        out_date = _tx_date(out)
        if not out_code or not out_date or out_amt <= 0:
            continue
        best_idx = None
        best_score = None
        for idx, inc in enumerate(stp_ins):
            if idx in used_in:
                continue
            inc_code = str(inc.get("scheme_code") or "").strip().upper()
            if not inc_code or not _is_equity_hybrid(inc_code):
                continue
            inc_amt = _amt(inc)
            inc_date = _tx_date(inc)
            if not inc_date or inc_amt <= 0:
                continue
            amt_diff = abs(out_amt - inc_amt)
            if amt_diff > max(1.0, out_amt * 0.02):
                continue
            date_diff = abs((out_date - inc_date).days)
            if date_diff > 7:
                continue
            out_person = str(out.get("person_name", "")).strip()
            inc_person = str(inc.get("person_name", "")).strip()
            if out_person and inc_person and out_person != inc_person:
                continue
            score = amt_diff + date_diff
            if best_score is None or score < best_score:
                best_score = score
                best_idx = idx
        if best_idx is not None:
            used_in.add(best_idx)
            inc = stp_ins[best_idx]
            best_inc_code = str(inc.get("scheme_code") or "").strip().upper()
            inc_date = _tx_date(inc)
            last_date = max(out_date, inc_date) if inc_date else out_date
            stp_entries.append({
                "type": "STP",
                "source_code": out_code,
                "source": str(out.get("scheme_name") or out_code),
                "dest_code": best_inc_code,
                "dest": str(inc.get("scheme_name") or inc.get("scheme_code") or ""),
                "person_name": str(out.get("person_name", "")),
                "amount": round(out_amt, 2),
                "count": 1,
                "first_date": out_date.isoformat(),
                "last_date": last_date.isoformat() if last_date else "",
                "next_est": "",
            })

    return sip_entries, stp_entries


def _rebalance_stp_rows_keep_active(
    rows: list[dict],
    bucket_budgets_monthly: dict[str, float] | None = None,
    min_keep_ratio: float = 1.0,
) -> list[dict]:
    """Rebalance STP recommendations while keeping active STPs running (no forced 0s)."""
    grouped: dict[tuple[str, str], list[int]] = {}
    for idx, r in enumerate(rows):
        key = (
            str(r.get("Person") or r.get("person_key") or "all").strip().lower(),
            str(r.get("Bucket") or r.get("bucket") or "").strip(),
        )
        grouped.setdefault(key, []).append(idx)

    out = [dict(r) for r in rows]
    budgets = bucket_budgets_monthly or {}

    for (_person, bucket), idxs in grouped.items():
        currents = [max(0.0, float(out[i].get("Current STP ₹/mo") or 0.0)) for i in idxs]
        total_curr = sum(currents)
        if total_curr <= 0:
            continue

        floors = [c * max(0.0, min(1.0, min_keep_ratio)) for c in currents]
        target_cap = budgets.get(bucket)

        if target_cap is None:
            rec_vals = currents
            note_prefix = "Keep STP active (rebalance via inflows)"
        else:
            cap = max(float(target_cap), sum(floors))
            if total_curr <= cap:
                rec_vals = currents
                note_prefix = "Keep STP active (within cap)"
            else:
                # Keep floors, allocate remaining cap proportionally to current weights
                rem = max(0.0, cap - sum(floors))
                rec_vals = [
                    fl + rem * (c / total_curr)
                    for fl, c in zip(floors, currents)
                ]
                note_prefix = "Rebalanced (STP kept active; shift new flows)"

        for i, curr, rec in zip(idxs, currents, rec_vals):
            rec_r = round(rec)
            diff_m = round(rec_r - curr)
            out[i]["Recommended STP ₹/mo"] = rec_r
            if "Recommended STP ₹/yr" in out[i]:
                out[i]["Recommended STP ₹/yr"] = rec_r * 12
            out[i]["Change STP ₹/mo"] = diff_m
            out[i]["Change STP ₹/yr"] = diff_m * 12
            existing_reason = str(out[i].get("Reason") or "").strip()
            out[i]["Reason"] = (
                f"{note_prefix}; {existing_reason}" if existing_reason else note_prefix
            )
    return out


def _render_active_stp_sip_section(
    ctx: AppContext, mf_txs: list[dict] | None,
    bucket_by_code: dict[str, str],
) -> None:
    """Section D: Active STPs & SIPs inferred from transaction history."""
    sip_entries, stp_entries = _active_stp_sip_entries(mf_txs, bucket_by_code)

    def _frequency_and_monthly(
        first_date: str, last_date: str, count: int, tranche: float
    ) -> tuple[str, float]:
        """Infer frequency from date gaps and estimate monthly amount.

        Assumes 4 weeks per month for weekly/fortnightly cadence.
        """
        try:
            f = datetime.fromisoformat(first_date[:10])
            l = datetime.fromisoformat(last_date[:10])
        except (TypeError, ValueError):
            return "—", round(tranche, 2)
        if count <= 1 or l <= f:
            return "—", round(tranche, 2)
        avg_gap_days = (l - f).days / (count - 1)
        if avg_gap_days <= 10:
            return "Weekly", round(tranche * 4, 2)
        if avg_gap_days <= 20:
            return "Fortnightly", round(tranche * 2, 2)
        if avg_gap_days <= 45:
            return "Monthly", round(tranche, 2)
        if avg_gap_days <= 100:
            return "Quarterly", round(tranche / 3, 2)
        return "Ad-hoc", round(tranche * 30 / max(avg_gap_days, 1), 2)

    st.markdown("##### Active STPs & SIPs")
    if not sip_entries and not stp_entries:
        st.info("No active SIPs or STPs detected in the last 180 days of transaction history.")
        return

    # Build rows and accumulate frequency-weighted monthly totals first.
    sip_rows = []
    total_sip_monthly = 0.0
    for e in sorted(sip_entries, key=lambda x: x["scheme"]):
        freq, monthly = _frequency_and_monthly(
            e["first_date"], e["last_date"], e["count"], e["amount"]
        )
        total_sip_monthly += monthly
        sip_rows.append({
            "Person": e.get("person_name", ""),
            "Scheme": e["scheme"],
            "Code": e["scheme_code"],
            "Installment (₹)": e["amount"],
            "Frequency": freq,
            "Est. Monthly (₹)": monthly,
        })

    stp_agg: dict[tuple[str, str, str], dict] = {}
    for e in stp_entries:
        # Group by source→dest AND person, so flexi STPs with varying
        # monthly amounts appear as a single row, and different persons'
        # STPs never get mixed together.
        key = (e["source_code"], e["dest_code"], e.get("person_name", ""))
        if key not in stp_agg:
            stp_agg[key] = {
                "source": e["source"],
                "dest": e["dest"],
                "person_name": e.get("person_name", ""),
                "dates": [],
                "count": 0,
                "amounts": set(),
                "amount_dates": {},
            }
        stp_agg[key]["dates"].append(e["first_date"])
        stp_agg[key]["count"] += 1
        amt = round(e["amount"], -2)
        stp_agg[key]["amounts"].add(amt)
        stp_agg[key]["amount_dates"].setdefault(amt, []).append(e["first_date"])
    stp_rows = []
    total_stp_monthly = 0.0
    for info in sorted(stp_agg.values(), key=lambda x: x["source"]):
        dates = sorted(info["dates"])
        amounts = sorted(info["amounts"])
        # For flexi STPs (varying amounts), show min–max range.
        # For fixed STPs (same amount), show that amount.
        if len(amounts) > 1:
            display_amount = f"₹{amounts[0]:,.0f}–₹{amounts[-1]:,.0f}"
        else:
            display_amount = f"₹{amounts[0]:,.0f}"
        # Calculate monthly total per distinct amount, then sum them up.
        # This handles both flexi STPs (varying amounts, same frequency) and
        # multi-rate STPs (different amounts with different frequencies):
        # - ICICI Arbitrage → Nifty 50: amounts [2L, 2.5L, 4L, 5.2L] → avg ₹3.42L/month
        # - HDFC Arbitrage → HDFC Balanced Advantage: weekly ₹10K → ₹40K/mo,
        #   monthly ₹100K → ₹100K/mo = ₹140K/mo
        monthly_total = 0.0
        all_freqs = set()
        amount_counts = {amt: len(info["amount_dates"][amt]) for amt in amounts}
        max_count = max(amount_counts.values())
        min_count = min(amount_counts.values())

        # Split by amount so each STP pair+amount gets its own row
        if len(amounts) > 1 and max_count > min_count * 2:
            # Different amounts with different frequencies — one row per amount.
            for amt in amounts:
                amt_dates = sorted(info["amount_dates"][amt])
                _, amt_monthly = _frequency_and_monthly(
                    amt_dates[0], amt_dates[-1], len(amt_dates), amt
                )
                monthly_total = amt_monthly
                all_freqs = {_frequency_and_monthly(
                    amt_dates[0], amt_dates[-1], len(amt_dates), amt
                )[0]}
                stp_rows.append({
                    "Person": info.get("person_name", ""),
                    "From (Source)": info["source"],
                    "To (Destination)": info["dest"],
                    "Tranche (₹)": f"₹{amt:,.0f}",
                    "Frequency": ", ".join(sorted(all_freqs)) if all_freqs else "—",
                    "Est. Monthly (₹)": round(monthly_total),
                })
                total_stp_monthly += monthly_total
                continue

            # Skip the single average-amount row when we already emitted one row
            # per distinct amount above.
            continue

        # Same frequency for all amounts → use average amount.
        avg_amount = sum(amounts) / len(amounts)
        freq, monthly = _frequency_and_monthly(
            dates[0], dates[-1], len(dates), avg_amount
        )
        monthly_total = monthly
        all_freqs = {freq}
        total_stp_monthly += monthly_total
        stp_rows.append({
            "Person": info.get("person_name", ""),
            "From (Source)": info["source"],
            "To (Destination)": info["dest"],
            "Tranche (₹)": display_amount,
            "Frequency": ", ".join(sorted(all_freqs)) if all_freqs else "—",
            "Est. Monthly (₹)": round(monthly_total),
        })

    total_sys = round(total_sip_monthly + total_stp_monthly, 2)

    c1, c2, c3 = st.columns(3)
    c1.metric("Active SIPs", len(sip_entries))
    c2.metric("Active STPs", len(stp_rows))
    c3.metric("Est. Monthly Systematic Outflow", _format_inr(total_sys))

    if sip_rows:
        st.markdown("###### Systematic Investment Plans (SIP)")
        ui.safe_dataframe(pd.DataFrame(sip_rows), empty_message="No SIPs.")

    if stp_rows:
        st.markdown("###### Systematic Transfer Plans (STP)")
        ui.safe_dataframe(pd.DataFrame(stp_rows), empty_message="No STPs.")
        _person_key = str(getattr(ctx, "person_id", None) or "all").lower()
        if st.button("Save STP Monthly to DB", key=f"save_stp_db_{_person_key}"):
            _name_to_code = {}
            for _info in stp_agg.values():
                _name_to_code[str(_info.get("source") or "").strip()] = str(_info.get("source_code") or "").strip().upper()
                _name_to_code[str(_info.get("dest") or "").strip()] = str(_info.get("dest_code") or "").strip().upper()
            _code_pairs = {
                (str(_e.get("source") or "").strip(), str(_e.get("dest") or "").strip()): (
                    str(_e.get("source_code") or "").strip().upper(),
                    str(_e.get("dest_code") or "").strip().upper(),
                )
                for _e in (stp_entries or [])
            }
            _db_rows = []
            for _r in (stp_rows or []):
                _src_name = str(_r.get("From (Source)") or "").strip()
                _dst_name = str(_r.get("To (Destination)") or "").strip()
                _src, _dst = _code_pairs.get((_src_name, _dst_name), ("", ""))
                if not _src:
                    _src = _name_to_code.get(_src_name, "")
                if not _dst:
                    _dst = _name_to_code.get(_dst_name, "")
                if not _src or not _dst:
                    continue
                _bucket = str(bucket_by_code.get(_dst) or bucket_by_code.get(_dst.lower()) or "").strip()
                if not _bucket:
                    continue
                _db_rows.append({
                    "source_code": _src,
                    "dest_code": _dst,
                    "bucket": _bucket,
                    "monthly_amount": float(_r.get("Est. Monthly (₹)") or 0.0),
                    "frequency": str(_r.get("Frequency") or "Monthly"),
                })
            _saved = save_stp_monthly_overrides(_person_key, _db_rows, source_stamp="ui_stp_table_monthly")
            st.success(f"Saved {_saved} monthly STP rows to DB for {_person_key}.")


def _render_master_holdings_table(ctx: AppContext, rows: list[dict] | None,
                                  total_cost: float, total_mv: float,
                                  lt: dict | None,
                                  portfolio_xirr: float | None = None,
                                  mf_txs: list[dict] | None = None,
                                  as_of_date: date | None = None) -> None:
    """Unified Master Holdings & XIRR table (bucket filter pills)."""
    st.markdown("##### Unified Master Holdings & XIRR Table")
    show_nil = st.checkbox(
        "Show nil-holding funds (default: only currently held MF)",
        value=False,
        key="mf_show_nil_holding",
    )
    display_rows = rows if show_nil else [
        r for r in (rows or [])
        if is_active_units(Decimal(str(float(r.get("units") or 0))))
    ]
    sel = st.segmented_control("Filter", MASTER_FILTER_OPTIONS, key="mf_master_filter")
    data = _master_holdings_rows(display_rows, total_cost, total_mv, lt,
                                 portfolio_xirr, mf_txs=mf_txs,
                                 as_of_date=as_of_date)
    # The Total / Portfolio Weighted Average footer row always reflects
    # the full, unfiltered portfolio dataset (never exclude unmapped
    # schemes from the bottom table's cost sum).
    total_row = data[-1] if data else None
    scheme_rows = data[:-1] if total_row is not None else data
    if sel != "All":
        scheme_rows = [d for d in scheme_rows if d["Bucket"] == sel]
    shown = scheme_rows + ([total_row] if total_row is not None else [])
    ui.safe_dataframe(
        pd.DataFrame(shown),
        empty_message="No schemes to display.",
        column_config=MASTER_TABLE_COLUMN_CONFIG,
    )


def _render_allocation_charts(ctx: AppContext, lt: dict | None,
                              rows: list[dict] | None) -> None:
    """The two allocation donut chart sets (Set 1 and Set 2), driven by
    the look-through weighted aggregation."""
    st.markdown("##### Allocation Donut Charts (two sets)")
    if lt is not None:
        fund_recs = lt.get("funds") or []
        donut_funds = _donut_fund_allocations(
            fund_recs, rows, _load_donut_constituents(fund_recs, rows)
        )
        weighted_cost = _weighted_bucket_allocations(donut_funds, rows, "cost")
        weighted_mv = _weighted_bucket_allocations(
            donut_funds, rows, "market_value"
        )
    else:
        weighted_cost = {}
        weighted_mv = {}
    set1_cost_series = pd.Series(_set1_pie_series(weighted_cost))
    set1_mv_series = pd.Series(_set1_pie_series(weighted_mv))
    set2_cost_series = pd.Series(_set2_pie_series(weighted_cost))
    set2_mv_series = pd.Series(_set2_pie_series(weighted_mv))
    s1c1, s1c2 = st.columns([0.5, 0.5])
    with st.container():
        with s1c1:
            st.caption(
                "Set 1 · Equity (all non-debt exposure) and Debt "
                "(allocated by invested (cost) amount)"
            )
            if not set1_cost_series.empty:
                st.plotly_chart(
                    _bucket_pie_figure(dict(set1_cost_series)),
                    width="stretch",
                    alt=(
                        "Mutual fund portfolio split between non-debt exposure "
                        "and debt by cost"
                    ),
                )
            else:
                st.caption("No cost data.")
        with s1c2:
            st.caption(
                "Set 1 · Equity (all non-debt exposure) and Debt "
                "(allocated by market value)"
            )
            if not set1_mv_series.empty:
                st.plotly_chart(
                    _bucket_pie_figure(dict(set1_mv_series)),
                    width="stretch",
                    alt=(
                        "Mutual fund portfolio split between non-debt exposure "
                        "and debt by market value"
                    ),
                )
            else:
                st.caption("No market value data.")
    if lt is not None:
        from src.mf import lookthrough as lt_mod

        name_by_code = {
            str(r.get("scheme_code") or ""): str(r.get("scheme_name") or "")
            for r in (rows or [])
            if r.get("scheme_code")
        }
        cat_by_code = {
            str(r.get("scheme_code") or ""): str(r.get("bucket") or r.get("category") or "")
            for r in (rows or [])
            if r.get("scheme_code")
        }
        fallback_funds: list[str] = []
        seen_codes: set[str] = set()
        for f in (lt.get("funds") or []):
            scode = str(f.get("scheme_code") or "").strip()
            if not scode or scode in seen_codes:
                continue
            seen_codes.add(scode)
            sname = str(f.get("scheme_name") or name_by_code.get(scode) or scode)
            scat = str(f.get("category") or cat_by_code.get(scode) or "")
            if not lt_mod.is_target_hybrid_or_baf(sname, scat):
                continue
            src_val = str(f.get("source") or f.get("allocation_source") or "").lower()
            if not src_val or any(tok in src_val for tok in ("category", "estimate", "default")):
                fallback_funds.append(f"{sname} ({scode})")
        if fallback_funds:
            st.caption(
                "Note: Monthly portfolio disclosure not found for "
                + ", ".join(fallback_funds)
                + " — using default category Equity/Debt allocation."
            )
        from datetime import date as _dt_date

        stale_funds: list[str] = []
        seen_stale: set[str] = set()
        today_d = _dt_date.today()
        for f in (lt.get("funds") or []):
            scode = str(f.get("scheme_code") or "").strip()
            if not scode or scode in seen_stale:
                continue
            seen_stale.add(scode)
            sname = str(f.get("scheme_name") or name_by_code.get(scode) or scode)
            scat = str(f.get("category") or cat_by_code.get(scode) or "")
            if not lt_mod.is_target_hybrid_or_baf(sname, scat):
                continue
            raw_dt = str(f.get("as_of_date") or f.get("disclosure_date") or "").strip()[:10]
            if raw_dt:
                try:
                    parsed_d = _dt_date.fromisoformat(raw_dt)
                    if (today_d - parsed_d).days > 30:
                        stale_funds.append(f"{sname} ({scode}, as of {raw_dt})")
                except ValueError:
                    pass
        if stale_funds:
            st.caption(
                "Note: Monthly portfolio disclosure is older than a month for "
                + ", ".join(stale_funds)
                + " — upload a newer file in Data & Settings."
            )
    s2c1, s2c2 = st.columns([0.5, 0.5])
    with st.container():
        with s2c1:
            st.caption(
                "Set 2 · Large, Mid, Small, International "
                "(normalized to the Equity portion; allocated by invested (cost) amount)"
            )
            if not set2_cost_series.empty:
                st.plotly_chart(
                    _bucket_pie_figure(dict(set2_cost_series), top_margin=40),
                    width="stretch",
                    alt="Mutual fund equity allocation by market cap and international exposure at cost",
                )
            else:
                st.caption("No cost data.")
        with s2c2:
            st.caption(
                "Set 2 · Large, Mid, Small, International "
                "(normalized to the Equity portion; allocated by market value)"
            )
            if not set2_mv_series.empty:
                st.plotly_chart(
                    _bucket_pie_figure(dict(set2_mv_series), top_margin=40),
                    width="stretch",
                    alt="Mutual fund equity allocation by market cap and international exposure at market value",
                )
            else:
                st.caption("No market value data.")
    st.caption(
        "Unresolved domestic equity follows the fund mandate and defaults to "
        "Large Cap; unknown holdings are not classified as International."
    )


def _render_section1_allocation(ctx: AppContext) -> None:
    """Section 1: executive KPI strip (5 cards), the two allocation donut
    sets and the unified master holdings & XIRR table."""
    ui.section(
        "1 · Current Allocation & Scheme XIRR",
        "Executive KPI summary, allocation donut sets and the unified "
        "master holdings & XIRR table.",
    )
    st.caption("Section 1 XIRR (e.g. 13.8%): Open-Lot Weighted XIRR -- based on currently held schemes only (units > 0.01 per registrar valuation), excluding exited funds from the cashflow stream.")

    # Multi-person selection: aggregate rows from each person's scoped ctx
    # so that donut charts reflect only the selected persons' allocation,
    # not all persons' data (which _scheme_rows(ctx) loads when
    # ctx.filters.person_id is None).
    from app.mf_ui import _mf_cache_inputs

    _selected_persons = sorted(st.session_state.get("mf_selected_persons", []))
    _multi_person = len(_selected_persons) > 1
    if _multi_person:
        _mdb_mtime, _mnav_cache_mtime, _msource_stamp = _mf_cache_inputs(
            "data/mf", ctx.xirr_db_path
        )

        # Target date for tax engine calls
        _target_date = getattr(ctx.filters, "end_date", None) or date.today()
        if not isinstance(_target_date, date):
            _target_date = date.fromisoformat(str(_target_date)[:10])

        _people = _load_mf_people(
            ctx.xirr_db_path,
            getattr(ctx.filters, "person_id", None),
            True,
            True,
            ctx.filters.end_date,
            _mdb_mtime,
            _mnav_cache_mtime,
            recalc_version=st.session_state.get("mf_recalc_version", 0),
        )
        _person_id_map = {name: pid for pid, name in _people}
        _aggregated_rows = []
        _total_cost = 0.0
        _total_mv = 0.0
        _mf_txs = []
        for _person_name in _selected_persons:
            _person_id = _person_id_map.get(_person_name)
            if _person_id is None:
                continue
            _person_ctx = _mf_profile_context(ctx, _person_id, _person_name)
            _person_rows, _, _, _person_cost, _person_mv, _person_txs = _scheme_rows(
                _person_ctx
            )
            _aggregated_rows.extend(_person_rows)
            _total_cost += _person_cost
            _total_mv += _person_mv
            _mf_txs.extend(_person_txs)
        rows = _aggregated_rows
        total_cost = _total_cost
        total_mv = _total_mv
        mf_txs = _mf_txs
    else:
        rows, _nav, _gains, total_cost, total_mv, mf_txs = _scheme_rows(ctx)
    # Warning banner for folios with clamped negative / dust units
    # (missing opening purchase history from partial-history statements).
    # Those schemes remain in the pooled portfolio XIRR cashflow stream.
    _clamped = list(rows[0].get("_clamped_folios") or []) if rows else []
    if _clamped:
        st.warning(
            "Missing opening purchase history for folio(s): "
            + ", ".join(sorted(set(_clamped)))
            + ". Negative / dust unit balances were clamped to zero for "
            "active market valuation; these schemes remain in the pooled "
            "portfolio XIRR cashflow stream."
        )
    lt = _compute_lookthrough_uncached(ctx, preloaded_rows=rows if _multi_person else None)
    if not rows:
        st.info(
            "No mutual fund data found for the selected person. "
            "Import MF statements (and NAVs) in Data & Settings to view this section."
        )
    else:
        _as_of = ctx.filters.end_date if getattr(ctx.filters, "end_date", None) \
            else date.today()
        xirr_pct = _portfolio_xirr(
            mf_txs,
            total_mv,
            person_id=ctx.filters.person_id,
            as_of_date=_as_of,
            include_closed=True,
            db_path=ctx.xirr_db_path,
        ) if mf_txs is not None else None
        # Section A: net-new active-portfolio KPIs.
        _render_kpi_strip(ctx, rows, total_cost, total_mv, lt, xirr_pct,
                          mf_txs=mf_txs, as_of_date=_as_of)
        # Section D: active STPs & SIPs inferred from transaction history.
        bucket_by_code = {
            str(r.get("scheme_code") or "").strip().upper(): str(r.get("bucket") or "")
            for r in rows if r.get("scheme_code")
        }
        _render_active_stp_sip_section(ctx, mf_txs, bucket_by_code)
        # Section B: the two allocation donut sets (driven by look-through).
        if lt is not None:
            _render_allocation_charts(ctx, lt, rows)
        _render_master_holdings_table(ctx, rows, total_cost, total_mv, lt, xirr_pct,
                                      mf_txs=mf_txs, as_of_date=_as_of)
        # Section Cb: personal holding performance, calendar returns & risk.
        _render_personal_performance_section(ctx, rows, mf_txs)
    # Bottom: collapsible Data Health & Manual Overrides expander (Refresh
    # Holdings, category-estimate captions, source badges legend and the
    # manual bucket override UI).
    _render_data_health_expander(ctx, lt)


def _rule_based_target_allocation(age: int, risk: str, horizon: int,
                                  target_return: float) -> dict[str, RangeDict]:
    """Deterministic rule-based target allocation (always reproducible).

    Returns ``{bucket: {"min": x, "max": y}}`` ranges instead of fixed floats.
    Arbitrage funds are now a separate bucket (not Debt), so a portion
    of the equity allocation is reserved for Arbitrage (5% fixed),
    with the remaining equity split across Large/Mid/Small/International.
    Gold is a standalone 5% satellite allocation.
    Each equity / debt bucket gets a ±5pp range around the base target.
    """
    equity = max(20, min(90, 110 - int(age)))
    if horizon >= 10:
        equity = min(90, equity + 5)
    elif horizon <= 3:
        equity = max(20, equity - 10)
    # 5% of total allocation reserved for Arbitrage (equity-style cash-like)
    arb_share = 5.0
    # 5% satellite allocation to Gold
    gold_share = 5.0
    equity_adjusted = equity - arb_share
    debt = 100 - equity - gold_share
    splits = {
        "Conservative": {"Large Cap": 0.60, "Mid Cap": 0.20, "Small Cap": 0.10, "International": 0.10},
        "Moderate": {"Large Cap": 0.50, "Mid Cap": 0.25, "Small Cap": 0.15, "International": 0.10},
        "Aggressive": {"Large Cap": 0.40, "Mid Cap": 0.30, "Small Cap": 0.20, "International": 0.10},
    }.get(risk, {"Large Cap": 0.50, "Mid Cap": 0.25, "Small Cap": 0.15, "International": 0.10})
    alloc: dict[str, RangeDict] = {}
    for b in ("Large Cap", "Mid Cap", "Small Cap", "International"):
        base = round(equity_adjusted * splits[b], 1)
        alloc[b] = {"min": round(max(0.0, base - 5.0), 1), "max": round(min(100.0, base + 5.0), 1)}
    alloc["Arbitrage"] = {"min": round(arb_share, 1), "max": round(arb_share, 1)}
    alloc["Hybrid"] = {"min": 0.0, "max": 0.0}
    alloc["Debt"] = {"min": round(max(0.0, debt - 5.0), 1), "max": round(min(100.0, debt + 5.0), 1)}
    alloc["Gold"] = {"min": round(gold_share, 1), "max": round(gold_share, 1)}
    return alloc


def _deterministic_rationale(age: int, risk: str, horizon: int, target_return: float,
                             alloc: dict[str, RangeDict]) -> str:
    lc = _as_range(alloc.get("Large Cap", 0.0))
    mc = _as_range(alloc.get("Mid Cap", 0.0))
    sc = _as_range(alloc.get("Small Cap", 0.0))
    intl = _as_range(alloc.get("International", 0.0))
    debt = _as_range(alloc.get("Debt", 0.0))
    return (
        f"Rule-based glide path: equity ≈ {110 - age}% (age-based), "
        f"{'raised' if horizon >= 10 else 'moderated'} for a {horizon}-year horizon. "
        f"'{risk}' profile splits equity "
        f"{lc['min']:.0f}–{lc['max']:.0f}% / {mc['min']:.0f}–{mc['max']:.0f}% / "
        f"{sc['min']:.0f}–{sc['max']:.0f}% / {intl['min']:.0f}–{intl['max']:.0f}% "
        f"across Large/Mid/Small/International; debt {debt['min']:.0f}–{debt['max']:.0f}%. "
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


def _actual_lookthrough_exposure(
    rows: list[dict] | None, total_mf: float, lt: dict | None = None
) -> tuple[dict[str, float], dict[str, float]]:
    """Compute actual look-through exposure matching Section 1's exact pie chart.

    Reads ``_lookthrough_alloc_from_total((lt or {}).get("total"))``, which stores
    cap percentages inside ``tot_alloc["market_cap"]`` and debt/arbitrage/cash in
    ``debt_pct`` + ``cash_other_pct``.
    """
    denom = float(total_mf or 0.0) or sum(float(r.get("market_value") or 0.0) for r in (rows or []))
    tot_alloc = _lookthrough_alloc_from_total((lt or {}).get("total"))
    if isinstance(tot_alloc, dict) and tot_alloc and denom > 0:
        mc = tot_alloc.get("market_cap") or {}
        raw_vals = {
            "Large Cap": float(mc.get("Large Cap") or 0.0),
            "Mid Cap": float(mc.get("Mid Cap") or 0.0),
            "Small Cap": float(mc.get("Small Cap") or 0.0),
            "International": float(mc.get("International") or 0.0),
            "Debt & Arbitrage": float(tot_alloc.get("debt_pct") or 0.0),
            "Gold": float(tot_alloc.get("gold_pct") or 0.0),
        }
        s = sum(raw_vals.values())
        if s > 0:
            exp_pct = {b: round(raw_vals[b] / s * 100.0, 2) for b in EXPOSURE_BUCKETS}
            diff = round(100.0 - sum(exp_pct.values()), 2)
            if diff != 0.0:
                top_b = max(EXPOSURE_BUCKETS, key=lambda k: exp_pct[k])
                exp_pct[top_b] = round(exp_pct[top_b] + diff, 2)
            exp_mv = {b: round(denom * exp_pct[b] / 100.0, 2) for b in EXPOSURE_BUCKETS}
            return exp_mv, exp_pct

    lt_by_code: dict[str, dict] = {}
    for f in (lt or {}).get("funds") or []:
        if f.get("scheme_code"):
            lt_by_code[str(f["scheme_code"])] = f

    exp_mv = {b: 0.0 for b in EXPOSURE_BUCKETS}
    for r in rows or []:
        mv = float(r.get("market_value") or 0.0)
        if mv <= 0:
            continue
        code = str(r.get("scheme_code") or "")
        f_lt = lt_by_code.get(code)
        if f_lt:
            alloc = _fund_allocation(f_lt)
            mc = alloc.get("market_cap") or {}
            lc = float(mc.get("Large Cap") or 0.0)
            mid = float(mc.get("Mid Cap") or 0.0)
            sc = float(mc.get("Small Cap") or 0.0)
            intl = float(mc.get("International") or 0.0)
            da = float(alloc.get("debt_pct") or 0.0)
            gold_pct = float(alloc.get("gold_pct") or 0.0)
            tot_a = lc + mid + sc + intl + da + gold_pct
            if tot_a > 0:
                exp_mv["Large Cap"] += mv * (lc / tot_a)
                exp_mv["Mid Cap"] += mv * (mid / tot_a)
                exp_mv["Small Cap"] += mv * (sc / tot_a)
                exp_mv["International"] += mv * (intl / tot_a)
                exp_mv["Debt & Arbitrage"] += mv * (da / tot_a)
                exp_mv["Gold"] += mv * (gold_pct / tot_a)
                continue
        b = r.get("bucket")
        if b in ("Large Cap", "Mid Cap", "Small Cap", "International"):
            exp_mv[b] += mv
        elif b in ("Debt", "Arbitrage"):
            exp_mv["Debt & Arbitrage"] += mv
        elif b == "Hybrid":
            exp_mv["Large Cap"] += mv * 0.65
            exp_mv["Debt & Arbitrage"] += mv * 0.35
        elif b == "Gold":
            exp_mv["Gold"] += mv

    total_mv = sum(exp_mv.values()) or denom
    if total_mv > 0:
        exp_pct = {b: round(exp_mv[b] / total_mv * 100.0, 2) for b in EXPOSURE_BUCKETS}
        diff = round(100.0 - sum(exp_pct.values()), 2)
        if diff != 0.0:
            top_b = max(EXPOSURE_BUCKETS, key=lambda k: exp_mv[k])
            exp_pct[top_b] = round(exp_pct[top_b] + diff, 2)
    else:
        exp_pct = {b: 0.0 for b in EXPOSURE_BUCKETS}
    return exp_mv, exp_pct


def _migrate_to_exposure_buckets(weights: dict[str, float | RangeDict]) -> dict[str, float | RangeDict]:
    """Convert any 7-bucket or 5-bucket overall portfolio weight dict into EXPOSURE_BUCKETS.

    Accepts both flat floats and {min, max} range dicts.  Ranges are preserved
    as-is (Hybrid/Debt/Arbitrage are collapsed to midpoints only when they are
    flat floats — range dicts pass through unchanged for the equity buckets).
    """
    out: dict[str, float | RangeDict] = {}
    for b in EXPOSURE_BUCKETS:
        v = weights.get(b, 0.0)
        out[b] = _as_range(v) if isinstance(v, dict) else float(v or 0.0)

    # Handle Hybrid → Large Cap + Debt & Arbitrage split (only for flat values)
    hyb = weights.get("Hybrid", 0.0)
    if isinstance(hyb, dict):
        hyb_val = _range_midpoint(hyb)
    else:
        hyb_val = float(hyb or 0.0)
    if hyb_val > 0:
        if isinstance(out["Large Cap"], dict):
            out["Large Cap"] = {
                "min": round(out["Large Cap"]["min"] + hyb_val * 0.65, 1),
                "max": round(out["Large Cap"]["max"] + hyb_val * 0.65, 1),
            }
        else:
            out["Large Cap"] = round(float(out["Large Cap"]) + hyb_val * 0.65, 2)
        if isinstance(out["Debt & Arbitrage"], dict):
            out["Debt & Arbitrage"] = {
                "min": round(out["Debt & Arbitrage"]["min"] + hyb_val * 0.35, 1),
                "max": round(out["Debt & Arbitrage"]["max"] + hyb_val * 0.35, 1),
            }
        else:
            out["Debt & Arbitrage"] = round(float(out["Debt & Arbitrage"]) + hyb_val * 0.35, 2)

    # Handle Debt + Arbitrage → Debt & Arbitrage (only when D&A key absent)
    if ("Debt" in weights or "Arbitrage" in weights) and "Debt & Arbitrage" not in weights:
        d_val = weights.get("Debt", 0.0)
        a_val = weights.get("Arbitrage", 0.0)
        da_val = _range_midpoint(d_val) if isinstance(d_val, dict) else float(d_val or 0.0)
        da_val += _range_midpoint(a_val) if isinstance(a_val, dict) else float(a_val or 0.0)
        if isinstance(out["Debt & Arbitrage"], dict):
            out["Debt & Arbitrage"] = {
                "min": round(out["Debt & Arbitrage"]["min"] + da_val, 1),
                "max": round(out["Debt & Arbitrage"]["max"] + da_val, 1),
            }
        else:
            out["Debt & Arbitrage"] = round(float(out["Debt & Arbitrage"]) + da_val, 2)

    # Normalize flat values to sum to 100 (ranges are left as-is)
    flat_keys = [b for b in EXPOSURE_BUCKETS if not isinstance(out[b], dict)]
    if flat_keys:
        total = sum(float(out[b]) for b in flat_keys)
        if total > 0:
            for b in flat_keys:
                out[b] = round(out[b] / total * 100.0, 2)
            diff = round(100.0 - sum(float(out[b]) for b in flat_keys), 2)
            if diff != 0.0:
                top_b = max(flat_keys, key=lambda k: float(out[k]))
                out[top_b] = round(out[top_b] + diff, 2)
    return out


def _overall_to_two_tier(overall_weights: dict[str, float | RangeDict]) -> tuple[float | RangeDict, dict[str, float | RangeDict]]:
    """Decompose overall EXPOSURE_BUCKETS weights/ranges into (target_equity_pct, within_equity_100_pct).

    Accepts both flat floats (backward-compat) and {min, max} range dicts.
    Returns the same type as the input (flat → flat, range → range).
    """
    eq_buckets = ["Large Cap", "Mid Cap", "Small Cap", "International"]

    has_ranges = any(isinstance(overall_weights.get(b), dict) for b in eq_buckets + ["Debt & Arbitrage"])

    if has_ranges:
        eq_min = sum(_as_range(overall_weights.get(b, 0.0))["min"] for b in eq_buckets)
        eq_max = sum(_as_range(overall_weights.get(b, 0.0))["max"] for b in eq_buckets)
        eq_range = {"min": round(eq_min, 1), "max": round(eq_max, 1)}
        within_eq: dict[str, RangeDict] = {}
        for b in eq_buckets:
            r = _as_range(overall_weights.get(b, 0.0))
            if eq_min > 0:
                wmin = round(r["min"] / eq_min * 100.0, 1)
            else:
                wmin = 0.0
            if eq_max > 0:
                wmax = round(r["max"] / eq_max * 100.0, 1)
            else:
                wmax = 0.0
            within_eq[b] = {"min": max(0.0, min(100.0, wmin)), "max": max(0.0, min(100.0, wmax))}
        return eq_range, within_eq
    else:
        eq_total = sum(float(overall_weights.get(b, 0.0) or 0.0) for b in eq_buckets)
        eq_total = round(max(0.0, min(100.0, eq_total)), 1)
        if eq_total > 0:
            within_eq = {
                b: round(float(overall_weights.get(b, 0.0) or 0.0) / eq_total * 100.0, 1)
                for b in eq_buckets
            }
            diff = round(100.0 - sum(within_eq.values()), 1)
            if diff != 0.0:
                top_b = max(eq_buckets, key=lambda k: within_eq[k])
                within_eq[top_b] = round(within_eq[top_b] + diff, 1)
        else:
            within_eq = {"Large Cap": 50.0, "Mid Cap": 25.0, "Small Cap": 15.0, "International": 10.0}
        return eq_total, within_eq


def _two_tier_to_overall(target_eq_pct: float | RangeDict, within_eq_pct: dict[str, float | RangeDict]) -> dict[str, float | RangeDict]:
    """Combine (target_equity_pct, within_equity_100_pct) into overall portfolio EXPOSURE_BUCKETS.

    Accepts both flat floats (backward-compat) and {min, max} range dicts.
    Returns the same type as the input.
    """
    eq_buckets = ["Large Cap", "Mid Cap", "Small Cap", "International"]

    is_range = isinstance(target_eq_pct, dict) or any(isinstance(v, dict) for v in within_eq_pct.values())

    if is_range:
        eq_r = _as_range(target_eq_pct)
        overall: dict[str, RangeDict] = {}
        for b in eq_buckets:
            wr = _as_range(within_eq_pct.get(b, 0.0))
            overall[b] = {
                "min": round(eq_r["min"] * wr["min"] / 100.0, 1),
                "max": round(eq_r["max"] * wr["max"] / 100.0, 1),
            }
        overall["Debt & Arbitrage"] = {
            "min": round(100.0 - eq_r["max"], 1),
            "max": round(100.0 - eq_r["min"], 1),
        }
        return overall
    else:
        eq_f = max(0.0, min(100.0, float(target_eq_pct)))
        debt_f = round(100.0 - eq_f, 2)
        overall = {
            b: round(eq_f * (float(within_eq_pct.get(b, 0.0) or 0.0) / 100.0), 2)
            for b in eq_buckets
        }
        overall["Debt & Arbitrage"] = debt_f
        diff = round(100.0 - sum(overall.values()), 2)
        if diff != 0.0:
            top_b = max(EXPOSURE_BUCKETS, key=lambda k: overall[k])
            overall[top_b] = round(overall[top_b] + diff, 2)
        return overall


def _three_tier_to_overall(
    target_eq_range: dict[str, float],
    target_debt_range: dict[str, float],
    target_gold_range: dict[str, float],
    within_eq_pct: dict[str, float | RangeDict],
) -> dict[str, RangeDict]:
    """Combine (equity range, debt range, gold range, within-equity 100%) into overall EXPOSURE_BUCKETS weights/ranges.

    Produces a 4-way asset-class split: Equity (split across Large/Mid/Small/International
    via within_eq), Debt & Arbitrage, and Gold — each as independent user-set ranges.

    Args:
        target_eq_range: {"min": x, "max": y} equity % of portfolio
        target_debt_range: {"min": x, "max": y} debt % of portfolio
        target_gold_range: {"min": x, "max": y} gold % of portfolio
        within_eq_pct: {bucket: value-or-range} within-equity splits summing to 100%

    Returns:
        dict with keys: Large Cap, Mid Cap, Small Cap, International, Debt & Arbitrage, Gold
        Each value is a {"min": ..., "max": ...} range dict. All maxes sum to ≥100 and
        all mins sum to ≤100.
    """
    eq_buckets = ["Large Cap", "Mid Cap", "Small Cap", "International"]

    eq_r = _as_range(target_eq_range)
    debt_r = _as_range(target_debt_range)
    gold_r = _as_range(target_gold_range)

    overall: dict[str, RangeDict] = {}
    for b in eq_buckets:
        wr = _as_range(within_eq_pct.get(b, 0.0))
        overall[b] = {
            "min": round(eq_r["min"] * wr["min"] / 100.0, 1),
            "max": round(eq_r["max"] * wr["max"] / 100.0, 1),
        }
    overall["Debt & Arbitrage"] = {
        "min": round(debt_r["min"], 1),
        "max": round(debt_r["max"], 1),
    }
    overall["Gold"] = {
        "min": round(gold_r["min"], 1),
        "max": round(gold_r["max"], 1),
    }
    return overall


def _normalize_plan_midpoints(
    target_ranges: dict[str, float | RangeDict],
) -> dict[str, float]:
    """Return bucket midpoints that sum to exactly 100%.

    Adjustment order (per user rules):
    - If total < 100: add to Large Cap up to its max, then Mid Cap up to its max.
    - If total > 100: subtract from Mid Cap down to its min, then Large Cap down to its min.
    - Stop as soon as the total hits 100%; never adjust beyond range bounds.
    """
    mids = {b: _range_midpoint(target_ranges.get(b, 0.0)) for b in EXPOSURE_BUCKETS}
    total = round(sum(mids.values()), 2)

    if abs(total - 100.0) < 0.01:
        return mids

    if total < 100.0:
        gap = round(100.0 - total, 2)
        # Large Cap first, up to its max
        lc_max = _as_range(target_ranges.get("Large Cap", 0.0))["max"]
        add_lc = min(gap, lc_max - mids["Large Cap"])
        mids["Large Cap"] = round(mids["Large Cap"] + add_lc, 2)
        gap = round(gap - add_lc, 2)
        if gap > 0.01:
            mc_max = _as_range(target_ranges.get("Mid Cap", 0.0))["max"]
            add_mc = min(gap, mc_max - mids["Mid Cap"])
            mids["Mid Cap"] = round(mids["Mid Cap"] + add_mc, 2)
            gap = round(gap - add_mc, 2)
    else:
        gap = round(total - 100.0, 2)
        # Mid Cap first, down to its min
        mc_min = _as_range(target_ranges.get("Mid Cap", 0.0))["min"]
        sub_mc = min(gap, mids["Mid Cap"] - mc_min)
        mids["Mid Cap"] = round(mids["Mid Cap"] - sub_mc, 2)
        gap = round(gap - sub_mc, 2)
        if gap > 0.01:
            lc_min = _as_range(target_ranges.get("Large Cap", 0.0))["min"]
            sub_lc = min(gap, mids["Large Cap"] - lc_min)
            mids["Large Cap"] = round(mids["Large Cap"] - sub_lc, 2)
            gap = round(gap - sub_lc, 2)

    return mids


def _exposure_to_fund_buckets(
    exp_weights: dict[str, float | RangeDict], cur_fund_bucket_mv: dict[str, float]
) -> dict[str, float]:
    """Map 5 exposure targets back into the 7 BUCKETS expected by Tab 4 rebalancing.

    Accepts both flat floats and {min, max} range dicts — ranges are collapsed
    to their midpoint for rebalancing math.
    """
    fund_w = {b: 0.0 for b in BUCKETS}
    for b in ("Large Cap", "Mid Cap", "Small Cap", "International"):
        fund_w[b] = round(_range_midpoint(exp_weights.get(b, 0.0)), 2)
    da_target = round(_range_midpoint(exp_weights.get("Debt & Arbitrage", 0.0)), 2)
    gold_target = round(_range_midpoint(exp_weights.get("Gold", 0.0)), 2)
    cur_debt = float(cur_fund_bucket_mv.get("Debt", 0.0) or 0.0)
    cur_arb = float(cur_fund_bucket_mv.get("Arbitrage", 0.0) or 0.0)
    debt_share = (cur_debt / (cur_debt + cur_arb)) if (cur_debt + cur_arb) > 0 else 0.5
    fund_w["Debt"] = round(da_target * debt_share, 2)
    fund_w["Arbitrage"] = round(da_target * (1.0 - debt_share), 2)
    fund_w["Hybrid"] = 0.0
    fund_w["Gold"] = gold_target
    diff = round(100.0 - sum(fund_w.values()), 2)
    if diff != 0.0:
        top_b = max(BUCKETS, key=lambda k: fund_w[k])
        fund_w[top_b] = round(fund_w[top_b] + diff, 2)
    return fund_w


def _rule_based_target_allocation_with_liquidity(
    age: int,
    risk: str,
    horizon: int,
    target_return: float,
    liquidity_buffer_lakh: float = 0.0,
    total_mf: float = 0.0,
    goals_notes: str = "",
) -> dict[str, float]:
    """Goal- and profile-aware target allocation across EXPOSURE_BUCKETS."""
    notes_l = (goals_notes or "").lower()
    is_max_growth = any(
        k in notes_l for k in ("50cr", "50 cr", "shortest", "aggressive", "max growth", "wealth", "compound", "10x", "5x")
    )

    # Set baseline Equity:Debt based on risk, horizon, and explicit capital-growth goals
    if risk == "Aggressive" or is_max_growth:
        eq_target = 85.0 if horizon >= 7 else 80.0
        within_eq = {"Large Cap": 40.0, "Mid Cap": 30.0, "Small Cap": 20.0, "International": 10.0}
    elif risk == "Moderate":
        eq_target = 75.0 if horizon >= 7 else 65.0
        within_eq = {"Large Cap": 50.0, "Mid Cap": 25.0, "Small Cap": 15.0, "International": 10.0}
    else:
        eq_target = 50.0 if horizon >= 7 else 40.0
        within_eq = {"Large Cap": 65.0, "Mid Cap": 20.0, "Small Cap": 5.0, "International": 10.0}

    # Carve out explicit liquidity buffer into Debt & Arbitrage
    if liquidity_buffer_lakh > 0:
        if total_mf > 0:
            liq_pct = min(25.0, (liquidity_buffer_lakh * 1_00_000.0 / total_mf) * 100.0)
        else:
            liq_pct = min(20.0, liquidity_buffer_lakh * 2.0)
        eq_target = max(25.0, round(eq_target - liq_pct, 1))

    return _two_tier_to_overall(eq_target, within_eq)


def _call_direct_advisor_llm(system_prompt: str, user_prompt: str) -> str | None:
    """Call raw LLM completion via research.llm.LLMClient.generate(system_prompt, user_prompt)."""
    try:
        from research.llm import LLMClient

        client = LLMClient()
        res = client.generate(system_prompt=system_prompt, user_prompt=user_prompt)
        text = getattr(res, "text", None) if not isinstance(res, str) else res
        if isinstance(text, str) and text.strip():
            return text.strip()
    except Exception:  # noqa: BLE001, S110
        pass
    return None


def _ai_recommend_allocation(
    age: int,
    risk: str,
    horizon: int,
    target_return: float,
    ctx: AppContext,
    existing_plan: dict[str, float | RangeDict] | None = None,
    actual_pct: dict[str, float] | None = None,
    drift_pct: dict[str, float] | None = None,
    liquidity_buffer_lakh: float = 0.0,
    goals_notes: str = "",
    total_mf: float = 0.0,
    family_plan: dict[str, float | RangeDict] | None = None,
    target_ranges: dict[str, float | RangeDict] | None = None,
    sip_entries: list[dict] | None = None,
    stp_entries: list[dict] | None = None,
    sip_stp_flow: dict[str, float] | None = None,
    projected_exp_mv: dict[str, float] | None = None,
    projected_exp_pct: dict[str, float] | None = None,
    harvest_rows: list[dict] | None = None,
    stp_adjustments: list[dict] | None = None,
) -> tuple[dict[str, float], str, dict[str, str], bool]:
    """Review Existing Two-Tier MF Allocation Plan vs. Actual Look-Through Exposure.

    Also weighs the user's target RANGE (min–max per bucket), active SIPs/STPs,
    the 12-month projected position (current + systematic flows), specific
    fund-level LTCG harvesting candidates, and specific STP adjustment
    recommendations so the advice is concrete and fund-specific.
    """
    alloc = _rule_based_target_allocation_with_liquidity(
        age,
        risk,
        horizon,
        target_return,
        liquidity_buffer_lakh=liquidity_buffer_lakh,
        total_mf=total_mf,
        goals_notes=goals_notes,
    )
    eq_sug, within_eq_sug = _overall_to_two_tier(alloc)
    debt_sug = round(100.0 - eq_sug, 1)

    rationale = (
        f"Goal-calibrated benchmark for Age {age}, {risk} risk, {horizon}-year horizon "
        f"(liquidity buffer ₹{liquidity_buffer_lakh:.1f}L): **{eq_sug:.1f}% Equity : {debt_sug:.1f}% Debt & Arbitrage** "
        f"| Within-Equity (100%): Large {within_eq_sug['Large Cap']:.1f}%, Mid {within_eq_sug['Mid Cap']:.1f}%, "
        f"Small {within_eq_sug['Small Cap']:.1f}%, International {within_eq_sug['International']:.1f}%."
    )

    eq_act, within_eq_act = (
        _overall_to_two_tier(actual_pct)
        if actual_pct
        else (0.0, {b: 0.0 for b in ("Large Cap", "Mid Cap", "Small Cap", "International")})
    )
    debt_act = round(100.0 - eq_act, 1)

    def _fmt(v: float | RangeDict) -> str:
        r = _as_range(v)
        if r["min"] == r["max"]:
            return f"{r['min']:.1f}%"
        return f"{r['min']:.0f}–{r['max']:.0f}%"

    if existing_plan:
        eq_plan, within_eq_plan = _overall_to_two_tier(existing_plan)
        eq_plan_mid = _range_midpoint(eq_plan) if isinstance(eq_plan, dict) else float(eq_plan)
        eq_gap_vs_bench = round(eq_plan_mid - eq_sug, 1)
        eq_drift_vs_act = round(eq_plan_mid - eq_act, 1)
        cap_notes = []
        for cap in ("Large Cap", "Mid Cap", "Small Cap", "International"):
            p_cap = within_eq_plan[cap]
            p_cap_mid = _range_midpoint(p_cap) if isinstance(p_cap, dict) else float(p_cap)
            a_cap = within_eq_act[cap]
            d_cap = round(p_cap_mid - a_cap, 1)
            if abs(d_cap) >= 2.0:
                direction = "underweight" if d_cap > 0 else "overweight"
                cap_notes.append(
                    f"{cap} is {abs(d_cap):.1f}pp {direction} within equity "
                    f"({a_cap:.1f}% actual vs. {_fmt(p_cap)} plan)"
                )
        cap_summary = "; ".join(cap_notes) if cap_notes else "within-equity cap weights are closely aligned with actuals"
        fam_note = ""
        if family_plan:
            fam_eq, _ = _overall_to_two_tier(family_plan)
            fam_eq_mid = _range_midpoint(fam_eq) if isinstance(fam_eq, dict) else float(fam_eq)
            fam_note = (
                f" Compared to the overall Family policy ({fam_eq_mid:.1f}% : {100.0 - fam_eq_mid:.1f}%), "
                f"this scope is {eq_plan_mid - fam_eq_mid:+.1f}pp on Equity."
            )
        critique = (
            f"**1. Asset Class Ratio & Goal Fit (Equity : Debt & Arbitrage):** Your plan sets **{_fmt(eq_plan)}** "
            f"(vs. actual look-through **{eq_act:.1f}% : {debt_act:.1f}%**, drift {eq_drift_vs_act:+.1f}pp on Equity) "
            f"and sits {eq_gap_vs_bench:+.1f}pp vs. the {eq_sug:.1f}% : {debt_sug:.1f}% goal-calibrated benchmark.{fam_note}\n\n"
            f"**2. Within-Equity Cap & International Split (100% Equity Sleeve):** Your target split is "
            f"**{_fmt(within_eq_plan['Large Cap'])} Large / {_fmt(within_eq_plan['Mid Cap'])} Mid / "
            f"{_fmt(within_eq_plan['Small Cap'])} Small / {_fmt(within_eq_plan['International'])} International**. "
            f"Currently, {cap_summary}.\n\n"
            f"**3. Compounding & Tax-Aware Execution:** Reaching a higher corpus target in the shortest feasible window "
            f"relies on high equity compounding plus steady SIP step-ups rather than holding excess debt; harvest up to "
            f"₹1.25L/year in LTCG per PAN to trim overweight sleeves tax-free and direct new inflows into underweight caps."
        )
    else:
        critique = (
            f"Actual look-through exposure is **{eq_act:.1f}% Equity : {debt_act:.1f}% Debt & Arbitrage** "
            f"(Within-Equity: {within_eq_act['Large Cap']:.1f}% Large / {within_eq_act['Mid Cap']:.1f}% Mid / "
            f"{within_eq_act['Small Cap']:.1f}% Small / {within_eq_act['International']:.1f}% International)."
        )

    used_llm = False
    person_label = getattr(ctx.filters, "person_name", None) or "All people (Family)"
    sys_prompt = (
        "You are an Indian Mutual Fund portfolio advisor reviewing a two-tier MF allocation policy. "
        "CRITICAL RULES: "
        "1) Any rupee figure in the user's Goals/Notes (such as '50 Cr') is a FUTURE TARGET WEALTH GOAL to grow toward, "
        "NEVER 'new cash available today'. "
        "2) Evaluate ONLY Tier 1 (Equity vs. Debt & Arbitrage %) and Tier 2 (Within-Equity = 100% split across "
        "Large Cap, Mid Cap, Small Cap, International) against the user's current corpus, horizon, risk, and goal. "
        "3) Do NOT invoke or mimic a trade execution engine, do NOT output JSON/key-value tables or 'cash_available', "
        "and format your advice in 3 concise, high-signal bullet points (Equity:Debt & Goal Math, Within-Equity Split, and Tax-Aware Execution). "
        "4) Weigh the user's target RANGE (min–max % per bucket), their active SIPs/STPs (monthly ₹ per bucket), and the "
        "12-month projected exposure (current corpus plus systematic flows). If the projected position lands outside the "
        "target range, prefer redirecting future SIPs/STPs and tax-free LTCG trims over immediate taxable sells; never "
        "suggest selling purely to hit a midpoint when the projection stays within range."
    )
    eq_p_v, w_p_v = _overall_to_two_tier(existing_plan) if existing_plan else (eq_act, within_eq_act)
    eq_p_v_mid = _range_midpoint(eq_p_v) if isinstance(eq_p_v, dict) else float(eq_p_v)
    # --- SIP/STP + 1-year projection context for the AI advisor ---
    _sip_monthly = sum(float(e.get("amount") or 0.0) for e in (sip_entries or []))
    _stp_monthly = sum(float(e.get("amount") or 0.0) for e in (stp_entries or []))
    _flow = sip_stp_flow or {b: 0.0 for b in EXPOSURE_BUCKETS}
    _flow_desc = "; ".join(
        f"{b}: ₹{_flow.get(b, 0.0):,.0f}/mo" for b in EXPOSURE_BUCKETS if abs(_flow.get(b, 0.0)) >= 1.0
    ) or "₹0/mo (no material systematic flows)"
    _proj_desc = "; ".join(
        f"{b} {projected_exp_pct.get(b, 0.0):.1f}%" for b in EXPOSURE_BUCKETS
    ) if projected_exp_pct else "n/a"
    _range_flags = []
    if target_ranges and projected_exp_pct:
        for b in EXPOSURE_BUCKETS:
            r = _as_range(target_ranges.get(b, 0.0))
            pc = projected_exp_pct.get(b, 0.0)
            flag = "within" if r["min"] - 0.5 <= pc <= r["max"] + 0.5 else "BREACH"
            _range_flags.append(f"{b} {pc:.1f}% (range {r['min']:.0f}–{r['max']:.0f}%): {flag}")
    _range_desc = "; ".join(_range_flags) if _range_flags else "no target range set"

    # Fund-level harvesting summary for AI context
    _harvest_desc = "; ".join(
        f"{r['Scheme']} ({r['Bucket']}): redeem {r['Units to redeem']} units @ ₹{r['NAV ₹']} = ₹{r['Proceeds ₹']:,.0f}, gain ₹{r['Gain ₹']:,.0f}"
        for r in (harvest_rows or [])
    ) or "no specific lots within ₹1.25L LTCG cap"

    # STP adjustment summary for AI context
    _stp_desc = "; ".join(
        f"{r['Source → Dest']} ({r['Bucket']}): ₹{r['Current ₹/mo']:,.0f}/mo → ₹{r['Recommended ₹/mo']:,.0f}/mo ({r['Change ₹/mo']:+,.0f}/mo)"
        for r in (stp_adjustments or [])
    ) or "no STP changes needed"

    user_prompt = (
        f"Scope: {person_label} | Current MF Corpus: ₹{total_mf:,.0f} (Direct equity excluded)\n"
        f"Profile: Age {age}, Risk {risk}, Horizon {horizon} yrs, Target Return {target_return}% p.a., Liquidity Buffer ₹{liquidity_buffer_lakh:.1f}L\n"
        f"User Goal & Notes (future wealth objective, NOT current cash): {goals_notes or 'None'}\n"
        f"Actual Look-Through: {eq_act:.1f}% Equity : {debt_act:.1f}% Debt & Arbitrage | Within-Equity (100%): {within_eq_act}\n"
        f"User Existing Plan: {eq_p_v_mid:.1f}% Equity : {100.0 - eq_p_v_mid:.1f}% Debt & Arbitrage | Within-Equity (100%): {w_p_v}\n"
        f"Family Policy (if individual scope): {family_plan or 'N/A (Family scope)'}\n"
        f"Goal-Calibrated Benchmark: {eq_sug:.1f}% Equity : {debt_sug:.1f}% Debt & Arbitrage | Within-Equity (100%): {within_eq_sug}\n"
        f"Target range (min–max % per bucket): {target_ranges or 'None set'}\n"
        f"Active SIPs/STPs (monthly ₹ per bucket): {_flow_desc} | total SIP ₹{_sip_monthly:,.0f}/mo, STP ₹{_stp_monthly:,.0f}/mo\n"
        f"Projected exposure in 12 months (current + SIP/STP flows): {_proj_desc}\n"
        f"Projected vs target range: {_range_desc}\n"
        f"Fund-level LTCG harvest candidates (specific lots, tax-free within ₹1.25L): {_harvest_desc}\n"
        f"STP adjustment recommendations (specific pairs, ₹/mo): {_stp_desc}\n"
    )
    llm_reply = _call_direct_advisor_llm(sys_prompt, user_prompt)
    if llm_reply:
        critique = llm_reply
        used_llm = True

    return alloc, rationale, {"critique": critique}, used_llm


def _bucket_flow_from_sips_stps(
    sip_entries: list[dict],
    stp_entries: list[dict],
    bucket_by_code: dict[str, str],
) -> dict[str, float]:
    """Aggregate monthly SIP/STP flow (₹) per EXPOSURE_BUCKET.

    SIPs are new external money into the destination scheme's bucket.
    STPs recycle money within the portfolio: outflow from a non-equity
    source (Debt & Arbitrage) reduces Debt & Arbitrage, inflow into an
    equity/hybrid destination tops up that bucket.  Hybrid flows are split
    65% Large Cap / 35% Debt & Arbitrage, mirroring
    _build_tax_aware_rebalance_plan.  Unmapped buckets are ignored.
    """
    flow = {b: 0.0 for b in EXPOSURE_BUCKETS}

    def _add(bucket: str, amt: float) -> None:
        if bucket in ("Large Cap", "Mid Cap", "Small Cap", "International"):
            flow[bucket] += amt
        elif bucket in ("Debt", "Arbitrage"):
            flow["Debt & Arbitrage"] += amt
        elif bucket == "Hybrid":
            flow["Large Cap"] += amt * 0.65
            flow["Debt & Arbitrage"] += amt * 0.35

    for e in (sip_entries or []):
        code = str(e.get("scheme_code") or "").strip().upper()
        b = bucket_by_code.get(code, "")
        if b:
            _add(b, float(e.get("amount") or 0.0))

    for e in (stp_entries or []):
        amt = float(e.get("amount") or 0.0)
        src = str(e.get("source_code") or "").strip().upper()
        dst = str(e.get("dest_code") or "").strip().upper()
        sb = bucket_by_code.get(src, "")
        db = bucket_by_code.get(dst, "")
        if sb:
            _add(sb, -amt)  # source bucket depleted (typically Debt & Arbitrage)
        if db:
            _add(db, amt)  # destination bucket topped up (equity / hybrid)

    return {b: round(v, 2) for b, v in flow.items()}


def _stp_flow_by_bucket(
    stp_entries: list[dict],
    bucket_by_code: dict[str, str],
) -> dict[str, float]:
    """Monthly STP inflow amount per exposure bucket (destination side).

    Groups STP entries by (source_code, dest_code, person_name, amount) — the
    same granularity as Section 1's STP table — computes the frequency-aware
    monthly run-rate for each group via ``_monthly_from_stp_matches``, and
    attributes it to the destination scheme's bucket.  Outflows from a Debt /
    Arbitrage source reduce that bucket; Hybrid destinations split 65% Large
    Cap / 35% Debt & Arbitrage.

    Returns {bucket: monthly_stp_amount} for Large Cap, Mid Cap, Small Cap,
    International, Debt & Arbitrage.
    """
    flow = {b: 0.0 for b in EXPOSURE_BUCKETS}

    def _add(bucket: str, amt: float) -> None:
        if bucket in ("Large Cap", "Mid Cap", "Small Cap", "International"):
            flow[bucket] += amt
        elif bucket in ("Debt", "Arbitrage"):
            flow["Debt & Arbitrage"] += amt
        elif bucket == "Hybrid":
            flow["Large Cap"] += amt * 0.65
            flow["Debt & Arbitrage"] += amt * 0.35

    # Group by (source_code, dest_code, person_name, amount) — matches
    # Section 1's per-pair+amount granularity and _compute_stp_adjustments.
    groups: dict[tuple[str, str, str, float], list[dict]] = {}
    for e in (stp_entries or []):
        src_code = str(e.get("source_code") or "").strip().upper()
        dst_code = str(e.get("dest_code") or "").strip().upper()
        person = str(e.get("person_name") or "").strip()
        amt = round(float(e.get("amount", 0) or 0), -2)
        if not src_code or not dst_code:
            continue
        groups.setdefault((src_code, dst_code, person, amt), []).append(e)

    for (src_code, dst_code, person, amt), entries in groups.items():
        monthly_total = _monthly_from_stp_matches(entries)
        if monthly_total <= 0:
            continue
        sb = bucket_by_code.get(src_code, "")
        db = bucket_by_code.get(dst_code, "")
        if sb:
            _add(sb, -monthly_total)   # source bucket depleted
        if db:
            _add(db, monthly_total)    # destination bucket topped up

    return {b: round(v, 2) for b, v in flow.items()}


def _stp_override_db_path() -> Path:
    return Path("data/mf_lookthrough.sqlite3")


def load_stp_monthly_overrides(person_key: str) -> dict[tuple[str, str, str], float]:
    """Load saved monthly STP overrides keyed by (source_code, dest_code, bucket)."""
    db_path = _stp_override_db_path()
    if not db_path.exists():
        return {}
    import sqlite3
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            """
            SELECT source_code, dest_code, bucket, monthly_amount
            FROM stp_monthly_overrides
            WHERE person_key = ?
            """,
            (person_key or "all",),
        ).fetchall()
    except sqlite3.Error:
        return {}
    finally:
        conn.close()
    return {
        (str(s).upper(), str(d).upper(), str(b)): float(amt)
        for s, d, b, amt in rows
    }


def save_stp_monthly_overrides(
    person_key: str,
    entries: list[dict],
    source_stamp: str = "",
) -> int:
    """Persist explicit monthly STP rows into stp_monthly_overrides."""
    import sqlite3
    db_path = _stp_override_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS stp_monthly_overrides (
                person_key TEXT NOT NULL,
                source_code TEXT NOT NULL,
                dest_code TEXT NOT NULL,
                bucket TEXT NOT NULL,
                monthly_amount REAL NOT NULL,
                frequency TEXT NOT NULL DEFAULT 'Monthly',
                source_stamp TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (person_key, source_code, dest_code, bucket)
            )
            """
        )
        pkey = person_key or "all"
        if entries:
            conn.execute("DELETE FROM stp_monthly_overrides WHERE person_key = ?", (pkey,))
        aggregated: dict[tuple[str, str, str], dict] = {}
        for row in entries:
            src_code = str(row.get("source_code") or "").strip().upper()
            dst_code = str(row.get("dest_code") or "").strip().upper()
            bucket = str(row.get("bucket") or "").strip()
            amt = float(row.get("monthly_amount") or 0.0)
            freq = str(row.get("frequency") or "Monthly").strip() or "Monthly"
            key = (src_code, dst_code, bucket)
            if key not in aggregated:
                aggregated[key] = {"amount": 0.0, "freqs": []}
            aggregated[key]["amount"] += amt
            if freq not in aggregated[key]["freqs"]:
                aggregated[key]["freqs"].append(freq)

        saved = 0
        for (src_code, dst_code, bucket), item in aggregated.items():
            conn.execute(
                """
                INSERT INTO stp_monthly_overrides (
                    person_key, source_code, dest_code, bucket,
                    monthly_amount, frequency, source_stamp
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(person_key, source_code, dest_code, bucket) DO UPDATE SET
                    monthly_amount = excluded.monthly_amount,
                    frequency = excluded.frequency,
                    source_stamp = excluded.source_stamp,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    pkey,
                    src_code,
                    dst_code,
                    bucket,
                    item["amount"],
                    ", ".join(item["freqs"]),
                    source_stamp,
                ),
            )
            saved += 1
        conn.commit()
        return saved
    finally:
        conn.close()


def _project_position_1yr(
    actual_exp_mv: dict[str, float],
    monthly_flow_by_bucket: dict[str, float],
) -> dict[str, float]:
    """Flow-only 12-month projection: current MV + 12 * monthly flow."""
    return {
        b: round(
            float(actual_exp_mv.get(b, 0.0)) + 12.0 * float(monthly_flow_by_bucket.get(b, 0.0)),
            2,
        )
        for b in EXPOSURE_BUCKETS
    }


def _bucket_to_exposure(b: str) -> str:
    """Map a 7-bucket label to an EXPOSURE_BUCKET label."""
    if b in ("Debt", "Arbitrage"):
        return "Debt & Arbitrage"
    if b == "Hybrid":
        return "Large Cap"  # hybrid equity sleeve approximates large cap
    return b


def _monthly_from_stp_matches(entries: list[dict]) -> float:
    """Compute monthly STP total from individual match entries.

    Uses the same frequency-aware logic as Section 1's STP table:
    groups matches by (source_code, dest_code, person_name), then by amount,
    infers frequency from date gaps within each amount group, and sums
    monthly amounts.
    """
    if not entries:
        return 0.0

    # Group entries by (source_code, dest_code, person_name) — same as Section 1
    groups: dict[tuple[str, str, str], list[dict]] = {}
    for e in entries:
        key = (
            str(e.get("source_code") or "").strip().upper(),
            str(e.get("dest_code") or "").strip().upper(),
            str(e.get("person_name") or "").strip(),
        )
        groups.setdefault(key, []).append(e)

    total_monthly = 0.0

    for grp in groups.values():
        # Within each group, group by rounded amount
        amt_to_entries: dict[float, list[dict]] = {}
        for e in grp:
            amt = round(float(e.get("amount", 0) or 0), -2)
            amt_to_entries.setdefault(amt, []).append(e)

        amounts_unique = sorted(amt_to_entries.keys())

        if len(amounts_unique) > 1:
            counts = [len(amt_to_entries[a]) for a in amounts_unique]
            if max(counts) > min(counts) * 2:
                # Different amounts with different frequencies → sum individually
                for amt in amounts_unique:
                    grp_entries = amt_to_entries[amt]
                    grp_dates = [e.get("first_date", "") for e in grp_entries if e.get("first_date")]
                    if not grp_dates:
                        total_monthly += amt * len(grp_entries)
                        continue
                    try:
                        f_d = datetime.fromisoformat(grp_dates[0][:10])
                        l_d = datetime.fromisoformat(grp_dates[-1][:10])
                    except (TypeError, ValueError):
                        total_monthly += amt * len(grp_entries)
                        continue
                    if len(grp_entries) <= 1 or l_d <= f_d:
                        total_monthly += amt * len(grp_entries)
                        continue
                    ag = (l_d - f_d).days / (len(grp_entries) - 1)
                    if ag <= 10:
                        total_monthly += amt * 4
                    elif ag <= 20:
                        total_monthly += amt * 2
                    elif ag <= 45:
                        total_monthly += amt
                    elif ag <= 100:
                        total_monthly += amt / 3
                    else:
                        total_monthly += amt * 30 / ag
                continue

        # Same frequency → use average amount with overall date range
        grp_dates = [e.get("first_date", "") for e in grp if e.get("first_date")]
        avg_amount = sum(float(e.get("amount", 0) or 0) for e in grp) / len(grp)
        if not grp_dates:
            total_monthly += avg_amount * len(grp)
            continue
        try:
            f_d = datetime.fromisoformat(grp_dates[0][:10])
            l_d = datetime.fromisoformat(grp_dates[-1][:10])
        except (TypeError, ValueError):
            total_monthly += avg_amount * len(grp)
            continue
        if len(grp_dates) <= 1 or l_d <= f_d:
            total_monthly += avg_amount * len(grp)
            continue
        ag = (l_d - f_d).days / (len(grp_dates) - 1)
        if ag <= 10:
            total_monthly += avg_amount * 4
        elif ag <= 20:
            total_monthly += avg_amount * 2
        elif ag <= 45:
            total_monthly += avg_amount
        elif ag <= 100:
            total_monthly += avg_amount / 3
        else:
            total_monthly += avg_amount * 30 / ag

    return total_monthly

def _stp_freq_label(entries: list[dict]) -> str:
    """Infer a display frequency label (Weekly / Fortnightly / Monthly / Quarterly)
    from STP entry date gaps, mirroring Section 1's inference.

    Defaults to ``Monthly`` when dates are absent or ambiguous.
    """
    dates = [
        str(e.get("first_date") or e.get("last_date") or "")[:10]
        for e in (entries or [])
        if e.get("first_date") or e.get("last_date")
    ]
    if len(dates) <= 1:
        return "Monthly"
    try:
        f = datetime.fromisoformat(dates[0])
        l = datetime.fromisoformat(dates[-1])
    except (TypeError, ValueError):
        return "Monthly"
    if l <= f:
        return "Monthly"
    avg_gap = (l - f).days / (len(dates) - 1)
    if avg_gap <= 10:
        return "Weekly"
    if avg_gap <= 20:
        return "Fortnightly"
    if avg_gap <= 45:
        return "Monthly"
    if avg_gap <= 100:
        return "Quarterly"
    return "Monthly"


def _compute_stp_adjustments(
    rows: list[dict],
    stp_entries: list[dict],
    projected_exp_pct: dict[str, float],
    target_ranges: dict[str, float | RangeDict],
    proj_total: float,
    stp_overrides: dict[tuple[str, str, str], float] | None = None,
) -> list[dict]:
    """Recommend STP amount changes so 12-month projected exposure stays in target range.

    Engine 2 — STP Adjustment Plan (projected drift + active overrides):

    - Projected above max → keep the STP running (no forced stop / cancellation);
      redirect future SIP / lumpsum / harvesting to underweight buckets instead.
    - Projected below min → increase inflow into that bucket.
    - ``Current STP ₹/mo`` is driven from ``stp_monthly_overrides`` (deduplicated per
      person / source / dest / bucket) when an override exists, otherwise from the
      inferred STP entries.  Active STPs stay on their floor via
      :func:`_rebalance_stp_rows_keep_active` (``min_keep_ratio=1.0``); budget/cap
      checks run per ``(person, bucket)``.
    Collapses fragmented STP entries into one row per STP key
    ``(person, source_code, dest_code, bucket)`` (distinct destinations are never
    merged since dest_code is part of the key).
    """
    adjustments: list[dict] = []
    if proj_total <= 0:
        return adjustments

    code_to_bucket: dict[str, str] = {}
    code_to_name: dict[str, str] = {}
    active_by_bucket: dict[str, list[dict]] = {}
    for r in rows or []:
        code = str(r.get("scheme_code") or "").strip().upper()
        name = str(r.get("scheme_name") or "").strip()
        if code and name:
            code_to_name[code] = name
        b7 = str(r.get("bucket") or "").strip()
        eb = _bucket_to_exposure(b7) if b7 else ""
        if code and eb:
            code_to_bucket[code] = eb
        mv = float(r.get("market_value") or 0.0)
        units = float(r.get("units") or 0.0) if "units" in r else None
        if mv > 0.0 and (units is None or units > 0.0) and eb in EXPOSURE_BUCKETS:
            active_by_bucket.setdefault(eb, []).append(r)

    # Index readable names/buckets from stp_entries without summing raw amounts.
    entry_meta: dict[tuple[str, str, str], dict] = {}
    for e in (stp_entries or []):
        person = str(e.get("person_name") or e.get("person") or "—").strip() or "—"
        src_code = str(e.get("source_code") or "").strip().upper()
        dst_code = str(e.get("dest_code") or "").strip().upper()
        src_name = str(e.get("source_name") or e.get("source_fund") or code_to_name.get(src_code) or src_code or "Source").strip()
        dst_name = str(e.get("dest_name") or e.get("dest_fund") or code_to_name.get(dst_code) or dst_code or "Dest").strip()
        freq = str(e.get("frequency") or "Monthly").strip() or "Monthly"
        bucket = code_to_bucket.get(dst_code) or _bucket_to_exposure(str(e.get("bucket") or ""))
        meta = {
            "Person": person,
            "Source Fund": src_name,
            "Dest Fund": dst_name,
            "Bucket": bucket,
            "Frequency": freq,
        }
        entry_meta[(person.lower(), src_code, dst_code)] = meta
        entry_meta.setdefault(("", src_code, dst_code), meta)

    aggregated: dict[tuple, dict] = {}

    # Primary source of truth: stp_monthly_overrides (already monthly ₹ in DB).
    # Primary source of truth: stp_monthly_overrides keyed by (source_code, dest_code, bucket).
    for ov_key, ov_val in (stp_overrides or {}).items():
        try:
            monthly_amt = float(ov_val)
        except (TypeError, ValueError):
            continue
        if not isinstance(ov_key, tuple) or len(ov_key) < 3:
            continue
        src_code = str(ov_key[0] or "").strip().upper()
        dst_code = str(ov_key[1] or "").strip().upper()
        ov_bucket = str(ov_key[2] or "").strip()
        meta = entry_meta.get(("", src_code, dst_code)) or {}
        _mapped = _bucket_to_exposure(ov_bucket) if ov_bucket else ""
        if _mapped not in EXPOSURE_BUCKETS and ov_bucket.lower() == "hybrid":
            _mapped = code_to_bucket.get(dst_code) or "Large Cap"
        bucket = (
            _mapped
            if _mapped in EXPOSURE_BUCKETS
            else (ov_bucket if ov_bucket in EXPOSURE_BUCKETS else (meta.get("Bucket") or code_to_bucket.get(dst_code) or ""))
        )
        if bucket not in EXPOSURE_BUCKETS:
            continue
        person = meta.get("Person") or "—"
        src_name = meta.get("Source Fund") or code_to_name.get(src_code) or src_code or "Source"
        dst_name = meta.get("Dest Fund") or code_to_name.get(dst_code) or dst_code or "Dest"
        freq = meta.get("Frequency") or "Monthly"
        key = (person.lower(), src_code or src_name, dst_code or dst_name, bucket)
        aggregated[key] = {
            "Person": person,
            "Source Fund": src_name,
            "Dest Fund": dst_name,
            "Bucket": bucket,
            "Frequency": freq,
            "Current STP ₹/mo": monthly_amt,
        }
    # Merge unoverridden stp_entries so existing legs (e.g., Mid Cap) stay visible.
    if stp_entries:
        _existing_dests = {k[2] for k in aggregated if len(k) > 2 and k[2]}
        _existing_buckets = {k[3].strip().lower() for k in aggregated if len(k) > 3}
        for e in stp_entries:
            person = str(e.get("person_name") or e.get("person") or "—").strip() or "—"
            src_code = str(e.get("source_code") or "").strip().upper()
            dst_code = str(e.get("dest_code") or "").strip().upper()
            dst_name = str(e.get("dest_name") or e.get("scheme_name") or dst_code).strip()
            raw_bucket = str(e.get("bucket") or "").strip()
            bucket = code_to_bucket.get(dst_code) or _bucket_to_exposure(raw_bucket)
            if bucket not in EXPOSURE_BUCKETS and "mid" in (raw_bucket + " " + dst_name).lower():
                bucket = "Mid Cap"
            if bucket not in EXPOSURE_BUCKETS:
                continue
            if dst_code and dst_code in _existing_dests and bucket.lower() in _existing_buckets:
                continue
            freq = str(e.get("frequency") or "Monthly").strip() or "Monthly"
            monthly_amt = float(e.get("monthly_amount") or e.get("amount") or e.get("tranche") or 0.0)
            key = (person.lower(), src_code or str(e.get("source_name") or ""), dst_code or dst_name, bucket)
            if key not in aggregated:
                aggregated[key] = {
                    "Person": person,
                    "Source Scheme": str(e.get("source_name") or src_code or "Arbitrage / Debt"),
                    "Destination Scheme": dst_name or dst_code,
                    "Bucket": bucket,
                    "Frequency": freq,
                    "Current STP ₹/mo": monthly_amt,
                }
                _existing_buckets.add(bucket.lower())
    # Fallback only when DB overrides are empty.
    if not aggregated:
        seen_entries: set[tuple] = set()
        for e in (stp_entries or []):
            person = str(e.get("person_name") or e.get("person") or "—").strip() or "—"
            src_code = str(e.get("source_code") or "").strip().upper()
            dst_code = str(e.get("dest_code") or "").strip().upper()
            freq = str(e.get("frequency") or "Monthly").strip() or "Monthly"
            raw_amt = e.get("monthly_amount") if e.get("monthly_amount") is not None else e.get("amount")
            amt = float(raw_amt or 0.0)
            sig = (person.lower(), src_code, dst_code, freq.lower(), round(amt, 2))
            if sig in seen_entries:
                continue
            seen_entries.add(sig)
            bucket = code_to_bucket.get(dst_code) or _bucket_to_exposure(str(e.get("bucket") or ""))
            if bucket not in EXPOSURE_BUCKETS:
                continue
            src_name = str(e.get("source_name") or e.get("source_fund") or code_to_name.get(src_code) or src_code or "Source").strip()
            dst_name = str(e.get("dest_name") or e.get("dest_fund") or code_to_name.get(dst_code) or dst_code or "Dest").strip()
            key = (person.lower(), src_code or src_name, dst_code or dst_name, bucket)
            if key not in aggregated:
                aggregated[key] = {
                    "Person": person,
                    "Source Fund": src_name,
                    "Dest Fund": dst_name,
                    "Bucket": bucket,
                    "Frequency": freq,
                    "Current STP ₹/mo": 0.0,
                }
            aggregated[key]["Current STP ₹/mo"] += amt

    if not aggregated:
        return adjustments

    baseline = [
        {
            "Person": agg["Person"],
            "Source Fund": agg["Source Fund"],
            "Dest Fund": agg["Dest Fund"],
            "Bucket": agg["Bucket"],
            "Frequency": agg["Frequency"],
            "Current STP ₹/mo": float(agg["Current STP ₹/mo"]),
            "Recommended STP ₹/mo": float(agg["Current STP ₹/mo"]),
            "Recommended STP ₹/yr": float(agg["Current STP ₹/mo"]) * 12.0,
            "Change STP ₹/mo": 0.0,
            "Change STP ₹/yr": 0.0,
            "Reason": "Keep STP active.",
        }
        for agg in aggregated.values()
    ]
    baseline = _rebalance_stp_rows_keep_active(
        baseline, bucket_budgets_monthly=None, min_keep_ratio=1.0
    )

    code_to_mv: dict[str, float] = {}
    name_to_mv: dict[str, float] = {}
    total_portfolio_mv = 0.0
    for r_row in rows or []:
        mv_val = max(
            0.0,
            float(
                r_row.get("market_value")
                or r_row.get("current_value")
                or r_row.get("value")
                or 0.0
            ),
        )
        total_portfolio_mv += mv_val
        code_k = str(r_row.get("scheme_code") or "").strip().upper()
        name_k = str(r_row.get("scheme_name") or "").strip().lower()
        if code_k:
            code_to_mv[code_k] = code_to_mv.get(code_k, 0.0) + mv_val
        if name_k:
            name_to_mv[name_k] = name_to_mv.get(name_k, 0.0) + mv_val

    def _fund_conc_share(agg_row: dict) -> float:
        denom = max(1.0, total_portfolio_mv)
        dst_code = str(agg_row.get("_dest_code") or "").strip().upper()
        if dst_code and dst_code in code_to_mv:
            return code_to_mv[dst_code] / denom
        dst_name = str(agg_row.get("Dest Fund") or "").strip().lower()
        return name_to_mv.get(dst_name, 0.0) / denom

    agg_items = list(aggregated.items())
    bucket_indices: dict[str, list[int]] = {}
    for idx, (_key, agg_row) in enumerate(agg_items):
        bucket_indices.setdefault(agg_row["Bucket"], []).append(idx)

    planned_rec: dict[int, float] = {
        idx: float(agg_row["Current STP ₹/mo"]) for idx, (_key, agg_row) in enumerate(agg_items)
    }
    planned_reason: dict[int, str] = {}
    alpha_conc = 1.5

    for bucket, idxs in bucket_indices.items():
        r = _as_range(target_ranges.get(bucket, 0.0))
        pp = float(projected_exp_pct.get(bucket, 0.0))
        n_rows = max(1, len(idxs))
        if pp > r["max"] + 0.5:
            excess_value = ((pp - r["max"]) / 100.0) * proj_total
            remaining_trim = excess_value / 12.0
            active = list(idxs)
            while remaining_trim > 1e-6 and active:
                weights = []
                for idx in active:
                    curr_i = planned_rec[idx]
                    if curr_i <= 0:
                        weights.append(0.0)
                        continue
                    conc_i = _fund_conc_share(agg_items[idx][1])
                    weights.append(curr_i * (1.0 + alpha_conc * conc_i))
                w_sum = sum(weights)
                if w_sum <= 0:
                    break
                progressed = False
                next_active = []
                for idx, w in zip(active, weights):
                    curr_i = planned_rec[idx]
                    if curr_i <= 0 or w <= 0:
                        continue
                    trim_i = min(curr_i, remaining_trim * (w / w_sum))
                    if trim_i > 0:
                        planned_rec[idx] = curr_i - trim_i
                        remaining_trim -= trim_i
                        progressed = True
                    if planned_rec[idx] > 1e-6:
                        next_active.append(idx)
                if not progressed:
                    break
                active = next_active
            for idx in idxs:
                curr_i = float(agg_items[idx][1]["Current STP ₹/mo"])
                trim_done = max(0.0, curr_i - planned_rec[idx])
                conc_pct = _fund_conc_share(agg_items[idx][1]) * 100.0
                planned_reason[idx] = (
                    f"Projected {pp:.1f}% above max {r['max']:.1f}% — "
                    f"trim ₹{trim_done:,.0f}/mo (weighted by STP & {conc_pct:.1f}% portfolio share)."
                )
        elif pp < r["min"] - 0.5:
            shortfall_value = ((r["min"] - pp) / 100.0) * proj_total
            add_pool = shortfall_value / 12.0
            conc_shares = {idx: _fund_conc_share(agg_items[idx][1]) for idx in idxs}
            # Favor lower-concentration funds slightly while scaling with existing STP capacity.
            inv_weights = {
                idx: max(1.0, float(agg_items[idx][1]["Current STP ₹/mo"]))
                / (1.0 + 0.5 * conc_shares[idx])
                for idx in idxs
            }
            w_sum = sum(inv_weights.values()) or float(n_rows)
            for idx in idxs:
                add_i = add_pool * (inv_weights[idx] / w_sum)
                planned_rec[idx] = float(agg_items[idx][1]["Current STP ₹/mo"]) + add_i
                conc_pct = conc_shares[idx] * 100.0
                planned_reason[idx] = (
                    f"Projected {pp:.1f}% below min {r['min']:.1f}% — "
                    f"add ₹{add_i:,.0f}/mo (weighted by STP & {conc_pct:.1f}% portfolio share)."
                )

    for idx, (_key, agg) in enumerate(agg_items):
        if idx not in planned_reason:
            _b = agg.get("Bucket", "")
            _rng = _as_range(target_ranges.get(_b, 0.0))
            _pp = float(projected_exp_pct.get(_b, 0.0))
            planned_reason[idx] = (
                f"Projected {_pp:.1f}% within target {_rng['min']:.1f}–{_rng['max']:.1f}% — keep current STP."
            )
            planned_rec[idx] = float(agg["Current STP ₹/mo"])
        base = baseline[idx] if idx < len(baseline) else agg
        curr = float(agg["Current STP ₹/mo"])
        rec = planned_rec.get(idx, curr)
        change_m = rec - curr
        adjustments.append(
            {
                "Person": base["Person"],
                "Source Fund": base["Source Fund"],
                "Dest Fund": base["Dest Fund"],
                "Bucket": agg["Bucket"],
                "Frequency": base["Frequency"],
                "Current STP ₹/mo": round(curr, 0),
                "Recommended STP ₹/mo": round(rec, 0),
                "Recommended STP ₹/yr": round(rec * 12, 0),
                "Change STP ₹/mo": round(change_m, 0),
                "Change STP ₹/yr": round(change_m * 12, 0),
                "Reason": planned_reason[idx],
            }
        )

    # Surface new STP recommendations only for underweight Equity / Hybrid buckets
    # (Debt & Arbitrage stays in lumpsum / Step 3).
    covered_buckets = {row["Bucket"] for row in adjustments}
    stp_eligible_buckets = [
        b for b in EXPOSURE_BUCKETS
        if "debt" not in b.lower() and "arbitrage" not in b.lower()
    ]
    for b in stp_eligible_buckets:
        if b in covered_buckets:
            continue
        rng = _as_range(target_ranges.get(b, 0.0))
        pp = float(projected_exp_pct.get(b, 0.0))
        if pp >= rng["min"] - 0.5:
            continue
        shortfall_value = ((rng["min"] - pp) / 100.0) * proj_total
        add_mo = shortfall_value / 12.0
        if add_mo <= 0:
            continue
        candidates = active_by_bucket.get(b, [])
        if candidates:
            target = min(
                candidates,
                key=lambda s: (
                    0 if ("hybrid" in str(s.get("scheme_name") or "").lower() or "balanced" in str(s.get("scheme_name") or "").lower()) else 1,
                    float(s.get("market_value") or 0.0),
                    str(s.get("scheme_name") or s.get("scheme_code") or ""),
                ),
            )
            dest_name = str(target.get("scheme_name") or target.get("scheme_code") or b)
        elif b == "Gold":
            # No actual Gold fund exists yet — use placeholder destination
            dest_name = "Gold Fund"
        else:
            dest_name = "Manual review — select equity/hybrid fund"
        adjustments.append(
            {
                "Person": "—",
                "Source Fund": "New STP / cash surplus",
                "Dest Fund": dest_name,
                "Bucket": b,
                "Frequency": "Monthly",
                "Current STP ₹/mo": 0.0,
                "Recommended STP ₹/mo": round(add_mo, 0),
                "Recommended STP ₹/yr": round(add_mo * 12, 0),
                "Change STP ₹/mo": round(add_mo, 0),
                "Change STP ₹/yr": round(add_mo * 12, 0),
                "Reason": f"Projected {pp:.1f}% below min {rng['min']:.1f}% — start STP into equity/hybrid.",
            }
        )

    # --- 25% cap on Gold STP: Gold STP must not exceed 25% of total STP amount ---
    gold_idx = None
    total_stp_mo = 0.0
    for idx, row in enumerate(adjustments):
        total_stp_mo += float(row.get("Recommended STP ₹/mo", 0.0) or 0.0)
        if row.get("Bucket") == "Gold":
            gold_idx = idx
    if gold_idx is not None and total_stp_mo > 0:
        gold_rec = adjustments[gold_idx]
        gold_mo = float(gold_rec.get("Recommended STP ₹/mo", 0.0) or 0.0)
        gold_cap = 0.25 * total_stp_mo
        if gold_mo > gold_cap + 1.0:
            excess = gold_mo - gold_cap
            adjustments[gold_idx]["Recommended STP ₹/mo"] = round(gold_cap, 0)
            adjustments[gold_idx]["Recommended STP ₹/yr"] = round(gold_cap * 12, 0)
            adjustments[gold_idx]["Change STP ₹/mo"] = round(
                gold_cap - float(gold_rec.get("Current STP ₹/mo", 0.0) or 0.0), 0
            )
            adjustments[gold_idx]["Change STP ₹/yr"] = round(
                (gold_cap - float(gold_rec.get("Current STP ₹/mo", 0.0) or 0.0)) * 12, 0
            )
            adjustments[gold_idx]["Reason"] = (
                f"{adjustments[gold_idx]['Reason']} "
                f"Capped Gold STP at 25% of total STP (₹{gold_cap:,.0f}/mo)."
            )
            # Re-distribute excess to other underweight equity buckets pro-rata
            other_underweight = [
                idx for idx, row in enumerate(adjustments)
                if idx != gold_idx
                and row.get("Bucket") in ("Large Cap", "Mid Cap", "Small Cap", "International")
                and "below min" in str(row.get("Reason", ""))
            ]
            if other_underweight and excess > 0:
                total_other_change = sum(
                    float(adjustments[i].get("Change STP ₹/mo", 0.0) or 0.0) for i in other_underweight
                )
                if total_other_change > 0:
                    for i in other_underweight:
                        share = float(adjustments[i].get("Change STP ₹/mo", 0.0) or 0.0) / total_other_change
                        add_i = excess * share
                        adjustments[i]["Recommended STP ₹/mo"] = round(
                            float(adjustments[i].get("Recommended STP ₹/mo", 0.0) or 0.0) + add_i, 0
                        )
                        adjustments[i]["Recommended STP ₹/yr"] = round(
                            float(adjustments[i].get("Recommended STP ₹/mo", 0.0) or 0.0) * 12, 0
                        )
                        adjustments[i]["Change STP ₹/mo"] = round(
                            float(adjustments[i].get("Recommended STP ₹/mo", 0.0) or 0.0)
                            - float(adjustments[i].get("Current STP ₹/mo", 0.0) or 0.0), 0
                        )
                        adjustments[i]["Change STP ₹/yr"] = round(
                            float(adjustments[i].get("Change STP ₹/mo", 0.0) or 0.0) * 12, 0
                        )
                        adjustments[i]["Reason"] = (
                            f"{adjustments[i]['Reason']} "
                            f"+₹{add_i:,.0f}/mo re-distributed from Gold cap."
                        )

    return adjustments

def _build_tax_aware_rebalance_plan(
    rows: list[dict],
    actual_exp_mv: dict[str, float],
    target_exp_pct: dict[str, float | RangeDict],
    total_mf: float,
    ltcg_exempt_limit: float = 1_00_000.0,
    projected_exp_mv: dict[str, float] | None = None,
    sip_stp_flow: dict[str, float] | None = None,
    stp_flow_by_bucket: dict[str, float] | None = None,
    ctx: AppContext | None = None,
    mf_txs: list[dict] | None = None,
    end_date: date | None = None,
    use_projected: bool = True,
) -> tuple[list[dict], dict[str, float], list[dict]]:
    """Compute a buy-biased, LTCG-capped (₹1L) rebalancing plan across EXPOSURE_BUCKETS.

    Engine 1 — Immediate Tax Harvesting (current drift only) when ``use_projected`` is
    ``False`` (default): drift and actions are computed against ``actual_exp_mv`` only;
    ``projected_exp_mv`` and STP flows are ignored.  Overweight buckets sell only up to
    the amount whose proportional unrealized gain stays within ``ltcg_exempt_limit``
    (₹1L); underweight buckets are topped up via harvested proceeds + fresh capital.

    When ``use_projected`` is ``True`` and ``projected_exp_mv`` is supplied, drift and
    targets are computed against the projected 12-month position (current + SIP/STP flows).

    When ``ctx``, ``mf_txs`` and ``end_date`` are supplied, also returns fund-level
    ``harvest_rows`` naming specific schemes/lots to redeem within the LTCG exemption.

    Accepts both flat floats and {min, max} range dicts in ``target_exp_pct`` — ranges
    are collapsed to their midpoint for rebalancing math.
    """
    bucket_mv_sum = {b: 0.0 for b in EXPOSURE_BUCKETS}
    bucket_gain_sum = {b: 0.0 for b in EXPOSURE_BUCKETS}
    for r in rows or []:
        mv = float(r.get("market_value") or 0.0)
        if mv <= 0:
            continue
        cost = float(r.get("cost") or 0.0)
        gain = max(0.0, float(r.get("unrealized") if r.get("unrealized") is not None else (mv - cost)))
        b = r.get("bucket")
        if b in ("Large Cap", "Mid Cap", "Small Cap", "International"):
            bucket_mv_sum[b] += mv
            bucket_gain_sum[b] += gain
        elif b in ("Debt", "Arbitrage"):
            bucket_mv_sum["Debt & Arbitrage"] += mv
            bucket_gain_sum["Debt & Arbitrage"] += gain
        elif b == "Hybrid":
            bucket_mv_sum["Large Cap"] += mv * 0.65
            bucket_gain_sum["Large Cap"] += gain * 0.65
            bucket_mv_sum["Debt & Arbitrage"] += mv * 0.35
            bucket_gain_sum["Debt & Arbitrage"] += gain * 0.35
        elif b == "Gold":
            bucket_mv_sum["Gold"] += mv
            bucket_gain_sum["Gold"] += gain

    sells_by_bucket = {b: 0.0 for b in EXPOSURE_BUCKETS}
    drifts = {}
    target_mvs = {}

    # Forward-looking basis: 12-month projected position (current + SIP/STP flows)
    # when ``use_projected`` is True and a projection is supplied; otherwise current
    # actuals only (Engine 1: immediate tax harvesting ignores projected/STP flows).
    if use_projected and projected_exp_mv is not None:
        plan_basis = projected_exp_mv
        proj_total = sum(float(v) for v in projected_exp_mv.values())
        proj_pct = {
            b: round(float(projected_exp_mv.get(b, 0.0)) / proj_total * 100.0, 1)
            if proj_total > 0 else 0.0
            for b in EXPOSURE_BUCKETS
        }
    else:
        plan_basis = actual_exp_mv
        proj_total = 0.0
        proj_pct = {b: 0.0 for b in EXPOSURE_BUCKETS}

    for b in EXPOSURE_BUCKETS:
        act = float(plan_basis.get(b, 0.0))
        tgt_pct = _range_midpoint(target_exp_pct.get(b, 0.0))
        # When a projection is supplied AND use_projected is True, target values
        # scale with the projected portfolio so a % range stays meaningful as
        # SIPs/STPs grow the corpus.  Engine 1 (use_projected=False) scales to
        # total_mf using current actuals only.
        tgt_base = proj_total if (use_projected and projected_exp_mv is not None) else float(total_mf)
        tgt = tgt_base * tgt_pct / 100.0
        target_mvs[b] = tgt
        drifts[b] = tgt - act

    # Sell from the most overweight bucket first so allocation drift is
    # corrected before tax efficiency is considered.  Within the LTCG cap,
    # the bucket that needs the most selling (Small Cap with a 40L drift)
    # gets priority over a less-overweight bucket (Large Cap) even if the
    # latter has a lower gain ratio.
    overweight_buckets = sorted(
        [b for b in EXPOSURE_BUCKETS if drifts[b] < -1.0],
        key=lambda k: drifts[k],
    )
    # No bucket-level LTCG capping — sell targets are full drift amounts;
    # actual LTCG-capped redemption is decided at fund level below.
    for b in overweight_buckets:
        sells_by_bucket[b] = round(abs(drifts[b]), 0)

    total_harvested = sum(sells_by_bucket.values())
    underweight_buckets = [b for b in EXPOSURE_BUCKETS if drifts[b] > 1.0]
    total_underweight = sum(drifts[b] for b in underweight_buckets)

    table_rows = []
    for b in EXPOSURE_BUCKETS:
        act = float(plan_basis.get(b, 0.0))  # projected 12-mo position when supplied
        tgt = target_mvs[b]
        drift = drifts[b]

        # If the projected position already sits inside the target range,
        # skip ALL rebalancing trades for this bucket (no sells, no buys).
        _in_range = False
        if use_projected and projected_exp_mv is not None:
            _r = _as_range(target_exp_pct.get(b, 0.0))
            _pp = proj_pct[b]
            _in_range = _r["min"] - 0.5 <= _pp <= _r["max"] + 0.5

        if _in_range:
            sell_amt = 0.0
            buy_harvest = 0.0
            fresh_buy = 0.0
            action = "Within Range (No Trade)"
        elif drift < -1.0:
            sell_amt = sells_by_bucket[b]
            buy_harvest = 0.0
            fresh_buy = 0.0
            action = "Sell (Within ₹1L LTCG)"
        elif drift > 1.0:
            share = (drift / total_underweight) if total_underweight > 0 else 0.0
            buy_harvest = min(drift, total_harvested * share)
            fresh_buy = max(0.0, drift - buy_harvest)
            sell_amt = 0.0
            action = "Buy (Harvest + Fresh SIP/Lumpsum)" if buy_harvest > 0 else "Buy via Fresh Capital / SIP"
        else:
            sell_amt = 0.0
            buy_harvest = 0.0
            fresh_buy = 0.0
            action = "On Target (Hold)"

        table_rows.append({
            "Exposure Bucket": b,
            "Actual ₹ (Today)": round(float(actual_exp_mv.get(b, 0.0)), 0),
            "Plan Basis ₹": round(act, 0),
            "Target ₹": round(tgt, 0),
            "Drift ₹ (vs Target)": round(drift, 0),
            "Action": action,
            "Monthly STP ₹": round(float((stp_flow_by_bucket or {}).get(b, 0.0)), 0),
            "Yearly STP ₹": round(float((stp_flow_by_bucket or {}).get(b, 0.0)) * 12, 0),
        })

    summary = {
        "total_tax_free_sell": round(total_harvested, 0),
        "total_fresh_buy": 0.0,
        "ltcg_limit": ltcg_exempt_limit,
    }

    # ---- Fund-level harvesting: specific schemes/lots to redeem within LTCG cap ----
    harvest_rows: list[dict] = []
    if ctx is not None and mf_txs is not None and end_date is not None:
        try:
            all_lots = _lot_tax_rows(ctx, rows, mf_txs, end_date) or []
        except Exception:  # noqa: BLE001
            all_lots = []
        # Overweight equity buckets eligible for tax-free LTCG harvest
        equity_overweight = {
            b for b in EXPOSURE_BUCKETS
            if b in ("Large Cap", "Mid Cap", "Small Cap", "International")
            and drifts.get(b, 0.0) < -1.0
        }
        if equity_overweight:
            def _norm_lot_bucket(val: str | None) -> str:
                s = (val or "").strip()
                if s in EXPOSURE_BUCKETS:
                    return s
                if s in ("Debt", "Arbitrage"):
                    return "Debt & Arbitrage"
                return s

            candidates = []
            for l in all_lots:
                b_lot = _norm_lot_bucket(l.get("bucket"))
                if b_lot not in equity_overweight:
                    continue
                tc = str(l.get("tax_category") or "")
                is_ltcg = tc.startswith("Equity LTCG") or ("LTCG" in tc and "STCG" not in tc)
                if not is_ltcg:
                    continue
                if float(l.get("gain_if_redeemed") or 0) <= 0:
                    continue
                lot_copy = dict(l)
                lot_copy["bucket"] = b_lot
                candidates.append(lot_copy)
            # FIFO: earliest purchased lots are deemed sold first per Indian tax rules
            candidates.sort(key=lambda l: l.get("lot_date") or "")
            # Process buckets in drift order — most overweight bucket gets first
            # dibs on the LTCG exemption pool. Within each bucket, lots are sold
            # FIFO (earliest purchased first) per Indian tax rules.
            remaining_ltcg_total = float(ltcg_exempt_limit)
            sell_target = {b: float(sells_by_bucket.get(b, 0.0)) for b in equity_overweight}
            sorted_overweight = sorted(equity_overweight, key=lambda b: drifts.get(b, 0.0))
            # Aggregate by scheme so each fund appears once with total one-time harvest
            harvest_agg: dict[str, dict] = {}
            # DEBUG: Print all candidates in FIFO order per bucket
            print(f"\n{'='*70}")
            print(f"FIFO HARVEST DEBUG - person_scope={person_scope}")
            print(f"{'='*70}")
            print(f"LTCG exempt limit: ₹{ltcg_exempt_limit:,.0f}")
            print(f"sell_target: { {k: round(v,2) for k,v in sell_target.items()} }")
            print(f"sorted_overweight: {sorted_overweight}")
            print(f"\n{'Bucket':<15} {'Scheme':<40} {'Lot Date':<12} {'Units':>10} {'NAV':>8} {'GPU':>8} {'Gain':>12}")
            print(f"{'-'*15} {'-'*40} {'-'*12} {'-'*10} {'-'*8} {'-'*8} {'-'*12}")
            for b in sorted_overweight:
                bucket_candidates = [l for l in candidates if l["bucket"] == b]
                bucket_candidates.sort(key=lambda l: l.get("lot_date") or "")
                for lot in bucket_candidates[:15]:
                    ld = lot.get("lot_date") or ""
                    print(f"{b:<15} {str(lot.get('scheme_name',''))[:38]:<40} {str(ld)[:12]:<12} {float(lot.get('units',0)):>10,.2f} {float(lot.get('nav',0)):>8.2f} {float(lot.get('gain_per_unit',0)):>8.2f} {float(lot.get('gain_if_redeemed',0)):>12,.0f}")
                if len(bucket_candidates) > 15:
                    print(f"{b:<15} ... and {len(bucket_candidates) - 15} more lots")
            print(f"{'='*70}\n")
            for b in sorted_overweight:
                if remaining_ltcg_total <= 0:
                    break
                bucket_candidates = [l for l in candidates if l["bucket"] == b]
                bucket_candidates.sort(key=lambda l: l.get("lot_date") or "")
                bucket_sell_target = sell_target.get(b, 0.0)
                for lot in bucket_candidates:
                    if bucket_sell_target <= 0 or remaining_ltcg_total <= 0:
                        break
                    nav = float(lot.get("nav") or 0)
                    units = float(lot.get("units") or 0)
                    gpu = float(lot.get("gain_per_unit") or 0)
                    if nav <= 0 or units <= 0:
                        continue
                    target_amt = bucket_sell_target
                    lot_proceeds = units * nav
                    lot_gain = units * gpu
                    if lot_proceeds <= target_amt and lot_gain <= remaining_ltcg_total:
                        redeem_units = units
                    else:
                        units_by_ltcg = remaining_ltcg_total / gpu if gpu > 0 else 0.0
                        units_by_target = target_amt / nav if nav > 0 else 0.0
                        redeem_units = min(units_by_ltcg, units_by_target, units)
                    if redeem_units <= 0:
                        continue
                    proceeds = redeem_units * nav
                    gain = redeem_units * gpu
                    print(
                        f"[FIFO-SELL] bucket={b} scheme={scheme} lot_date={lot.get('lot_date')} "
                        f"nav={nav:.2f} units_redeem={redeem_units:.4f} proceeds={proceeds:.0f} "
                        f"gain={gain:.0f} remaining_ltcg={remaining_ltcg_total-gain:.0f}"
                    )
                    bucket_sell_target -= proceeds
                    remaining_ltcg_total -= gain
                    scheme = lot.get("scheme_name") or lot.get("scheme_code")
                    if scheme not in harvest_agg:
                        harvest_agg[scheme] = {
                            "Scheme": scheme,
                            "Bucket": b,
                            "Units to redeem": 0.0,
                            "NAV ₹": round(nav, 2),
                            "Proceeds ₹": 0.0,
                            "Gain ₹": 0.0,
                            "Tax ₹ (within exemption)": 0.0,
                        }
                    h = harvest_agg[scheme]
                    h["Units to redeem"] = round(h["Units to redeem"] + redeem_units, 4)
                    h["Proceeds ₹"] = round(h["Proceeds ₹"] + proceeds, 0)
                    h["Gain ₹"] = round(h["Gain ₹"] + gain, 0)
            harvest_rows = list(harvest_agg.values())

    # Fallback: if lot-level harvesting returned empty (e.g., exception or unmapped lots)
    # but bucket-level sells are non-zero, build bucket-level harvest rows so the
    # Same-Person Redeploy Plan still pairs sells with underweight buy funds.
    if not harvest_rows and any(float(v or 0) > 0 for v in sells_by_bucket.values()):
        for b_sell, amt_sell in sells_by_bucket.items():
            amt_val = float(amt_sell or 0.0)
            if amt_val <= 0:
                continue
            src_row = next(
                (
                    r for r in rows
                    if (r.get("bucket") or r.get("Bucket") or "") == b_sell
                    and float(r.get("market_value") or r.get("Market Value") or 0) > 0
                ),
                None,
            )
            scheme_name = (
                (src_row or {}).get("scheme_name")
                or (src_row or {}).get("Scheme")
                or f"{b_sell} (bucket harvest)"
            )
            harvest_rows.append({
                "Scheme": scheme_name,
                "Bucket": b_sell,
                "Units to redeem": 0.0,
                "NAV ₹": 0.0,
                "Proceeds ₹": round(amt_val, 0),
                "Gain ₹": 0.0,
                "Tax ₹ (within exemption)": 0.0,
                "Note": "Bucket-level harvest (lot-level match empty)",
            })

    # ---- Same-person redeploy / execution plan ----
    person_name = getattr(getattr(ctx, "filters", None), "person_name", None) or ""
    redeploy_rows = _build_same_person_redeploy_plan(
        harvest_rows, rows, actual_exp_mv, target_exp_pct, total_mf, person_name, mf_txs=mf_txs
    )

    # Aggregate Deploy ₹ by buy exposure bucket → buy_harvest per bucket
    buy_harvest_by_bucket = {b: 0.0 for b in EXPOSURE_BUCKETS}
    for r in redeploy_rows:
        buy_bucket = r.get("Buy Bucket")
        deploy = float(r.get("Deploy ₹") or 0)
        if buy_bucket in buy_harvest_by_bucket:
            buy_harvest_by_bucket[buy_bucket] += deploy

    table_rows = []
    for b in EXPOSURE_BUCKETS:
        act = float(plan_basis.get(b, 0.0))  # projected 12-mo position when supplied
        tgt = target_mvs[b]
        drift = drifts[b]

        # If the projected position already sits inside the target range,
        # skip ALL rebalancing trades for this bucket (no sells, no buys).
        _in_range = False
        if use_projected and projected_exp_mv is not None:
            _r = _as_range(target_exp_pct.get(b, 0.0))
            _pp = proj_pct[b]
            _in_range = _r["min"] - 0.5 <= _pp <= _r["max"] + 0.5

        if _in_range:
            sell_amt = 0.0
            buy_harvest = 0.0
            fresh_buy = 0.0
            action = "Within Range (No Trade)"
        elif drift < -1.0:
            sell_amt = sells_by_bucket[b]
            held_amt = max(0.0, abs(drift) - sell_amt)
            if sell_amt <= 0:
                # No eligible tax-free / harvestable lots in this overweight bucket.
                action = "Hold (No Tax-Free Lot)"
            elif held_amt < 1.0:
                action = "Sell (Within ₹1L LTCG)"
            else:
                action = "Partial Sell + Hold Excess (Tax Cap)"
            buy_harvest = 0.0
            fresh_buy = 0.0
        elif drift > 1.0:
            buy_harvest = buy_harvest_by_bucket.get(b, 0.0)
            fresh_buy = max(0.0, drift - buy_harvest)
            sell_amt = 0.0
            action = "Buy (Harvest + Fresh SIP/Lumpsum)" if buy_harvest > 0 else "Buy via Fresh Capital / SIP"
        else:
            sell_amt = 0.0
            buy_harvest = 0.0
            fresh_buy = 0.0
            action = "On Target (Hold)"

        table_rows.append({
            "Exposure Bucket": b,
            "Actual ₹ (Today)": round(float(actual_exp_mv.get(b, 0.0)), 0),
            "Plan Basis ₹": round(act, 0),
            "Target ₹": round(tgt, 0),
            "Drift ₹ (vs Target)": round(drift, 0),
            "Action": action,
        })

    summary = {
        "total_tax_free_sell": round(total_harvested, 0),
        "total_est_ltcg": round(
            sum(float(r.get("Gain ₹") or 0) for r in harvest_rows) if harvest_rows else 0.0,
            0,
        ),
        "total_fresh_buy": 0.0,
        "ltcg_limit": ltcg_exempt_limit,
    }

    return table_rows, summary, harvest_rows


def _build_same_person_redeploy_plan(
    harvest_rows: list[dict],
    rows: list[dict],
    actual_exp_mv: dict[str, float],
    target_exp_pct: dict[str, float | RangeDict],
    total_mf: float,
    person_name: str,
    mf_txs: list[dict] | None = None,
) -> list[dict]:
    """Build a same-person redeploy / execution plan.

    Pairs each sell (from harvest_rows) with a buy target in an underweight bucket
    held by the same person.  If no eligible underweight target fund exists for a
    person, shows ``"Hold cash / manual review"`` as the Buy Scheme.
    """
    person = person_name or "—"
    if not harvest_rows:
        return []

    target_mvs = {}
    drifts = {}
    for b in EXPOSURE_BUCKETS:
        tgt_pct = _range_midpoint(target_exp_pct.get(b, 0.0))
        target_mvs[b] = total_mf * tgt_pct / 100.0
        drifts[b] = target_mvs[b] - float(actual_exp_mv.get(b, 0.0))

    underweight_buckets = [b for b in EXPOSURE_BUCKETS if drifts[b] > 1.0]

    def _to_exposure(b7: str) -> str:
        if b7 in ("Debt", "Arbitrage"):
            return "Debt & Arbitrage"
        if b7 == "Hybrid":
            return "Large Cap"
        return b7

    def _row_person(rec: dict) -> str:
        for k in ("person_name", "person", "Person", "owner", "holder"):
            val = str(rec.get(k) or "").strip()
            if val and val != "—":
                return val
        return person

    scheme_to_person: dict[str, str] = {}
    for tx in mf_txs or []:
        tp = str(tx.get("person_name") or tx.get("person") or "").strip()
        if not tp or tp == "—":
            continue
        for k in ("scheme_code", "scheme_name", "amfi_code"):
            val = str(tx.get(k) or "").strip()
            if val:
                scheme_to_person.setdefault(val, tp)

    # Index: (person, exposure bucket) -> active schemes held by that person.
    bucket_to_schemes: dict[tuple[str, str], list[dict]] = {}
    for r in rows or []:
        s_name = str(r.get("scheme_name") or r.get("Scheme") or "").strip()
        s_code = str(r.get("scheme_code") or "").strip()
        p = _row_person(r)
        if p == "—":
            p = scheme_to_person.get(s_code) or scheme_to_person.get(s_name) or "—"
        if p != "—":
            if s_name:
                scheme_to_person[s_name] = p
            if s_code:
                scheme_to_person[s_code] = p

        mv = float(r.get("market_value") or 0.0)
        units = float(r.get("units") or 0.0) if "units" in r else None
        if mv <= 0.0 or (units is not None and units <= 0.0):
            continue
        b7 = r.get("bucket") or ""
        eb = _to_exposure(b7)
        if eb in EXPOSURE_BUCKETS:
            bucket_to_schemes.setdefault((p, eb), []).append(r)

    remaining_drift = {b: drifts[b] for b in underweight_buckets}

    deploy_plan: list[dict] = []
    for sell in harvest_rows:
        proceeds = float(sell.get("Proceeds ₹") or 0)
        units = float(sell.get("Units to redeem") or 0)
        nav = float(sell.get("NAV ₹") or 0)
        gain = float(sell.get("Gain ₹") or 0)
        tax = float(sell.get("Tax ₹ (within exemption)") or 0)
        sell_scheme = str(sell.get("Scheme", ""))
        sell_bucket_7 = str(sell.get("Bucket", ""))
        sell_person = _row_person(sell)
        if sell_person == "—" and sell_scheme in scheme_to_person:
            sell_person = scheme_to_person[sell_scheme]

        if proceeds <= 0:
            deploy_plan.append({
                "Person": sell_person,
                "Sell Scheme": sell_scheme,
                "Sell Bucket": sell_bucket_7,
                "Units to redeem": round(units, 4),
                "NAV ₹": round(nav, 2),
                "Proceeds ₹": round(proceeds, 0),
                "Gain ₹": round(gain, 0),
                "Tax ₹ (within exemption)": round(tax, 0),
                "Buy Scheme": "Hold cash / manual review",
                "Buy Bucket": "",
                "Deploy ₹": 0.0,
            })
            continue

        deployed = 0.0
        buy_scheme = "Hold cash / manual review"
        buy_bucket = ""

        for ub in underweight_buckets:
            if remaining_drift.get(ub, 0) <= 0:
                continue
            schemes = bucket_to_schemes.get((sell_person, ub), [])
            if not schemes:
                if ub == "Gold":
                    # No actual Gold fund held — suggest placeholder target
                    deploy_amt = min(proceeds - deployed, remaining_drift[ub])
                    if deploy_amt > 0:
                        buy_scheme = "Gold Fund (placeholder)"
                        buy_bucket = "Gold"
                        remaining_drift[ub] -= deploy_amt
                        deployed += deploy_amt
                        # Continue to other underweight buckets instead of breaking,
                        # so sale proceeds can also fund real equity/debt funds.
                        continue
                continue

            def _concentration_key(s: dict) -> tuple[int, float, str]:
                name = str(s.get("scheme_name") or s.get("scheme_code") or "")
                low = name.lower()
                is_hybrid = 1 if ("hybrid" in low or "balanced" in low) else 0
                mv = float(s.get("market_value") or 0)
                return (is_hybrid, mv, name)

            target = min(schemes, key=_concentration_key)
            deploy_amt = min(proceeds - deployed, remaining_drift[ub])
            if deploy_amt > 0:
                buy_scheme = str(target.get("scheme_name", target.get("scheme_code", "")))
                buy_bucket = ub
                remaining_drift[ub] -= deploy_amt
                deployed += deploy_amt
                break

        deploy_plan.append({
            "Person": sell_person,
            "Sell Scheme": sell_scheme,
            "Sell Bucket": sell_bucket_7,
            "Units to redeem": round(units, 4),
            "NAV ₹": round(nav, 2),
            "Proceeds ₹": round(proceeds, 0),
            "Gain ₹": round(gain, 0),
            "Tax ₹ (within exemption)": round(tax, 0),
            "Buy Scheme": buy_scheme,
            "Buy Bucket": buy_bucket,
            "Deploy ₹": round(deployed, 0),
        })

    return deploy_plan


def _render_section2_ai_target(ctx: AppContext) -> None:
    """Section 2: Two-Tier Mutual Fund Look-Through Target Allocation & AI Review."""
    ui.section(
        "2 · 3-Stage Advisory Target Allocation (Mutual Funds)",
        "Step A: Set Equity vs. Debt & Arbitrage (100%). Step B: Split Equity across Caps & International (100%).",
    )

    _selected_persons = sorted(st.session_state.get("mf_selected_persons", []))
    if not _selected_persons:
        _selected_persons = ["Deepak", "Reema"]

    person_scope = _normalize_person_scope(st.session_state.get("mf_person_scope_name"))
    if not person_scope:
        _sorted_persons = sorted(_selected_persons)
        person_scope = _sorted_persons[0] if len(_sorted_persons) == 1 else " + ".join(_sorted_persons)
        person_scope = _normalize_person_scope(person_scope)

    # Build person name -> person_id map from people list for creating
    # person-scoped contexts when aggregating multi-person data.
    from app.mf_ui import _mf_cache_inputs

    _mdb_mtime, _mnav_cache_mtime, _msource_stamp = _mf_cache_inputs(
        "data/mf", ctx.xirr_db_path
    )

    # Target date for tax engine calls
    _target_date = getattr(ctx.filters, "end_date", None) or date.today()
    if not isinstance(_target_date, date):
        _target_date = date.fromisoformat(str(_target_date)[:10])

    _people = _load_mf_people(
        ctx.xirr_db_path,
        getattr(ctx.filters, "person_id", None),
        True,
        True,
        ctx.filters.end_date,
        _mdb_mtime,
        _mnav_cache_mtime,
        recalc_version=st.session_state.get("mf_recalc_version", 0),
    )
    _person_id_map = {name: pid for pid, name in _people}

    # For multi-person selection, aggregate rows from each person's scoped ctx
    # so that _scheme_rows loads only that person's data. Without this,
    # ctx.person_name is a joined name (e.g. "Deepak + Reema") that matches
    # no single person, causing _mf_folder to fall back to "data/mf" and load
    # ALL people's data.
    _multi_person = len(_selected_persons) > 1
    if _multi_person:
        _aggregated_rows = []
        _total_mf = 0.0
        _mf_txs = []
        for _person_name in _selected_persons:
            _person_id = _person_id_map.get(_person_name)
            if _person_id is not None:
                _person_ctx = _mf_profile_context(ctx, _person_id, _person_name)
                _person_rows, _, _, _, _person_total_mf, _person_mf_txs = _scheme_rows(_person_ctx)
                _aggregated_rows.extend(_person_rows)
                _total_mf += _person_total_mf
                _mf_txs.extend(_person_mf_txs)
        rows = _aggregated_rows
        total_mf = _total_mf
        mf_txs = _mf_txs
    else:
        rows, _nav, _gains, _total_cost, total_mf, mf_txs = _scheme_rows(ctx)
    if not rows:
        st.info("Add MF data to set a target allocation.")
        return

    # Compute actual exposure using the SAME pipeline as Section 1's
    # donut charts (_donut_fund_allocations → _weighted_bucket_allocations
    # → _set2_pie_series) so "Actual Within-Eq %" in the drift table matches
    # the donut Set 2 exactly.  Works for both single-person and multi-person.
    _eq_buckets = ["Large Cap", "Mid Cap", "Small Cap", "International"]
    lt = _compute_lookthrough_uncached(ctx, preloaded_rows=rows if _multi_person else None)
    _fund_recs = (lt or {}).get("funds") or []
    if _fund_recs:
        _donut_constituents = _load_donut_constituents(_fund_recs, rows)
        _donut_funds = _donut_fund_allocations(_fund_recs, rows, _donut_constituents)
        _weighted_mv = _weighted_bucket_allocations(_donut_funds, rows, "market_value")
        _set2 = _set2_pie_series(_weighted_mv)
        actual_eq_pct = float(_weighted_mv.get("Equity", 0.0))
        actual_gold_pct = float(_weighted_mv.get("Gold", 0.0))
        actual_debt_pct = round(100.0 - actual_eq_pct - actual_gold_pct, 1)
        actual_within_eq = {b: float(_set2.get(b, 0.0)) for b in _eq_buckets}
        actual_exp_pct = {}
        for b in EXPOSURE_BUCKETS:
            if b in _eq_buckets:
                actual_exp_pct[b] = round(actual_eq_pct * actual_within_eq[b] / 100.0, 2)
            elif b == "Gold":
                actual_exp_pct[b] = actual_gold_pct
            else:
                actual_exp_pct[b] = actual_debt_pct
        actual_exp_mv = {b: round(total_mf * actual_exp_pct[b] / 100.0, 2) for b in EXPOSURE_BUCKETS}
    else:
        actual_exp_mv, actual_exp_pct = _actual_lookthrough_exposure(rows, total_mf, lt)
        actual_eq_pct, actual_within_eq = _overall_to_two_tier(actual_exp_pct)
        actual_debt_pct = round(100.0 - actual_eq_pct, 1)

    # --- SIP / STPS: infer active systematic flows and project where they take
    # the portfolio in 12 months (flow-only, no market-return assumption). ---
    bucket_by_code = {
        str(r.get("scheme_code") or "").strip().upper(): r.get("bucket")
        for r in rows
        if r.get("scheme_code")
    }
    sip_entries, stp_entries = _active_stp_sip_entries(mf_txs, bucket_by_code)
    monthly_flow_by_bucket = _bucket_flow_from_sips_stps(sip_entries, stp_entries, bucket_by_code)
    projected_exp_mv = _project_position_1yr(actual_exp_mv, monthly_flow_by_bucket)
    _proj_total = sum(projected_exp_mv.values()) or 0.0
    projected_exp_pct = (
        {b: round(projected_exp_mv[b] / _proj_total * 100.0, 1) for b in EXPOSURE_BUCKETS}
        if _proj_total
        else {b: 0.0 for b in EXPOSURE_BUCKETS}
    )
    _sip_monthly = sum(float(e.get("amount") or 0.0) for e in (sip_entries or []))
    _stp_monthly = sum(float(e.get("amount") or 0.0) for e in (stp_entries or []))
    # Per-bucket monthly STP run-rate (destination-side bucket attribution)
    # for display in the Tax-Aware Rebalancing table (monthly × 12 = yearly).
    stp_flow_by_bucket = _stp_flow_by_bucket(stp_entries, bucket_by_code)
    _person_key_proj = str(getattr(ctx, "person_id", None) or "all").lower()
    _saved_stp_overrides = load_stp_monthly_overrides(_person_key_proj)
    if _saved_stp_overrides:
        _ov_flow = {b: 0.0 for b in EXPOSURE_BUCKETS}
        for (_src, _dst, _b), _amt in _saved_stp_overrides.items():
            if not _b:
                continue
            _eb = _bucket_to_exposure(_b)
            if _eb in _ov_flow:
                _ov_flow[_eb] += float(_amt)
                if _eb != "Debt & Arbitrage":
                    _ov_flow["Debt & Arbitrage"] -= float(_amt)
        stp_flow_by_bucket = _ov_flow
        _sip_only = _bucket_flow_from_sips_stps(sip_entries, [], bucket_by_code)
        monthly_flow_by_bucket = {
            b: round(float(_sip_only.get(b, 0.0)) + float(stp_flow_by_bucket.get(b, 0.0)), 2)
            for b in EXPOSURE_BUCKETS
        }
        projected_exp_mv = _project_position_1yr(actual_exp_mv, monthly_flow_by_bucket)
        _proj_sum = sum(projected_exp_mv.values())
        projected_exp_pct = (
            {b: (projected_exp_mv[b] / _proj_sum) * 100.0 for b in EXPOSURE_BUCKETS}
            if _proj_sum > 0 else {}
        )
        _stp_monthly = sum(max(0.0, v) for v in stp_flow_by_bucket.values())
    # Initialized here so they're available for the AI Review button even if
    # the Tax-Aware button hasn't been clicked yet.
    harvest_rows: list[dict] = []
    stp_adj: list[dict] = []

    cur_fund_bucket_mv = {b: 0.0 for b in BUCKETS}
    for r in rows:
        b = r.get("bucket")
        if b in cur_fund_bucket_mv:
            cur_fund_bucket_mv[b] += float(r.get("market_value") or 0.0)

    def _parse_saved(raw_plan: dict | None) -> tuple[dict[str, float | RangeDict] | None, str]:
        if not isinstance(raw_plan, dict):
            return None, ""
        ts = str(raw_plan.get("updated_at") or "")[:10]
        if "weights_json" in raw_plan:
            w_raw = raw_plan.get("weights_json")
            w_dict = json.loads(w_raw) if isinstance(w_raw, str) else (w_raw or {})
            return _migrate_to_exposure_buckets(w_dict), ts
        if any(k in raw_plan for k in list(EXPOSURE_BUCKETS) + list(BUCKETS)):
            return _migrate_to_exposure_buckets(raw_plan), ts
        return None, ts

    _loaded_state = st.session_state.get("sec2_overall_plan_loaded") or {}
    _saved_label = _loaded_state.get("label")
    saved_weights = None
    saved_updated_at = None
    _saved_ta_eq_range = None
    _saved_ta_within_eq_range = None
    # Only load a saved plan when explicitly applied via "Apply Saved Overall Plan".
    # On fresh page load, show current allocation (actual_exp_pct) instead.
    if _loaded_state:
        _saved_label = _loaded_state.get("label")
        saved_weights, saved_updated_at = _parse_saved(
            load_allocation_plan(person_scope, plan_label=_saved_label, nav_cache_mtime=_mnav_cache_mtime)
        )
        # Load full plan data from mf_saved_plan to recover original eq_range/within_eq_range
        _saved_plans = list_saved_plans(person_scope)
        for _sp in _saved_plans:
            if _sp.get("plan_label") == _saved_label:
                _sp_full = load_saved_plan(_sp["id"])
                if _sp_full:
                    _sp_ta = _sp_full.get("plan_data", {}).get("target_allocation", {}) or {}
                    _saved_ta_eq_range = _sp_ta.get("eq_range")
                    _saved_ta_within_eq_range = _sp_ta.get("within_eq_range")
                break
                break
    family_weights: dict[str, float] | None = None
    if person_scope != "All people":
        family_weights, _ = _parse_saved(
            load_allocation_plan("All people", plan_label=_saved_label, nav_cache_mtime=_mnav_cache_mtime)
        )

    # ===================================================================
    # STAGE 1: Two-Tier Existing Allocation Plan
    # ===================================================================
    st.markdown("##### Stage 1: Existing Allocation Plan (Two-Tier: Equity:Debt + Within-Equity = 100%)")
    eq_buckets = ["Large Cap", "Mid Cap", "Small Cap", "International"]
    if saved_weights:
        suffix = f" (updated {saved_updated_at})" if saved_updated_at else ""
        st.success(f"Loaded saved MF exposure plan for **{person_scope}**{suffix}.")
        # When a saved plan is loaded, use the exact target_allocation.eq_range
        # and within_eq_range from mf_saved_plan (saved at plan creation time).
        # Recomputing eq_range from bucket-level weights_json loses information:
        # multiple (eq_range, within_eq) combinations can produce the same bucket
        # ranges, so summing bucket mins/maxs (e.g. 65.1-82.4%) does NOT equal the
        # user-set equity range (e.g. 70-75%).
        if _saved_ta_eq_range and _saved_ta_within_eq_range:
            st.session_state["mf_eq_range"] = _saved_ta_eq_range
            st.session_state["mf_debt_range"] = {
                "min": round(100.0 - _saved_ta_eq_range["max"], 1),
                "max": round(100.0 - _saved_ta_eq_range["min"], 1),
            }
            st.session_state["mf_within_eq_range"] = _saved_ta_within_eq_range
            # Reconstruct base_overall from saved within-equity ranges so Stage 1
            # table shows correct values
            base_overall = {}
            for bk in EXPOSURE_BUCKETS:
                if bk in eq_buckets:
                    base_overall[bk] = _saved_ta_within_eq_range.get(bk, {"min": 0.0, "max": 0.0})
                elif bk == "Debt & Arbitrage":
                    base_overall[bk] = st.session_state["mf_debt_range"]
                elif bk == "Gold":
                    base_overall[bk] = st.session_state.get(
                        "mf_gold_range", {"min": 0.0, "max": 15.0}
                    )
        else:
            base_overall = {b: saved_weights.get(b, 0.0) for b in EXPOSURE_BUCKETS}
    else:
        # Only show "No saved plan" message for single person or "All people";
        # for combined multi-person selections, silently use actuals.
        _is_single_or_all = len(_selected_persons) == 1 or person_scope == "All people"
        if _is_single_or_all:
            st.info(f"No saved MF exposure plan for **{person_scope}** — pre-populated from Section 1 look-through actuals.")
        base_overall = {b: actual_exp_pct.get(b, 0.0) for b in EXPOSURE_BUCKETS}

    if person_scope != "All people" and family_weights:
        fam_eq, fam_within = _overall_to_two_tier(family_weights)
        fam_debt = round(100.0 - fam_eq, 1)
        st.caption(
            f"Overall Family (`All people`) policy: **{fam_eq:.1f}% Equity : {fam_debt:.1f}% Debt & Arbitrage** "
            f"| Within-Equity (100%): Large {fam_within['Large Cap']:.0f}%, Mid {fam_within['Mid Cap']:.0f}%, "
            f"Small {fam_within['Small Cap']:.0f}%, Intl {fam_within['International']:.0f}%."
        )

    base_eq_pct, base_within_eq = _overall_to_two_tier(base_overall)
    slug = re.sub(r"[^a-z0-9]+", "_", person_scope.lower()).strip("_") or "all"

    # --- Persist within-equity values in session state so they are captured
    # even when the user clicks "Use Existing Plan" without first committing
    # a number_input edit (Enter/Tab).  st.number_input only pushes its value
    # to session state on commit; syncing here makes the drift table reflect
    # live edits regardless of commit timing. ---
    def _sync_within_eq(bucket: str) -> None:
        key = f"mf_tier2_eq_{slug}_{bucket}"
        st.session_state["mf_within_eq"].setdefault(bucket, 0.0)
        st.session_state["mf_within_eq"][bucket] = float(st.session_state.get(key, 0.0))

    # Initialize range-based session state (backward-compat with flat mf_within_eq)
    # Detect person-selection change and reset stale allocation state so inputs
    # reflect the currently selected person's target allocation.
    _prev_persons = st.session_state.get("mf_prev_selected_persons")
    if _prev_persons != _selected_persons:
        st.session_state.pop("mf_eq_range", None)
        st.session_state.pop("mf_debt_range", None)
        st.session_state.pop("mf_within_eq_range", None)
        st.session_state.pop("mf_within_eq", None)
    if "mf_eq_range" not in st.session_state:
        # Use saved target_allocation.eq_range if available (exact user-set values),
        # otherwise recompute from bucket-level weights_json.
        if _saved_ta_eq_range:
            st.session_state["mf_eq_range"] = _saved_ta_eq_range
        else:
            # base_eq_pct can be float or RangeDict; base_within_eq values can be float or RangeDict
            beq = _as_range(base_eq_pct) if isinstance(base_eq_pct, dict) else {"min": float(base_eq_pct), "max": float(base_eq_pct)}
            st.session_state["mf_eq_range"] = beq
    if "mf_debt_range" not in st.session_state:
        # Default Debt range: 25–35%
        bdebt = {"min": 25.0, "max": 35.0}
        st.session_state["mf_debt_range"] = bdebt
    if "mf_gold_range" not in st.session_state:
        # Default Gold range: 0–15% (per portfolio config target max 15%)
        bgold = {"min": 0.0, "max": 15.0}
        st.session_state["mf_gold_range"] = bgold
    if "mf_within_eq_range" not in st.session_state:
        st.session_state["mf_within_eq_range"] = {}
        for b in eq_buckets:
            # Use saved target_allocation.within_eq_range if available
            if _saved_ta_within_eq_range and b in _saved_ta_within_eq_range:
                bw = _saved_ta_within_eq_range[b]
            else:
                bw = base_within_eq.get(b, 0.0)
            st.session_state["mf_within_eq_range"][b] = (
                _as_range(bw) if isinstance(bw, dict) else {"min": float(bw), "max": float(bw)}
            )

    # --- Keep legacy flat mf_within_eq in sync for any downstream readers ---
    if "mf_within_eq" not in st.session_state:
        st.session_state["mf_within_eq"] = {}
    for b in eq_buckets:
        st.session_state["mf_within_eq"][b] = _range_midpoint(st.session_state["mf_within_eq_range"].get(b, 0.0))

    # Tier 1: Equity vs Debt vs Gold (Total = 100%) — now ranges
    st.markdown("**Step A — Asset Class Split (Total = 100.0%)**")
    t1_c1, t1_c2, t1_c3, t1_c4 = st.columns(4)
    with t1_c1:
        st.markdown("**Equity Range (% of portfolio)**")
        eq_min = st.number_input(
            "Equity Min %",
            min_value=0.0,
            max_value=100.0,
            value=float(st.session_state["mf_eq_range"]["min"]),
            step=1.0,
            key=f"mf_tier1_eq_min_{slug}",
        )
        eq_max = st.number_input(
            "Equity Max %",
            min_value=0.0,
            max_value=100.0,
            value=float(st.session_state["mf_eq_range"]["max"]),
            step=1.0,
            key=f"mf_tier1_eq_max_{slug}",
        )
    with t1_c2:
        st.markdown("**Debt Range (% of portfolio)**")
        debt_min = st.number_input(
            "Debt Min %",
            min_value=0.0,
            max_value=100.0,
            value=float(st.session_state.get("mf_debt_range", {"min": 25.0, "max": 35.0})["min"]),
            step=1.0,
            key=f"mf_tier1_debt_min_{slug}",
        )
        debt_max = st.number_input(
            "Debt Max %",
            min_value=0.0,
            max_value=100.0,
            value=float(st.session_state.get("mf_debt_range", {"min": 25.0, "max": 35.0})["max"]),
            step=1.0,
            key=f"mf_tier1_debt_max_{slug}",
        )
    with t1_c3:
        st.markdown("**Gold Range (% of portfolio)**")
        gold_min = st.number_input(
            "Gold Min %",
            min_value=0.0,
            max_value=100.0,
            value=float(st.session_state.get("mf_gold_range", {"min": 0.0, "max": 15.0})["min"]),
            step=1.0,
            key=f"mf_tier1_gold_min_{slug}",
        )
        gold_max = st.number_input(
            "Gold Max %",
            min_value=0.0,
            max_value=100.0,
            value=float(st.session_state.get("mf_gold_range", {"min": 0.0, "max": 15.0})["max"]),
            step=1.0,
            key=f"mf_tier1_gold_max_{slug}",
        )
    with t1_c4:
        st.metric("MF Corpus (Scope)", _fmt_inr_l_cr(total_mf))

    planned_eq_range = {"min": round(eq_min, 1), "max": round(eq_max, 1)}
    planned_debt_range = {"min": round(debt_min, 1), "max": round(debt_max, 1)}
    planned_gold_range = {"min": round(gold_min, 1), "max": round(gold_max, 1)}
    st.session_state["mf_eq_range"] = planned_eq_range
    st.session_state["mf_debt_range"] = planned_debt_range
    st.session_state["mf_gold_range"] = planned_gold_range

    # Validation: mins must sum ≤ 100 and maxs must sum ≥ 100 (brackets 100%)
    mins_sum = planned_eq_range["min"] + planned_debt_range["min"] + planned_gold_range["min"]
    maxs_sum = planned_eq_range["max"] + planned_debt_range["max"] + planned_gold_range["max"]
    if mins_sum > 100.0:
        st.error(f"Equity + Debt + Gold Min = {mins_sum:.1f}% exceeds 100%. Reduce one or more.")
    elif maxs_sum < 100.0:
        st.error(f"Equity + Debt + Gold Max = {maxs_sum:.1f}% is below 100%. Increase one or more.")

    # Tier 2: Within-Equity Cap & International Split (Equity Sleeve = 100%) — now ranges
    st.markdown("**Step B — Within-Equity Allocation (Equity Sleeve = 100%)**")
    cols_eq = st.columns(4)
    planned_within_eq_range: dict[str, RangeDict] = {}
    for idx, b in enumerate(eq_buckets):
        with cols_eq[idx]:
            st.markdown(f"**{b} (% of Equity)**")
            w_min = st.number_input(
                f"{b} Min %",
                min_value=0.0,
                max_value=100.0,
                value=float(st.session_state["mf_within_eq_range"].get(b, {}).get("min", 0.0)),
                step=1.0,
                key=f"mf_tier2_eq_min_{slug}_{b}",
            )
            w_max = st.number_input(
                f"{b} Max %",
                min_value=0.0,
                max_value=100.0,
                value=float(st.session_state["mf_within_eq_range"].get(b, {}).get("max", 0.0)),
                step=1.0,
                key=f"mf_tier2_eq_max_{slug}_{b}",
            )
        planned_within_eq_range[b] = {"min": round(w_min, 1), "max": round(w_max, 1)}
        st.session_state["mf_within_eq_range"][b] = planned_within_eq_range[b]
        # Keep legacy flat in sync
        st.session_state["mf_within_eq"][b] = _range_midpoint(planned_within_eq_range[b])
        eff_mid = round(_range_midpoint(planned_eq_range) * _range_midpoint(planned_within_eq_range[b]) / 100.0, 2)
        st.caption(f"Overall portfolio (midpoint): **{eff_mid:.2f}%** (Actual within-Eq: {actual_within_eq[b]:.1f}%)")

    # Validate: within-equity mins should sum ≤ 100 and maxs should sum ≥ 100
    within_eq_min_sum = _ranges_sum_min(planned_within_eq_range)
    within_eq_max_sum = _ranges_sum_max(planned_within_eq_range)
    is_valid_plan = (within_eq_min_sum <= 100.0 <= within_eq_max_sum)
    existing_plan_pct = _three_tier_to_overall(planned_eq_range, planned_debt_range, planned_gold_range, planned_within_eq_range)
    # Normalize plan midpoints to sum to exactly 100% (Large Cap first, then Mid Cap)
    existing_plan_pct_mid = _normalize_plan_midpoints(existing_plan_pct)

    c_val, c_save, c_use = st.columns([0.34, 0.33, 0.33])
    with c_val:
        st.metric(
            "Within-Equity Total % (Min–Max)",
            f"{within_eq_min_sum:.1f}–{within_eq_max_sum:.1f}%",
            delta="Valid (brackets 100%)" if is_valid_plan else f"Range [{within_eq_min_sum:.1f}, {within_eq_max_sum:.1f}] does not bracket 100%",
        )
    with c_save:
        st.markdown("")
        st.caption(
            "Target-allocation weights are now saved together with the computed advice "
            "under 'Save Overall Plan' below (single plan to refer back to)."
        )
    with c_use:
        st.markdown("")
        if st.button(
            "Use Existing Plan for Rebalancing",
            key="use_existing_plan_btn",
            use_container_width=True,
            help="Maps your two-tier exposure targets into Tab 4 Tax-Aware Rebalancing (uses range midpoints).",
        ):
            if not is_valid_plan:
                st.warning(
                    f"Within-Equity min sum {within_eq_min_sum}% / max sum {within_eq_max_sum}% must bracket 100.0% first."
                )
            else:
                st.session_state["mf_target_allocation"] = _exposure_to_fund_buckets(
                    existing_plan_pct, cur_fund_bucket_mv
                )
                st.session_state["mf_target_exposure_plan"] = dict(existing_plan_pct)
                st.success("Existing plan mapped and set as active target for Tab 4 Rebalancing!")
                # No st.rerun() — avoids re-running expensive page computations
                # (lookthrough, donut charts, etc.). Session state is already set;
                # navigate to Tab 4 to see the mapped target allocation.

    # Drift Table — Equity sleeve only (within-equity %, equity = 100%).
    # Debt & Arbitrage is intentionally excluded so the table stays focused on
    # the within-equity allocation the user tunes in Step B, avoiding confusion
    # from mixing overall portfolio % (which includes debt) with within-equity %.
    drift_rows = []
    for b in eq_buckets:
        actual_amt = actual_exp_mv[b]
        act_within_p = actual_within_eq[b]
        plan_r = _as_range(planned_within_eq_range.get(b, 0.0))
        plan_mid = _range_midpoint(plan_r)
        plan_amt_mid = total_mf * existing_plan_pct_mid.get(b, 0.0) / 100.0 if total_mf else 0.0
        within_range = plan_r["min"] - 0.5 <= act_within_p <= plan_r["max"] + 0.5
        drift_rows.append({
            "Equity Bucket": b,
            "Actual Within-Eq %": round(act_within_p, 1),
            "Plan Within-Eq % (Min–Max)": f"{plan_r['min']:.1f}–{plan_r['max']:.1f}%",
            "Plan Mid %": round(plan_mid, 1),
            "Actual ₹": round(actual_amt, 0),
            "Plan Target ₹ (Mid)": round(plan_amt_mid, 0),
            "Within Plan Range?": "✅ Yes" if within_range else "❌ No",
            "Drift ₹ (vs Mid)": round(plan_amt_mid - actual_amt, 0),
        })
    st.markdown(
        "###### Current Look-Through Actual (Matches Section 1 Pie) vs. Existing Plan Drift — Equity Sleeve (Within-Equity = 100%)"
    )
    ui.safe_dataframe(pd.DataFrame(drift_rows), empty_message="No exposure data.")

    # ---- SIP/STP forward look: where systematic investing takes the portfolio ----
    _has_sys = bool(sip_entries or stp_entries)
    if _has_sys:
        proj_vs_range = []
        for b in EXPOSURE_BUCKETS:
            r = _as_range(existing_plan_pct.get(b, 0.0))
            p = projected_exp_pct.get(b, 0.0)
            within = r["min"] - 0.5 <= p <= r["max"] + 0.5
            proj_vs_range.append(f"{b} {p:.1f}%{' ✅ in target range' if within else ' ❌ outside target range'}")
        st.info(
            f"Person: **{person_scope}** — Active systematic flows — "
            f"SIPs: ₹{_sip_monthly:,.0f}/mo across {len(sip_entries)} scheme(s); "
            f"STPs: ₹{_stp_monthly:,.0f}/mo across {len(stp_entries)} pair(s). "
            "Projected exposure in 12 months (current + SIP/STP flows, no market return assumed): "
            + "; ".join(proj_vs_range)
            + ". The rebalancing plan below is based on this projected position."
        )
    else:
        st.caption("No active SIPs/STPs inferred — the plan uses your current position (12-month projection equals today's actuals).")

    # ===================================================================
    # Load Overall Plan — restore a previously saved snapshot (Step 1 tax
    # harvesting + rebalancing, Step 2 STP advice, Step 3 lumpsum inputs)
    # so it can be referred to later without recalculating.
    # ===================================================================
    _ov_saved_plans = [
        p for p in list_saved_plans(person_scope) if str(p.get("plan_type", "")).lower() == "full"
    ]
    _ov_loaded = st.session_state.get("sec2_overall_plan_loaded")
    if _ov_loaded:
        _ov_cx, _ov_cy = st.columns([0.7, 0.3])
        with _ov_cx:
            st.info(
                f"📋 Showing saved overall plan '**{_ov_loaded['label']}**' "
                f"(saved {str(_ov_loaded.get('saved_at') or '')[:10]}). "
                "Step 1 / Step 2 advice is displayed as-saved, not recalculated."
            )
        with _ov_cy:
            st.markdown("")
    elif _ov_saved_plans:
        _ov_c1, _ov_c2 = st.columns([0.6, 0.4])
        with _ov_c1:
            _ov_plan_options = {p["plan_label"]: p["id"] for p in _ov_saved_plans}
            _ov_selected_label = st.selectbox(
                "Load Overall Plan (saved STP + tax harvest + rebalance)",
                ["— None —"] + list(_ov_plan_options.keys()),
                key="sec2_load_overall_plan_select",
                help="Restore a previously saved overall plan. The saved Step 1 / Step 2 advice is shown as-is without recalculating.",
            )
        with _ov_c2:
            st.markdown("")
            if st.button(
                "Apply Saved Overall Plan",
                key="sec2_apply_overall_plan_btn",
                use_container_width=True,
                disabled=not _ov_selected_label or _ov_selected_label == "— None —",
            ):
                _ov_pid = _ov_plan_options.get(_ov_selected_label)
                if _ov_pid:
                    _ov_saved = load_saved_plan(_ov_pid)
                    if _ov_saved:
                        _ov_data = _ov_saved.get("plan_data", {}) or {}
                        if _ov_data.get("outputs", {}).get("step1"):
                            st.session_state["sec2_step1_snapshot"] = _ov_data["outputs"]["step1"]
                            st.session_state["sec2_show_step1"] = True
                            st.session_state["sec2_show_step2"] = False
                            st.session_state["sec2_show_step3"] = False
                        if _ov_data.get("outputs", {}).get("step2"):
                            st.session_state["sec2_step2_snapshot"] = _ov_data["outputs"]["step2"]
                            st.session_state["sec2_show_step2"] = True
                        _ov_in = _ov_data.get("inputs", {}) or {}
                        st.session_state["sec2_lumpsum_amount"] = float(_ov_in.get("lumpsum_amount", 0.0) or 0.0)
                        st.session_state["sec2_lumpsum_person"] = str(_ov_in.get("lumpsum_person", "") or "").lower()
                        st.session_state["sec2_lumpsum_duration_mo"] = int(_ov_in.get("stp_duration_months", 12) or 12)
                        # Restore saved target-allocation weights so Step A / Step B sliders
                        # reflect the saved plan on rerun (initialisation only runs when
                        # the key is absent, so a set value survives into the slider widgets).
                        _ov_ta = _ov_data.get("target_allocation") or {}
                        if _ov_ta.get("eq_range"):
                            st.session_state["mf_eq_range"] = _ov_ta["eq_range"]
                        if _ov_ta.get("debt_range"):
                            st.session_state["mf_debt_range"] = _ov_ta["debt_range"]
                        if _ov_ta.get("gold_range"):
                            st.session_state["mf_gold_range"] = _ov_ta["gold_range"]
                        if _ov_ta.get("within_eq_range"):
                            st.session_state["mf_within_eq_range"] = _ov_ta["within_eq_range"]
                        # Remember selected persons so the init block doesn't pop
                        # the just-restored ranges on rerun.
                        st.session_state["mf_prev_selected_persons"] = _selected_persons
                        st.session_state["sec2_overall_plan_loaded"] = {
                            "id": _ov_pid,
                            "label": _ov_selected_label,
                            "person_scope": _ov_saved.get("person_scope"),
                            "saved_at": _ov_data.get("saved_at"),
                        }
                        st.success(
                            f"Overall plan '{_ov_selected_label}' loaded. Targets and saved Step 1 / Step 2 "
                            "advice are restored without recalculating."
                        )
                        st.rerun()
    else:
        st.caption("No saved overall plans yet. Run Step 1 / Step 2 (and Step 3), then save the plan below.")

    # ===================================================================
    # Delete Saved Plan
    # ===================================================================
    _del_saved_plans = [
        p for p in list_saved_plans(person_scope) if str(p.get("plan_type", "")).lower() == "full"
    ]
    if _del_saved_plans:
        _del_c1, _del_c2 = st.columns([0.6, 0.4])
        with _del_c1:
            _del_plan_options = {f"{p['plan_label']} ({p['id']})": p["id"] for p in _del_saved_plans}
            _del_selected_label = st.selectbox(
                "Delete saved plan",
                ["— None —"] + list(_del_plan_options.keys()),
                key="sec2_delete_overall_plan_select",
                help="Select a saved plan to delete permanently.",
            )
        with _del_c2:
            st.markdown("")
            if st.button(
                "Delete Saved Plan",
                key="sec2_delete_overall_plan_btn",
                use_container_width=True,
                disabled=not _del_selected_label or _del_selected_label == "— None —",
                type="secondary",
            ):
                _del_pid = _del_plan_options.get(_del_selected_label)
                if _del_pid:
                    delete_saved_plan(_del_pid)
                    # If the deleted plan was the currently loaded one, clear it
                    _ov_loaded = st.session_state.get("sec2_overall_plan_loaded")
                    if _ov_loaded and _ov_loaded.get("id") == _del_pid:
                        st.session_state.pop("sec2_overall_plan_loaded", None)
                        st.session_state.pop("mf_eq_range", None)
                        st.session_state.pop("mf_debt_range", None)
                        st.session_state.pop("mf_within_eq_range", None)
                        st.session_state.pop("mf_within_eq", None)
                        st.session_state.pop("mf_prev_selected_persons", None)
                    st.success(f"Saved plan '{_del_selected_label}' deleted.")
                    st.rerun()

    # ===================================================================
    # STEP 1: Immediate Rebalance & Tax Harvesting (current drift only)
    # ===================================================================
    if st.button(
        "Step 1 · Immediate Rebalance & Tax Harvesting (₹1L LTCG Cap)",
        key="sec2_step1_btn",
        type="primary",
        use_container_width=True,
        help="Current-drift only (no STP projections). Sells overweight funds within the ₹1L LTCG cap and buys underweight buckets using harvest proceeds + fresh capital. Same-person sell→buy deployment table below.",
    ):
        if not is_valid_plan:
            st.warning(
                f"Within-Equity min sum {within_eq_min_sum}% / max sum {within_eq_max_sum}% must bracket 100.0% first."
            )
        else:
            st.session_state["mf_target_allocation"] = _exposure_to_fund_buckets(
                existing_plan_pct, cur_fund_bucket_mv
            )
            st.session_state["sec2_show_step1"] = True
            st.session_state["sec2_show_step2"] = False
            st.session_state["sec2_show_step3"] = False

    # ===================================================================
    # STEP 2: STP Adjustments (projected drift + active overrides)
    # ===================================================================
    if st.button(
        "Step 2 · STP Adjustments (projected drift + overrides)",
        key="sec2_step2_btn",
        use_container_width=True,
        help="Adjust STP amounts into each source→destination pair based on projected 12-month exposure. Keeps active STPs running (no forced stops).",
    ):
        st.session_state["sec2_show_step2"] = True

    # ===================================================================
    # STEP 3: Lumpsum Deployment Planner
    # ===================================================================
    _available_persons = sorted({
        str(se.get("person_name") or "").strip().lower()
        for se in (stp_entries or [])
        if str(se.get("person_name") or "").strip()
    })
    if not _available_persons:
        _available_persons = ["deepak", "reema"]

    _ls_c1, _ls_c2, _ls_c3 = st.columns([0.45, 0.30, 0.25])
    with _ls_c1:
        _lumpsum_input = st.number_input(
            "Lumpsum ₹ to deploy",
            min_value=0.0,
            value=float(st.session_state.get("sec2_lumpsum_amount", 0.0)),
            step=10000.0,
            key="sec2_lumpsum_input",
            help="Parks in Debt/Arbitrage first, then STPs into Hybrid & Equity over the chosen duration.",
        )
    with _ls_c2:
        _prev_person = str(st.session_state.get("sec2_lumpsum_person", _available_persons[0])).lower()
        _p_idx = _available_persons.index(_prev_person) if _prev_person in _available_persons else 0
        _lumpsum_person = st.selectbox(
            "Person",
            options=_available_persons,
            index=_p_idx,
            key="sec2_lumpsum_person_sel",
        )
    with _ls_c3:
        _dur_opts = [3, 6, 9, 12, 18, 24]
        _prev_dur = int(st.session_state.get("sec2_lumpsum_duration_mo", 12))
        _d_idx = _dur_opts.index(_prev_dur) if _prev_dur in _dur_opts else 3
        _lumpsum_duration = st.selectbox(
            "STP Duration (months)",
            options=_dur_opts,
            index=_d_idx,
            key="sec2_lumpsum_duration_sel",
        )
    st.session_state["sec2_lumpsum_amount"] = _lumpsum_input
    st.session_state["sec2_lumpsum_person"] = _lumpsum_person
    st.session_state["sec2_lumpsum_duration_mo"] = _lumpsum_duration

    if st.button(
        "Step 3 · Deploy Lumpsum",
        key="sec2_step3_btn",
        use_container_width=True,
        help="Allocate the entered lumpsum across underweight buckets / same-person funds.",
    ):
        st.session_state["sec2_show_step3"] = True

    if st.session_state.get("sec2_show_step1") and is_valid_plan:
        _s1_saved = st.session_state.get("sec2_step1_snapshot")
        if _s1_saved:
            # --- Render from saved snapshot (no recalculation) ---
            rebal_rows = _s1_saved["rebal_rows"]
            rebal_sum = _s1_saved["rebal_sum"]
            harvest_rows = _s1_saved["harvest_rows"]
            redeploy_rows = _s1_saved.get("redeploy_rows")
            if not redeploy_rows:
                _s1_person = getattr(getattr(ctx, "filters", None), "person_name", None) or ""
                redeploy_rows = _build_same_person_redeploy_plan(
                    harvest_rows, rows, actual_exp_mv, existing_plan_pct, total_mf, _s1_person, mf_txs=mf_txs
                )
        else:
            # --- Live computation ---
            rebal_rows, rebal_sum, harvest_rows = _build_tax_aware_rebalance_plan(
                rows,
                actual_exp_mv,
                existing_plan_pct,
                total_mf,
                ltcg_exempt_limit=1_00_000.0,
                projected_exp_mv=projected_exp_mv,
                sip_stp_flow=monthly_flow_by_bucket,
                stp_flow_by_bucket=stp_flow_by_bucket,
                ctx=ctx,
                mf_txs=mf_txs,
                end_date=_target_date,
                use_projected=False,  # Engine 1: immediate tax harvesting on current drift only
            )
            _s1_person = getattr(getattr(ctx, "filters", None), "person_name", None) or ""
            redeploy_rows = _build_same_person_redeploy_plan(
                harvest_rows, rows, actual_exp_mv, existing_plan_pct, total_mf, _s1_person, mf_txs=mf_txs
            )
            st.session_state["sec2_step1_snapshot"] = {
                "rebal_rows": rebal_rows,
                "rebal_sum": rebal_sum,
                "harvest_rows": harvest_rows,
                "redeploy_rows": redeploy_rows,
                "saved_at": datetime.now(UTC).isoformat(),
            }

        # --- Remove Gold completely from Step 1 (user does not want gold lumpsum) ---
        rebal_rows = [r for r in (rebal_rows or []) if str(r.get("Exposure Bucket", "")) != "Gold"]
        redeploy_rows = [
            r for r in (redeploy_rows or [])
            if str(r.get("Buy Bucket", "")) != "Gold" and str(r.get("Sell Bucket", "")) != "Gold"
        ]
        rebal_sum = {
            "total_tax_free_sell": round(sum(float(r.get("Tax-Free Sell ₹", 0) or 0) for r in rebal_rows), 0),
            "total_est_ltcg": round(sum(float(r.get("Est. LTCG ₹", 0) or 0) for r in rebal_rows), 0),
            "total_fresh_buy": round(sum(float(r.get("Fresh Buy / SIP ₹", 0) or 0) for r in rebal_rows), 0),
            "ltcg_limit": 1_00_000.0,
        }
        st.markdown("###### Step 1 · Immediate Rebalance & Tax Harvesting (Current Drift Only)")
        st.caption(
            "Drift/actions measured against current position (not projected).  "
            "LTCG sell caps use lots you actually hold today.  "
            f"Systematic run-rate: SIPs ₹{_sip_monthly:,.0f}/mo, STPs ₹{_stp_monthly:,.0f}/mo."
        )
        r1, r2, r3 = st.columns(3)
        r1.metric("Tax-Free Sell (LTCG Harvest)", _fmt_inr_l_cr(rebal_sum["total_tax_free_sell"]))
        r2.metric("Est. Realized LTCG (Cap ₹1L)", f"₹{rebal_sum['total_est_ltcg']:,.0f}")
        r3.metric("Fresh Buy / SIP Required", _fmt_inr_l_cr(rebal_sum["total_fresh_buy"]))
        ui.safe_dataframe(pd.DataFrame(rebal_rows), empty_message="No rebalancing actions needed.")

        # Fund-level same-person redeploy / execution plan
        st.markdown(f"###### Fund-Level Same-Person Redeploy Plan — {person_scope}")
        st.caption(
            "Each sell is paired with a buy in an underweight bucket held by the same person.  "
            "If no eligible underweight target fund exists, shows 'Hold cash / manual review'."
        )

        if redeploy_rows:
            ui.safe_dataframe(pd.DataFrame(redeploy_rows), empty_message="No redeploy actions needed.")
            total_deploy = sum(float(r.get("Deploy ₹") or 0) for r in redeploy_rows)
            st.success(
                f"Total proceeds: ₹{sum(r['Proceeds ₹'] for r in redeploy_rows):,.0f}  |  "
                f"Total deployed: ₹{total_deploy:,.0f}  |  "
                f"Realized LTCG: ₹{sum(r['Gain ₹'] for r in redeploy_rows):,.0f}"
            )
        else:
            st.caption("No harvest lots available for redeploy.")

        # ---- 12-month projected vs target exposure summary (always shown) ----
        proj_summary_rows = []
        out_of_range = []
        _code_to_exp_bucket: dict[str, str] = {}
        for _r in rows or []:
            _c = str(_r.get("scheme_code") or "").strip().upper()
            _b7 = str(_r.get("bucket") or "").strip()
            if _c and _b7:
                _eb = _bucket_to_exposure(_b7)
                if _eb in EXPOSURE_BUCKETS:
                    _code_to_exp_bucket[_c] = _eb
        _db_bucket_mo: dict[str, float] = {}
        for _ov_k, _ov_v in (_saved_stp_overrides or {}).items():
            if not isinstance(_ov_k, tuple) or len(_ov_k) < 3:
                continue
            _src_c = str(_ov_k[0] or "").strip().upper()
            _ov_b = str(_ov_k[2] or "").strip()
            _amt_mo = float(_ov_v or 0.0)
            _mapped_b = _bucket_to_exposure(_ov_b) if _ov_b else ""
            if _mapped_b not in EXPOSURE_BUCKETS and _ov_b.lower() == "hybrid":
                _mapped_b = "Large Cap"
            if _mapped_b in EXPOSURE_BUCKETS:
                _db_bucket_mo[_mapped_b] = _db_bucket_mo.get(_mapped_b, 0.0) + _amt_mo
            _src_b = _code_to_exp_bucket.get(_src_c, "Debt & Arbitrage")
            if _src_b in EXPOSURE_BUCKETS:
                _db_bucket_mo[_src_b] = _db_bucket_mo.get(_src_b, 0.0) - _amt_mo
        _db_total_12m_flow = sum(_db_bucket_mo.values()) * 12.0
        _proj_base_total = float(_proj_total or total_mf or 0.0)
        _db_denom = max(1.0, float(total_mf or 0.0) + _db_total_12m_flow) if _saved_stp_overrides else _proj_base_total
        _db_projected_exp_pct: dict[str, float] = {}
        for _b in EXPOSURE_BUCKETS:
            _rng = _as_range(existing_plan_pct.get(_b, 0.0))
            _cur_mv = float(actual_exp_mv.get(_b, 0.0))
            _cur_pct = (_cur_mv / total_mf * 100.0) if total_mf > 0 else 0.0
            _db_flow_12m = _db_bucket_mo.get(_b, 0.0) * 12.0
            if _saved_stp_overrides and _proj_base_total > 0:
                _proj_mv = max(0.0, _cur_mv + _db_flow_12m)
                _proj_pct = (_proj_mv / _db_denom) * 100.0
            else:
                _proj_pct = float(projected_exp_pct.get(_b, 0.0))
                _proj_mv = (_proj_pct / 100.0) * _proj_base_total
            _db_projected_exp_pct[_b] = _proj_pct
            if _proj_pct > _rng["max"] + 0.5:
                _status = f"Above max (+{_proj_pct - _rng['max']:.1f}%)"
                out_of_range.append(_b)
            elif _proj_pct < _rng["min"] - 0.5:
                _status = f"Below min ({_proj_pct - _rng['min']:.1f}%)"
                out_of_range.append(_b)
            else:
                _status = "Within range"
            proj_summary_rows.append({
                "Bucket": _b,
                "Current ₹": round(_cur_mv, 0),
                "Current %": round(_cur_pct, 1),
                "12m STP ₹": round(_db_flow_12m, 0),
                "Projected 12m ₹": round(_proj_mv, 0),
                "Projected 12m %": round(_proj_pct, 1),
                "Target Min %": round(float(_rng["min"]), 1),
                "Target Max %": round(float(_rng["max"]), 1),
                "Status": _status,
            })
        # --- Remove Gold from projected summary (user does not want gold lumpsum) ---
        proj_summary_rows = [r for r in proj_summary_rows if r.get("Bucket") != "Gold"]
        st.markdown(f"###### Projected 12-Month Allocation vs Target — {person_scope}")
        if proj_summary_rows:
            _t1_df = pd.DataFrame(proj_summary_rows)
            _t1_tot = {col: "" for col in _t1_df.columns}
            _t1_tot["Bucket"] = "Total"
            for _col in ("Current ₹", "12m STP ₹", "Projected 12m ₹"):
                if _col in _t1_df.columns:
                    _t1_tot[_col] = round(float(pd.to_numeric(_t1_df[_col], errors="coerce").fillna(0.0).sum()), 0)
            for _col in ("Current %", "Projected 12m %", "Target Min %", "Target Max %"):
                if _col in _t1_df.columns:
                    _t1_tot[_col] = round(float(pd.to_numeric(_t1_df[_col], errors="coerce").fillna(0.0).sum()), 1)
            proj_summary_rows_with_total = pd.concat([_t1_df, pd.DataFrame([_t1_tot])], ignore_index=True)
        else:
            proj_summary_rows_with_total = pd.DataFrame(proj_summary_rows)
        ui.safe_dataframe(proj_summary_rows_with_total, empty_message="No projected exposure data.")

        # ---- STP adjustment recommendations ----
        _s2_saved = st.session_state.get("sec2_step2_snapshot")
        if _s2_saved:
            # --- Render from saved snapshot (no recalculation) ---
            stp_adj = list(_s2_saved["stp_adj"])
        else:
            # --- Live computation ---
            stp_adj = _compute_stp_adjustments(
                rows,
                stp_entries,
                _db_projected_exp_pct if _saved_stp_overrides else projected_exp_pct,
                existing_plan_pct,
                _db_denom if _saved_stp_overrides else _proj_total,
                stp_overrides=_saved_stp_overrides,  # Engine 2: overrides drive current STP
            )
            st.session_state["sec2_step2_snapshot"] = {
                "stp_adj": stp_adj,
                "saved_at": datetime.now(UTC).isoformat(),
            }
        st.markdown(
            f"###### STP Adjustment Recommendations (to land inside target range in 12 months) — {person_scope}"
        )
        if stp_adj:
            st.caption(
                "Adjust the STP amount into each source→destination pair so your projected 12-month "
                "exposure stays within your target min–max range. Debt & Arbitrage stays in lumpsum / Step 3."
            )

            _target_yr = float(st.session_state.get('_sec2_clamped_debt_out_yr', 0.0) or 0.0)
            _bucket_stp_map = st.session_state.get('_sec2_bucket_stp_12m') or st.session_state.get(f'_sec2_bucket_stp_12m::{person_scope}') or {}
            if _bucket_stp_map:
                st.session_state[f'_sec2_bucket_stp_12m::{person_scope}'] = dict(_bucket_stp_map)

            # ------------------------------------------------------------------
            # Fund-level STP table (_t2_df) — raw, pre-clamp
            # ------------------------------------------------------------------
            _t2_df = pd.DataFrame(stp_adj).copy()
            if 'Bucket' in _t2_df.columns:
                _t2_df = _t2_df[_t2_df['Bucket'].astype(str).str.strip().str.lower() != 'total'].copy()
            if isinstance(_bucket_stp_map, dict) and 'Bucket' in _t2_df.columns:
                _present = {str(b).strip().lower() for b in _t2_df['Bucket']}
                _added = []
                for _b, _amt in _bucket_stp_map.items():
                    _bn = str(_b or '').strip()
                    if not _bn or _bn.lower() in ('total', 'debt & arbitrage') or _bn.lower() in _present:
                        continue
                    if abs(float(_amt or 0.0)) >= 1.0:
                        _yr = round(float(_amt), 0)
                        _mo = round(_yr / 12.0 / 1000.0) * 1000.0
                        _yr = _mo * 12.0
                        _row = {c: 0 for c in _t2_df.columns}
                        _row['Bucket'] = _bn
                        if 'Person' in _row:
                            _row['Person'] = person_scope
                        for _src_col in ('Source Fund', 'Source Scheme'):
                            if _src_col in _row:
                                _row[_src_col] = 'Arbitrage / Debt'
                        for _dst_col in ('Dest Fund', 'Destination Scheme', 'Scheme'):
                            if _dst_col in _row:
                                _row[_dst_col] = f'Add {_bn} Fund (New STP)'
                        if 'Frequency' in _row:
                            _row['Frequency'] = 'Monthly'
                        if 'Recommended STP ₹/yr' in _row:
                            _row['Recommended STP ₹/yr'] = _yr
                        if 'Recommended STP ₹/mo' in _row:
                            _row['Recommended STP ₹/mo'] = _mo
                        if 'Change STP ₹/yr' in _row:
                            _row['Change STP ₹/yr'] = _yr
                        if 'Change STP ₹/mo' in _row:
                            _row['Change STP ₹/mo'] = _mo
                        if 'Reason' in _row:
                            _row['Reason'] = f'Synced from Table 2 ({_yr:,.0f}/yr).'
                        _added.append(_row)
                if _added:
                    _t2_df = pd.concat([_t2_df, pd.DataFrame(_added)], ignore_index=True)
            if 'Recommended STP ₹/yr' in _t2_df.columns:
                _curr_mo = pd.to_numeric(_t2_df.get('Current STP ₹/mo', 0.0), errors='coerce').fillna(0.0)
                _rec_yr = pd.to_numeric(_t2_df['Recommended STP ₹/yr'], errors='coerce').fillna(0.0).copy()
                _bucket_targets = {
                    str(k).strip(): float(v or 0.0)
                    for k, v in (_bucket_stp_map or {}).items()
                    if 'debt' not in str(k).lower() and 'arbitrage' not in str(k).lower()
                }
                if 'Bucket' in _t2_df.columns and _bucket_targets:
                    _buckets = _t2_df['Bucket'].astype(str).str.strip()
                    for _b, _b_target in _bucket_targets.items():
                        _mask = _buckets.str.lower() == _b.lower()
                        if not _mask.any():
                            continue
                        _b_raw = _rec_yr.loc[_mask]
                        _b_sum = float(_b_raw.sum())
                        if _b_target <= 0:
                            _rec_yr.loc[_mask] = 0.0
                        elif _b_sum > 0:
                            _rec_yr.loc[_mask] = (_b_raw * (_b_target / _b_sum)).round(0)
                        else:
                            _n = int(_mask.sum())
                            _rec_yr.loc[_mask] = round(_b_target / max(1, _n), 0)
                elif _target_yr > 0:
                    _gross_yr = float(_rec_yr.sum())
                    if _gross_yr > 0:
                        _rec_yr = (_rec_yr * (_target_yr / _gross_yr)).round(0)
                # Monthly rounded to 1000; yearly derived from monthly to stay consistent
                _rec_mo = (_rec_yr / 12.0 / 1000.0).round(0) * 1000.0
                _rec_yr = _rec_mo * 12.0
                # Clamp Recommended STP ₹/yr to 0 whenever ₹/mo == 0
                _rec_yr = _rec_yr.where(_rec_mo > 0, 0.0).round(0)
                _t2_df['Recommended STP ₹/mo'] = _rec_mo
                _t2_df['Recommended STP ₹/yr'] = _rec_yr
                if 'Change STP ₹/mo' in _t2_df.columns:
                    _t2_df['Change STP ₹/mo'] = (_rec_mo - _curr_mo).round(0)
                if 'Change STP ₹/yr' in _t2_df.columns:
                    _t2_df['Change STP ₹/yr'] = (_rec_yr - (_curr_mo * 12.0)).round(0)
            # ------------------------------------------------------------------
            # Bucket-level deltas from raw stp_adj (pre-clamp)
            # ------------------------------------------------------------------
            _adj_delta_by_bucket_mo: dict[str, float] = {}
            for _row in (stp_adj or []):
                _b_adj = str(_row.get("Bucket") or "").strip()
                _chg_mo = float(_row.get("Change STP ₹/mo") or 0.0)
                if _b_adj in EXPOSURE_BUCKETS:
                    _adj_delta_by_bucket_mo[_b_adj] = _adj_delta_by_bucket_mo.get(_b_adj, 0.0) + _chg_mo

            _net_extra_mo = sum(_adj_delta_by_bucket_mo.values())
            if _net_extra_mo > 0 and _saved_stp_overrides:
                _donor_order = [
                    _b for _b in ("Large Cap", "Small Cap", "International")
                    if _b in EXPOSURE_BUCKETS and _b != "Debt & Arbitrage"
                ]
                _rem_trim = _net_extra_mo
                for _d in _donor_order:
                    if _rem_trim <= 0:
                        break
                    _rng_d = _as_range(existing_plan_pct.get(_d, 0.0))
                    _base_mv_d = max(0.0, float(actual_exp_mv.get(_d, 0.0)) + _db_bucket_mo.get(_d, 0.0) * 12.0)
                    _cur_pct_d = _db_projected_exp_pct.get(_d, 0.0) if "_db_projected_exp_pct" in locals() else 0.0
                    _headroom_pct = max(0.0, _cur_pct_d - float(_rng_d["min"]))
                    _max_trim_mo = min(
                        max(0.0, _db_bucket_mo.get(_d, 0.0)),
                        (_headroom_pct / 100.0) * max(1.0, float(_db_denom)) / 12.0,
                    )
                    _trim_here = min(_rem_trim, _max_trim_mo)
                    if _trim_here > 0:
                        _adj_delta_by_bucket_mo[_d] = _adj_delta_by_bucket_mo.get(_d, 0.0) - _trim_here
                        _rem_trim -= _trim_here
            # ------------------------------------------------------------------
            # SINGLE-PASS RECONCILIATION: canonical post-clamp bucket STP map
            # ------------------------------------------------------------------
            _t3_df = None
            _after_rows = []
            _scale = 1.0
            _clamped_d_flow = 0.0

            # Raw per-bucket 12m STP (pre-clamp)
            _raw_bucket_stp: dict[str, float] = {}
            for _b in EXPOSURE_BUCKETS:
                _raw_bucket_stp[_b] = (_db_bucket_mo.get(_b, 0.0) + _adj_delta_by_bucket_mo.get(_b, 0.0)) * 12.0

            _d_buckets = [b for b in EXPOSURE_BUCKETS if "debt" in b.lower() or "arbitrage" in b.lower()]
            _e_buckets = [b for b in EXPOSURE_BUCKETS if b not in _d_buckets]

            _cur_all_sum = max(1.0, sum(float(actual_exp_mv.get(b, 0.0)) for b in EXPOSURE_BUCKETS))
            _cur_map = {b: float(actual_exp_mv.get(b, 0.0)) for b in EXPOSURE_BUCKETS}

            # --- Clamp Debt outflow to 25% floor ---
            _d_flow = sum(_raw_bucket_stp[b] for b in _d_buckets)
            _d_cur = sum(_cur_map[b] for b in _d_buckets)
            _d_min_pct = sum(float(_as_range(existing_plan_pct.get(b, 0.0))["min"]) for b in _d_buckets)
            _d_floor = (_d_min_pct / 100.0) * _cur_all_sum
            if _d_flow < 0 and (_d_cur + _d_flow) < _d_floor:
                _max_out = max(0.0, _d_cur - _d_floor)
                _scale = max(0.0, min(1.0, _max_out / abs(_d_flow)))
                _clamped_d_flow = round(_d_flow * _scale, 0)
            else:
                _clamped_d_flow = _d_flow

            _pool = abs(_clamped_d_flow)

            # --- Allocate pool to Equity + International buckets ---
            _denom_equity = max(1.0, _cur_all_sum + _pool)
            _alloc_bucket_stp: dict[str, float] = {b: 0.0 for b in EXPOSURE_BUCKETS}
            _alloc_bucket_stp.update({b: _clamped_d_flow for b in _d_buckets})

            _mins = {b: float(_as_range(existing_plan_pct.get(b, 0.0))["min"]) for b in _e_buckets}
            _maxs = {b: float(_as_range(existing_plan_pct.get(b, 0.0))["max"]) for b in _e_buckets}
            _e_cur = {b: _cur_map[b] for b in _e_buckets}

            _deficits = {b: max(0.0, (_mins[b] / 100.0) * _denom_equity - _e_cur[b]) for b in _e_buckets}
            _rem = _pool
            if sum(_deficits.values()) > 0:
                _deficit_total = sum(_deficits.values())
                _take1 = {b: (_deficits[b] / _deficit_total) * min(_rem, _deficit_total) for b in _e_buckets}
                for b in _e_buckets:
                    _alloc_bucket_stp[b] += _take1[b]
                _rem = max(0.0, _pool - sum(_alloc_bucket_stp[b] for b in _e_buckets))

            if _rem > 0:
                _headroom = {b: max(0.0, (_maxs[b] / 100.0) * _denom_equity - (_e_cur[b] + _alloc_bucket_stp[b])) for b in _e_buckets}
                _h_total = sum(_headroom.values())
                if _h_total > 0:
                    _take2 = {b: (_headroom[b] / _h_total) * _rem for b in _e_buckets}
                else:
                    _take2 = {b: _rem / len(_e_buckets) for b in _e_buckets}
                for b in _e_buckets:
                    _alloc_bucket_stp[b] += _take2[b]

            # --- Monthly rounded to 1000; yearly derived from monthly ---
            _bucket_stp_final: dict[str, float] = {}
            for _b in EXPOSURE_BUCKETS:
                _b_yr = _alloc_bucket_stp[_b]
                _b_mo = round(_b_yr / 12.0 / 1000.0) * 1000.0
                _bucket_stp_final[_b] = _b_mo * 12.0

            # --- Balance: equity+intl total must equal abs(debt STP) exactly ---
            if _d_buckets and _e_buckets:
                _debt_yr = sum(_bucket_stp_final[b] for b in _d_buckets)
                _e_total = sum(_bucket_stp_final[b] for b in _e_buckets)
                _residual_yr = abs(_debt_yr) - _e_total
                if _residual_yr != 0:
                    _largest_e = max(_e_buckets, key=lambda b: _bucket_stp_final[b])
                    _bucket_stp_final[_largest_e] += _residual_yr

            st.session_state["_sec2_stp_clamp_scale"] = float(_scale)
            st.session_state["_sec2_clamped_debt_out_yr"] = float(abs(_clamped_d_flow))
            # ------------------------------------------------------------------
            # Build Table 1 (_t3_df) from canonical post-clamp map
            # ------------------------------------------------------------------
            for _b in EXPOSURE_BUCKETS:
                _rng = _as_range(existing_plan_pct.get(_b, 0.0))
                _cur_mv = _cur_map[_b]
                _cur_pct = (_cur_mv / total_mf * 100.0) if total_mf > 0 else 0.0
                _net_stp_12m = _bucket_stp_final[_b]
                _after_mv = max(0.0, _cur_mv + _net_stp_12m)
                _after_denom = max(1.0, sum(max(0.0, _cur_map[x] + _bucket_stp_final[x]) for x in EXPOSURE_BUCKETS))
                _after_pct = (_after_mv / _after_denom) * 100.0
                if _after_pct < float(_rng["min"]):
                    _st_after = f"Below min ({_after_pct - float(_rng['min']):+.1f}%)"
                elif _after_pct > float(_rng["max"]):
                    _st_after = f"Above max ({_after_pct - float(_rng['max']):+.1f}%)"
                else:
                    _st_after = "Within range"
                _after_rows.append({
                    "Bucket": _b,
                    "Current ₹": round(_cur_mv, 0),
                    "Current %": round(_cur_pct, 1),
                    "Adjusted 12m STP ₹": round(_net_stp_12m, 0),
                    "After 12m ₹": round(_after_mv, 0),
                    "After 12m %": round(_after_pct, 1),
                    "Target Min %": round(float(_rng["min"]), 1),
                    "Target Max %": round(float(_rng["max"]), 1),
                    "Status": _st_after,
                })

            _t3_df = pd.DataFrame(_after_rows)
            _t3_tot = {col: "" for col in _t3_df.columns}
            _t3_tot["Bucket"] = "Total"
            for _col in ("Current ₹", "Adjusted 12m STP ₹", "After 12m ₹"):
                if _col in _t3_df.columns:
                    _t3_tot[_col] = round(float(pd.to_numeric(_t3_df[_col], errors="coerce").fillna(0.0).sum()), 0)
            for _col in ("Current %", "After 12m %", "Target Min %", "Target Max %"):
                if _col in _t3_df.columns:
                    _t3_tot[_col] = round(float(pd.to_numeric(_t3_df[_col], errors="coerce").fillna(0.0).sum()), 1)
            _t3_df = pd.concat([_t3_df, pd.DataFrame([_t3_tot])], ignore_index=True)

            # ------------------------------------------------------------------
            # RENDER Table 1 first (bucket-level Allocation table)
            # ------------------------------------------------------------------
            st.markdown(f"###### Projected 12-Month Allocation AFTER Recommended STP Changes — {person_scope}")
            if isinstance(_t3_df, pd.DataFrame) and not _t3_df.empty:
                ui.safe_dataframe(_t3_df, empty_message="No post-adjustment projection.")
            else:
                ui.safe_dataframe(pd.DataFrame(), empty_message="No post-adjustment projection.")

            # Breach note when Small Cap stays above Target Max even after zeroing STP.
            if isinstance(_t3_df, pd.DataFrame) and not _t3_df.empty and "Bucket" in _t3_df.columns:
                _sc_mask = _t3_df["Bucket"].astype(str).str.strip().str.lower() == "small cap"
                if _sc_mask.any():
                    _sc_row = _t3_df.loc[_sc_mask].iloc[0]
                    _sc_pct = float(_sc_row.get("After 12m %", 0.0) or 0.0)
                    _sc_max = float(_sc_row.get("Target Max %", 11.2) or 11.2)
                    if _sc_pct > _sc_max + 0.5:
                        st.caption(
                            "Note: Small Cap remains above its Target Max even with STP stopped; "
                            "SWP or rebalancing is required."
                        )
            # ------------------------------------------------------------------
            # Constrain fund-level STP legs to bucket budgets (post-clamp, post-rounding)
            # sum(fund Recommended STP ₹/yr per bucket) == bucket Adjusted 12m STP ₹
            # ------------------------------------------------------------------
            if (
                isinstance(_t2_df, pd.DataFrame)
                and not _t2_df.empty
                and "Bucket" in _t2_df.columns
            ):
                _t2_buckets = _t2_df["Bucket"].astype(str).str.strip()
                _rec_yr = pd.to_numeric(_t2_df.get("Recommended STP ₹/yr", 0.0), errors="coerce").fillna(0.0).copy()
                _rec_mo = pd.to_numeric(_t2_df.get("Recommended STP ₹/mo", 0.0), errors="coerce").fillna(0.0).copy()
                for _b, _budget in _bucket_stp_final.items():
                    _mask = _t2_buckets.str.lower() == _b.lower()
                    if not _mask.any():
                        continue
                    _n = int(_mask.sum())
                    if _budget <= 0:
                        _rec_yr.loc[_mask] = 0.0
                        _rec_mo.loc[_mask] = 0.0
                    else:
                        _b_sum = float(_rec_yr.loc[_mask].sum())
                        if _b_sum > 0:
                            _rec_yr.loc[_mask] = (_rec_yr.loc[_mask] * (_budget / _b_sum)).round(0)
                        else:
                            _rec_yr.loc[_mask] = round(_budget / max(1, _n), 0)
                        # Monthly rounded to 1000
                        _rec_mo.loc[_mask] = (_rec_yr.loc[_mask] / 12.0 / 1000.0).round(0) * 1000.0
                        # Ensure fund monthly sum == bucket monthly (add residual to largest fund)
                        _b_mo_target = round(_budget / 12.0 / 1000.0) * 1000.0
                        _fund_mo_sum = float(_rec_mo.loc[_mask].sum())
                        _residual = _b_mo_target - _fund_mo_sum
                        if _residual != 0 and _n > 0:
                            _largest_idx = _rec_yr.loc[_mask].idxmax()
                            _rec_mo.loc[_largest_idx] += _residual
                        _rec_yr.loc[_mask] = _rec_mo.loc[_mask] * 12.0

                _t2_df["Recommended STP ₹/mo"] = _rec_mo
                _t2_df["Recommended STP ₹/yr"] = _rec_yr
                if "Current STP ₹/mo" in _t2_df.columns:
                    _curr_mo2 = pd.to_numeric(_t2_df["Current STP ₹/mo"], errors="coerce").fillna(0.0)
                else:
                    _curr_mo2 = pd.Series(0.0, index=_t2_df.index)
                if "Change STP ₹/mo" in _t2_df.columns:
                    _t2_df["Change STP ₹/mo"] = (_rec_mo - _curr_mo2).round(0)
                if "Change STP ₹/yr" in _t2_df.columns:
                    _t2_df["Change STP ₹/yr"] = (_rec_yr - (_curr_mo2 * 12.0)).round(0)

            # ------------------------------------------------------------------
            # Total row recomputed directly from final rounded columns
            # ------------------------------------------------------------------
            if isinstance(_t2_df, pd.DataFrame) and not _t2_df.empty:
                _t2_df = _t2_df[_t2_df["Bucket"].astype(str).str.strip().str.lower() != "total"].copy()
                _t2_tot = {c: "" for c in _t2_df.columns}
                if "Person" in _t2_tot:
                    _t2_tot["Person"] = "Total"
                for _col in (
                    "Current STP ₹/mo",
                    "Recommended STP ₹/mo",
                    "Recommended STP ₹/yr",
                    "Change STP ₹/mo",
                    "Change STP ₹/yr",
                ):
                    if _col in _t2_df.columns:
                        _t2_tot[_col] = round(float(pd.to_numeric(_t2_df[_col], errors="coerce").fillna(0.0).sum()), 0)
                _t2_df = pd.concat([_t2_df, pd.DataFrame([_t2_tot])], ignore_index=True)

                # Sync Reason to reflect the final post-solve change instead of stale text.
                if "Reason" in _t2_df.columns and "Change STP ₹/mo" in _t2_df.columns:
                    for _i, _r in _t2_df.iterrows():
                        if str(_r.get("Person") or "").strip().lower() == "total":
                            continue
                        _chg = float(pd.to_numeric(_r.get("Change STP ₹/mo"), errors="coerce") or 0.0)
                        _rsn = str(_r.get("Reason") or "")
                        _bn2 = str(_r.get("Bucket") or "").strip()
                        if abs(_chg) >= 1.0:
                            _t2_df.at[_i, "Reason"] = (
                                f"Reconciled to 25% Debt floor ({_chg:+,.0f}/mo vs current; bucket budget applied)."
                            )
                        elif _bn2.lower() == "small cap" and _chg == 0:
                            _t2_df.at[_i, "Reason"] = "Small Cap above Target Max — STP stopped; SWP/rebalancing required."
                        elif "keep current STP" in _rsn or "trim " in _rsn or "add " in _rsn:
                            _t2_df.at[_i, "Reason"] = "No change to current STP (within bucket budget)."

            # ------------------------------------------------------------------
            # Fund-level STP Adjustment Recommendations — rendered AFTER Table 1
            # ------------------------------------------------------------------
            ui.safe_dataframe(_t2_df, empty_message="No STP adjustments needed.")



    if st.session_state.get("sec2_show_step3"):
        _ls_amt = float(st.session_state.get("sec2_lumpsum_amount", 0.0) or 0.0)
        _ls_person = str(st.session_state.get("sec2_lumpsum_person", "") or "").strip().lower()
        _ls_dur = max(1, int(st.session_state.get("sec2_lumpsum_duration_mo", 12) or 12))
        st.markdown(
            f"###### Step 3 · Lumpsum Deployment Planner — {_ls_person or person_scope} ({_ls_dur}m STP)"
        )

        # --- Prior deployment context banner ---
        _ls_ctx = get_lumpsum_context(_ls_person)
        if _ls_ctx["deployment_count"] > 0:
            st.info(
                f"📊 Prior deployments (last 365 days) for **{_ls_person}**: "
                f"₹{_ls_ctx['total_deployed_365d']:,.0f} total across {_ls_ctx['deployment_count']} deployment(s) "
                f"(₹{_ls_ctx['deployed_to_debt_arb_365d']:,.0f} Debt/Arbitrage, "
                f"₹{_ls_ctx['deployed_to_equity_365d']:,.0f} Equity/Hybrid). "
                f"Active STPs running: "
                + ", ".join(f"{b} ₹{v:,.0f}/mo" for b, v in _ls_ctx["active_stp_monthly_by_bucket"].items())
                or "none"
            )

        if _ls_amt <= 0:
            st.info("Enter a Lumpsum ₹ amount above 0 to compute the Debt/Arbitrage parking and STP plan.")
        else:
            import re as _re

            _code_to_person: dict[str, str] = {}
            for _tx in (mf_txs or []):
                _tp = str(_tx.get("person_name") or _tx.get("person") or "").strip().lower()
                _tc = str(_tx.get("scheme_code") or "").strip().upper()
                if _tp and _tc and _tc not in _code_to_person:
                    _code_to_person[_tc] = _tp
            for _se in (stp_entries or []):
                _sp = str(_se.get("person_name") or "").strip().lower()
                if not _sp:
                    continue
                for _ck in ("source_code", "dest_code"):
                    _sc_val = str(_se.get(_ck) or "").strip().upper()
                    if _sc_val and _sc_val not in _code_to_person:
                        _code_to_person[_sc_val] = _sp

            def _row_person(row: dict) -> str:
                p = str(row.get("person_name") or row.get("person") or row.get("owner") or "").strip().lower()
                if p:
                    return p
                sc = str(row.get("scheme_code") or "").strip().upper()
                return _code_to_person.get(sc, "")
            def _extract_amc(name: str) -> str:
                s = str(name or "").strip().lower()
                if not s:
                    return ""
                for key, canon in (
                    (("ppfas", "parag parikh"), "ppfas"),
                    (("icici",), "icici"),
                    (("hdfc",), "hdfc"),
                    (("kotak",), "kotak"),
                    (("axis",), "axis"),
                    (("sbi",), "sbi"),
                    (("mirae",), "mirae"),
                    (("nippon",), "nippon"),
                    (("uti",), "uti"),
                    (("dsp",), "dsp"),
                    (("motilal",), "motilal"),
                ):
                    if any(k in s for k in key):
                        return canon
                tok = _re.split(r"[-–—|]", s)[0].strip()
                return " ".join(tok.split()[:2])

            def _k(x: float) -> float:
                """Round to nearest ₹1,000."""
                return round(float(x or 0.0) / 1000.0) * 1000.0

            def _is_debt_arb(row: dict) -> bool:
                exp_b = str(_bucket_to_exposure(str(row.get("bucket") or "")) or "").lower()
                raw_b = str(row.get("bucket") or "").lower()
                name = str(row.get("scheme_name") or "").lower()
                return (
                    "debt" in exp_b
                    or "arbitrage" in exp_b
                    or "arbitrage" in raw_b
                    or "debt" in raw_b
                    or "arbitrage" in name
                )

            # Strict per-person rows only (never fall back to another person's holdings).
            _person_rows = [
                r for r in (rows or [])
                if not _ls_person or _row_person(r) == _ls_person
            ]

            _name_to_code: dict[str, str] = {}
            for r in (rows or []):
                sc = str(r.get("scheme_code") or "").strip().upper()
                nm = str(r.get("scheme_name") or "").strip().lower()
                if sc and nm:
                    _name_to_code[nm] = sc

            _person_codes = {
                str(r.get("scheme_code") or "").strip().upper()
                for r in _person_rows
                if str(r.get("scheme_code") or "").strip()
            }
            _src_stp_mo: dict[str, float] = {}
            _active_dest_names: set[str] = set()

            # Seed continuing STP outgo from stp_entries (exact keys: person_name, source_code, dest, amount).
            for _se in (stp_entries or []):
                _sp = str(_se.get("person_name") or "").strip().lower()
                if _ls_person and _sp and _sp != _ls_person:
                    continue
                _sc = str(_se.get("source_code") or "").strip().upper()
                _amt = max(0.0, float(_se.get("amount") or 0.0))
                if _sc and (not _person_codes or _sc in _person_codes):
                    _src_stp_mo[_sc] = _src_stp_mo.get(_sc, 0.0) + _amt
                _dn = str(_se.get("dest") or "").strip().lower()
                if _dn and _amt > 0:
                    _active_dest_names.add(_dn)

            # Layer saved overrides (matching code against selected person's holdings).
            for _ov_k, _ov_v in (_saved_stp_overrides or {}).items():
                if not isinstance(_ov_k, tuple) or not _ov_k:
                    continue
                _sc = str(_ov_k[0] or "").strip().upper()
                _amt = max(0.0, float(_ov_v or 0.0))
                if _sc and _sc in _person_codes:
                    _src_stp_mo[_sc] = _amt
                if len(_ov_k) >= 2 and _amt > 0:
                    _active_dest_names.add(str(_ov_k[1] or "").strip().lower())

            _adj_src_delta_mo: dict[str, float] = {}
            _adj_dest_rec_mo: dict[str, float] = {}
            _excluded_stp_set: set[str] = set()
            for _ar in (locals().get('stp_adj') or []):
                _ap = str(_ar.get("Person") or "").strip().lower()
                if _ls_person and _ap != _ls_person:
                    continue
                _src_nm = str(_ar.get("Source Fund") or "").strip().lower()
                _dst_nm = str(_ar.get("Dest Fund") or "").strip().lower()
                _chg_mo = float(_ar.get("Change STP ₹/mo") or 0.0)
                _rec_mo = max(0.0, float(_ar.get("Recommended STP ₹/mo") or 0.0))
                _sc = _name_to_code.get(_src_nm, "")
                if _sc:
                    _adj_src_delta_mo[_sc] = _adj_src_delta_mo.get(_sc, 0.0) + _chg_mo
                if _dst_nm and _dst_nm not in _excluded_stp_set:
                    _adj_dest_rec_mo[_dst_nm] = _rec_mo

            # --- Exclude funds closed for fresh SIP/STP inflows (e.g. Nasdaq 100 / overseas caps) ---
            _all_dest_candidates = sorted({
                str(_r.get("scheme_name") or "").strip()
                for _r in (_person_rows or [])
                if str(_r.get("scheme_name") or "").strip()
            })
            _default_excluded = [
                _nm for _nm in st.session_state.get("sec2_excluded_stp_funds", [])
                if _nm in _all_dest_candidates
            ]
            if not _default_excluded and not st.session_state.get("sec2_excluded_stp_init"):
                _default_excluded = [
                    _nm for _nm in _all_dest_candidates
                    if any(_k in _nm.lower() for _k in ("nasdaq 100", "nasdaq100", "fang+", "sp 500", "s&p 500"))
                ]
                st.session_state["sec2_excluded_stp_init"] = True
            _excluded_stp_funds = st.multiselect(
                "Exclude funds from additional SIP/STP (e.g., closed for fresh inflows)",
                options=_all_dest_candidates,
                default=_default_excluded,
                key="sec2_excluded_stp_funds",
                help="Deselected funds will be skipped when suggesting new or increased SIP/STP flows.",
            )
            _excluded_stp_set = {str(_x).strip().lower() for _x in (_excluded_stp_funds or [])}

            # --- Table 3A: Strict same-person Debt/Arbitrage parking with continuing STP ---
            _debt_candidates = []
            for _df in _person_rows:
                if not _is_debt_arb(_df):
                    continue
                _cur_mv = max(0.0, float(_df.get("market_value") or 0.0))
                if _cur_mv <= 0:
                    continue
                _sc = str(_df.get("scheme_code") or "").strip().upper()
                _base_out = _src_stp_mo.get(_sc, 0.0)
                _eff_out = max(0.0, _base_out + _adj_src_delta_mo.get(_sc, 0.0))
                if _eff_out <= 0:
                    continue
                _debt_candidates.append((_df, _sc, _cur_mv, _eff_out))

            _debt_buckets = [b for b in EXPOSURE_BUCKETS if "debt" in b.lower() or "arbitrage" in b.lower()]
            _debt_cur_mv = sum(float(actual_exp_mv.get(b, 0.0)) for b in _debt_buckets)
            _adj_flow_by_bucket: dict[str, float] = {}
            if "_t3_df" in locals() and _t3_df is not None and "Bucket" in _t3_df.columns and "Adjusted 12m STP ₹" in _t3_df.columns:
                for _, _r in _t3_df.iterrows():
                    _bn = str(_r.get("Bucket") or "")
                    if _bn and _bn != "Total":
                        _adj_flow_by_bucket[_bn] = float(_r.get("Adjusted 12m STP ₹") or 0.0) * (float(_ls_dur) / 12.0)
            _debt_existing_flow = sum(
                _adj_flow_by_bucket.get(b, float(_db_bucket_mo.get(b, 0.0) if "_db_bucket_mo" in locals() else 0.0) * _ls_dur)
                for b in _debt_buckets
            )
            _other_existing_flow = sum(
                _adj_flow_by_bucket.get(b, float(_db_bucket_mo.get(b, 0.0) if "_db_bucket_mo" in locals() else 0.0) * _ls_dur)
                for b in EXPOSURE_BUCKETS if b not in _debt_buckets
            )
            _debt_min_pct = sum(float(_as_range(existing_plan_pct.get(b, 0.0))["min"]) for b in _debt_buckets)
            _debt_max_pct = sum(
                float(_as_range(existing_plan_pct.get(b, 0.0)).get("max", _as_range(existing_plan_pct.get(b, 0.0))["min"]))
                for b in _debt_buckets
            )
            _debt_post_existing = _debt_cur_mv + _debt_existing_flow
            _proj_corpus_no_ls = max(1.0, float(total_mf or 0.0) + _debt_existing_flow + _other_existing_flow)
            _prior_min_deficit = max(0.0, (_debt_min_pct / 100.0) * _proj_corpus_no_ls - _debt_post_existing)
            _proj_corpus_with_ls = max(1.0, _proj_corpus_no_ls + _ls_amt)
            _debt_cap_mv = (_debt_max_pct / 100.0) * _proj_corpus_with_ls
            _debt_deficit_after_existing = max(0.0, _debt_cap_mv - _debt_post_existing)
            _debt_deficit_after_existing = _debt_deficit_after_existing
            _retained_debt_lumpsum = min(_ls_amt, _debt_deficit_after_existing)
            _excess_stp_pool_dur = max(0.0, _ls_amt - _retained_debt_lumpsum)
            _stp_pool_mo = _excess_stp_pool_dur / float(_ls_dur)

            # --- Phase 2: Route excess STP pool to Equity/Hybrid buckets within planned headroom ---
            _excess_pool = _excess_stp_pool_dur
            _new_flow_by_bucket: dict[str, float] = {b: 0.0 for b in EXPOSURE_BUCKETS}

            # Debt bucket receives the retained (debt-max-capped) lumpsum amount
            for _b in _debt_buckets:
                _new_flow_by_bucket[_b] = _retained_debt_lumpsum

            # Projected position before new STP deployment (current + existing flows over duration)
            _proj_before: dict[str, float] = {}
            for _b in EXPOSURE_BUCKETS:
                _cur_b = float(actual_exp_mv.get(_b, 0.0))
                _ex_flow_b = (
                    _adj_flow_by_bucket.get(
                        _b,
                        float(_db_bucket_mo.get(_b, 0.0) if "_db_bucket_mo" in locals() else 0.0) * _ls_dur,
                    )
                )
                _proj_before[_b] = _cur_b + _ex_flow_b

            # Allocate excess pool to non-debt buckets, capped at each bucket's planned max headroom
            _non_debt_buckets = [b for b in EXPOSURE_BUCKETS if b not in _debt_buckets]
            _unallocated_excess = 0.0
            if _excess_pool > 0 and _non_debt_buckets:
                _total_after = max(1.0, sum(_proj_before.values()) + _excess_pool)
                _max_additional: dict[str, float] = {}
                for _b in _non_debt_buckets:
                    _rng = _as_range(existing_plan_pct.get(_b, 0.0))
                    _max_pct = float(_rng.get("max", _rng["min"]))
                    _max_mv = (_max_pct / 100.0) * _total_after
                    _max_additional[_b] = max(0.0, _max_mv - _proj_before[_b])
                _total_max_additional = sum(_max_additional.values())
                if _total_max_additional > 0:
                    for _b in _non_debt_buckets:
                        if _max_additional[_b] <= 0:
                            continue
                        _share = _max_additional[_b] / _total_max_additional
                        _alloc = min(_excess_pool * _share, _max_additional[_b])
                        _new_flow_by_bucket[_b] = _alloc
                    _unallocated_excess = max(0.0, _excess_pool - sum(_new_flow_by_bucket[b] for b in _non_debt_buckets))
                else:
                    _unallocated_excess = _excess_pool

            # --- 25% cap on Gold lumpsum allocation ---
            _gold_alloc = _new_flow_by_bucket.get("Gold", 0.0)
            _total_nondebt_alloc = sum(_new_flow_by_bucket[b] for b in _non_debt_buckets)
            if _total_nondebt_alloc > 0 and _gold_alloc > 0.25 * _total_nondebt_alloc + 1.0:
                _gold_cap = 0.25 * _total_nondebt_alloc
                _excess_gold = _gold_alloc - _gold_cap
                _new_flow_by_bucket["Gold"] = _gold_cap
                # Re-distribute excess to other non-debt buckets pro-rata
                _other_buckets = [b for b in _non_debt_buckets if b != "Gold"]
                _other_alloc_sum = sum(_new_flow_by_bucket[b] for b in _other_buckets)
                if _other_alloc_sum > 0 and _excess_gold > 0:
                    for _b in _other_buckets:
                        if _new_flow_by_bucket[_b] <= 0:
                            continue
                        _share = _new_flow_by_bucket[_b] / _other_alloc_sum
                        _new_flow_by_bucket[_b] = round(_new_flow_by_bucket[_b] + _excess_gold * _share, 2)

            # --- 3A: Debt / Arbitrage parking & remaining balance ---
            _park_rows = []
            _total_eff_out = sum(x[3] for x in _debt_candidates) or 1.0
            for _df, _sc, _cur_mv, _eff_out in _debt_candidates:
                _df_nm = str(_df.get("scheme_name") or "").strip().lower()
                if _df_nm in _excluded_stp_set:
                    continue
                _share = _eff_out / _total_eff_out
                _alloc = _ls_amt * _share
                _stp_from_park = min(_alloc, _alloc * (_excess_stp_pool_dur / _ls_amt)) if _ls_amt > 0 else 0.0
                _rem_parked = max(0.0, _alloc - _stp_from_park)
                _park_rows.append({
                    "Person": _row_person(_df) or (_ls_person or person_scope),
                    "Debt / Arbitrage Fund": str(_df.get("scheme_name") or _sc),
                    "Current ₹": _k(_cur_mv),
                    "Continuing STP Outgo ₹/mo": _k(_eff_out),
                    f"Planned Outgo ({_ls_dur}m) ₹": _k(_eff_out * _ls_dur),
                    "Park Lumpsum ₹": _k(_alloc),
                    f"Remaining Parked ({_ls_dur}m) ₹": _k(_rem_parked),
                    "Share %": round(_share * 100.0, 1),
                    "Post-Parking ₹": _k(_cur_mv + _alloc),
                })
            st.markdown("###### Step 3A · Debt / Arbitrage Parking & Remaining Balance")
            if _park_rows:
                ui.safe_dataframe(pd.DataFrame(_park_rows), empty_message="No eligible Debt/Arbitrage funds.")
            else:
                st.info("No Debt/Arbitrage funds with active continuing STP outgo found for the selected person.")

            # --- 3B: Excess-only STP pool summary ---
            st.caption(
                f"Step 3B · Excess STP pool: ₹{_k(_excess_stp_pool_dur):,.0f} over {_ls_dur}m "
                f"(₹{_k(_stp_pool_mo):,.0f}/mo; Debt cap retained: ₹{_k(_retained_debt_lumpsum):,.0f} "
                f"incl. prior deficit ₹{_k(_prior_min_deficit):,.0f})."
            )
            _eq_targets = [
                {
                    "Person": _ls_person or person_scope,
                    "Source Bucket": "Debt & Arbitrage (Excess Only)",
                    f"Excess Pool ({_ls_dur}m) ₹": _k(_excess_stp_pool_dur),
                    "Suggested New STP ₹/mo": _k(_stp_pool_mo),
                    "Rule": f"Same-person, same-AMC, continuing STP only ({len(_excluded_stp_set)} excluded)" if _excluded_stp_set else "Same-person, same-AMC, continuing STP only",
                }
            ]
            ui.safe_dataframe(pd.DataFrame(_eq_targets), empty_message="No excess STP pool.")

            # --- 3C: Suggested bucket allocation after existing + excess STP ---
            st.markdown(f"###### Step 3C · Suggested Bucket Allocation After {_ls_dur}m STP")

            # Determine which buckets are fully excluded (all funds in bucket excluded from STP)
            _excluded_bucket_set: set[str] = set()
            for _b in EXPOSURE_BUCKETS:
                _bucket_funds = [
                    r for r in _person_rows
                    if str(r.get("bucket") or "") == _b
                    and float(r.get("market_value") or 0.0) > 0
                ]
                if _bucket_funds and all(
                    str(r.get("scheme_name") or "").strip().lower() in _excluded_stp_set
                    for r in _bucket_funds
                ):
                    _excluded_bucket_set.add(_b)

            _c3_rows = []
            _proj_totals = {}
            for _b in EXPOSURE_BUCKETS:
                _cur_b = float(actual_exp_mv.get(_b, 0.0))
                _ex_flow = (
                    _adj_flow_by_bucket.get(_b, float(_db_bucket_mo.get(_b, 0.0) if "_db_bucket_mo" in locals() else 0.0) * _ls_dur)
                )
                _new_flow = _new_flow_by_bucket.get(_b, 0.0)
                # If every fund in this bucket is excluded, do not suggest new STP into it
                if _b in _excluded_bucket_set:
                    _new_flow = 0.0
                _proj_b = max(0.0, _cur_b + _ex_flow + _new_flow)
                _proj_totals[_b] = _proj_b
                _rng = _as_range(existing_plan_pct.get(_b, 0.0))
                _c3_rows.append({
                    "Bucket": _b,
                    "Current ₹": _k(_cur_b),
                    f"Existing STP ({_ls_dur}m) ₹": _k(_ex_flow),
                    f"New / Net Lumpsum ({_ls_dur}m) ₹": _k(_new_flow),
                    f"Projected ({_ls_dur}m) ₹": _k(_proj_b),
                    "Target Min %": round(float(_rng.get("min", 0.0)), 1),
                    "Target Max %": round(float(_rng.get("max", 0.0)), 1),
                })
            _tot_proj = sum(_proj_totals.values()) or 1.0

            # --- Phase 3: Enforce planned min-max per bucket (clamp New flow if projected breaches max) ---
            for _r in _c3_rows:
                _pct = (_r[f"Projected ({_ls_dur}m) ₹"] / _tot_proj) * 100.0
                _rng = _as_range(existing_plan_pct.get(_r["Bucket"], 0.0))
                _min_pct = float(_rng.get("min", 0.0))
                _max_pct = float(_rng.get("max", _rng["min"]))
                if _max_pct > 0 and _pct > _max_pct + 0.5:
                    # Clamp New flow so projected % equals plan max
                    _target_mv = (_max_pct / 100.0) * _tot_proj
                    _allowed_new = max(0.0, _target_mv - (_r["Current ₹"] + _r[f"Existing STP ({_ls_dur}m) ₹"]))
                    _r[f"New / Net Lumpsum ({_ls_dur}m) ₹"] = _k(_allowed_new)
                    _r[f"Projected ({_ls_dur}m) ₹"] = _k(_r["Current ₹"] + _r[f"Existing STP ({_ls_dur}m) ₹"] + _allowed_new)
                _pct = (_r[f"Projected ({_ls_dur}m) ₹"] / _tot_proj) * 100.0
                _r[f"Projected ({_ls_dur}m) %"] = round(_pct, 1)
                if _pct < _min_pct - 0.5:
                    _r["Status"] = f"Below min ({_pct - _min_pct:+.1f}%)"
                elif _max_pct > 0 and _pct > _max_pct + 0.5:
                    _r["Status"] = f"Above max ({_pct - _max_pct:+.1f}%)"
                else:
                    _r["Status"] = "Within range"

            # Recompute totals after clamping
            _tot_proj = sum(_r[f"Projected ({_ls_dur}m) ₹"] for _r in _c3_rows) or 1.0
            for _r in _c3_rows:
                _pct = (_r[f"Projected ({_ls_dur}m) ₹"] / _tot_proj) * 100.0
                _r[f"Projected ({_ls_dur}m) %"] = round(_pct, 1)

            if _unallocated_excess > 0:
                st.info(
                    f"₹{_k(_unallocated_excess):,.0f} of the excess STP pool could not be deployed — "
                    "all Equity/Hybrid buckets are already at their planned maximum allocation."
                )
            ui.safe_dataframe(pd.DataFrame(_c3_rows), empty_message="No bucket projection available.")

            # --- 3D: Fund-level STP deployment suggestions ---
            st.markdown(f"###### Step 3D · Suggested Fund-Level STP Deployment ({_ls_dur}m)")
            _stp_fund_rows = []
            for _b in _non_debt_buckets:
                _bucket_new_flow = _new_flow_by_bucket.get(_b, 0.0)
                if _bucket_new_flow <= 0:
                    continue
                _bucket_funds = [
                    r for r in _person_rows
                    if str(r.get("bucket") or "") == _b
                    and float(r.get("market_value") or 0.0) > 0
                ]
                if not _bucket_funds:
                    # No actual fund in this bucket — add placeholder row (e.g., Gold Fund)
                    if _b == "Gold":
                        _stp_fund_rows.append({
                            "Person": _ls_person or person_scope,
                            "Bucket": "Gold",
                            "Scheme": "Gold Fund (placeholder)",
                            "Current ₹": _k(0.0),
                            "Excluded": "No",
                            f"Suggested STP ({_ls_dur}m) ₹": _k(_bucket_new_flow),
                            "Monthly STP ₹/mo": _k(_bucket_new_flow / _ls_dur),
                        })
                    continue
                _total_mv = sum(float(r.get("market_value") or 0.0) for r in _bucket_funds)
                for _rf in _bucket_funds:
                    _nm = str(_rf.get("scheme_name") or "").strip()
                    _is_excluded = _nm.lower() in _excluded_stp_set
                    _fmv = float(_rf.get("market_value") or 0.0)
                    if _is_excluded:
                        _fund_stp = 0.0
                    elif _total_mv > 0:
                        _fund_stp = _bucket_new_flow * (_fmv / _total_mv)
                    else:
                        _fund_stp = _bucket_new_flow / len(_bucket_funds)
                    _stp_fund_rows.append({
                        "Person": _row_person(_rf) or (_ls_person or person_scope),
                        "Bucket": _b,
                        "Scheme": _nm,
                        "Current ₹": _k(_fmv),
                        "Excluded": "Yes" if _is_excluded else "No",
                        f"Suggested STP ({_ls_dur}m) ₹": _k(_fund_stp),
                        "Monthly STP ₹/mo": _k(_fund_stp / _ls_dur),
                    })
            if _stp_fund_rows:
                ui.safe_dataframe(pd.DataFrame(_stp_fund_rows), empty_message="No fund-level STP suggestions.")
            else:
                st.info("No fund-level STP suggestions available (no excess STP pool or all eligible funds excluded).")

            # --- Record Deployment Section ---
            st.markdown("#### 📝 Record Lumpsum Deployment")
            _rec_c1, _rec_c2, _rec_c3, _rec_c4 = st.columns([0.25, 0.20, 0.25, 0.30])
            with _rec_c1:
                _rec_date = st.date_input(
                    "Deployment date",
                    value=date.today(),
                    key=f"sec2_rec_date_{_ls_person}",
                )
            with _rec_c2:
                _rec_amount = st.number_input(
                    "Amount ₹",
                    min_value=0.0,
                    value=float(_ls_amt),
                    step=10000.0,
                    key=f"sec2_rec_amount_{_ls_person}",
                )
            with _rec_c3:
                _rec_status = st.selectbox(
                    "Status",
                    ["planned", "deployed"],
                    index=1,
                    key=f"sec2_rec_status_{_ls_person}",
                )
            with _rec_c4:
                _rec_notes = st.text_input(
                    "Notes",
                    value="",
                    key=f"sec2_rec_notes_{_ls_person}",
                    help="Optional notes about this deployment",
                )
            st.markdown("")
            if st.button(
                "Record Deployment",
                key=f"sec2_rec_deploy_btn_{_ls_person}",
                use_container_width=True,
            ):
                _bucket_alloc = {r["Bucket"]: r.get("New / Net Lumpsum (₹)", 0.0) for r in _c3_rows}
                _fund_alloc = [
                    {
                        "scheme": r["Scheme"],
                        "bucket": r["Bucket"],
                        "current_mv": r["Current ₹"],
                        "stp_amount": r["Suggested STP (₹)"],
                        "excluded": r["Excluded"],
                    }
                    for r in _stp_fund_rows
                ]
                _stp_sched = {r["Bucket"]: r.get("Monthly STP ₹/mo", 0.0) for r in _c3_rows}
                _dep_id = save_lumpsum_deployment(
                    _ls_person,
                    str(_rec_date),
                    _rec_amount,
                    _ls_dur,
                    _bucket_alloc,
                    _fund_alloc,
                    _stp_sched,
                    _rec_status,
                    _rec_notes,
                )
                if _dep_id > 0:
                    st.success(f"Deployment recorded (₹{_rec_amount:,.0f}) for {_ls_person}!")
                else:
                    st.error("Failed to record deployment. Please try again.")

            # --- Prior Lumpsum Investments (last 365 days) ---
            with st.expander("📜 Prior Lumpsum Investments (Last 365 Days)", expanded=False):
                _prior_deps = load_lumpsum_deployments(_ls_person, days=365)
                if _prior_deps:
                    _dep_rows = []
                    for _d in _prior_deps:
                        _buck = _d.get("bucket_allocation") or {}
                        _buck_str = ", ".join(
                            f"{k}: ₹{v:,.0f}" for k, v in _buck.items() if v
                        ) or "—"
                        _dep_rows.append({
                            "Date": _d["deployment_date"],
                            "Amount ₹": _k(float(_d.get("amount", 0.0) or 0.0)),
                            "Duration (m)": _d.get("duration_months", 0),
                            "Bucket Allocation": _buck_str,
                            "Status": _d.get("status", "").title(),
                            "Notes": _d.get("notes") or "",
                        })
                    ui.safe_dataframe(
                        pd.DataFrame(_dep_rows),
                        empty_message="No prior deployments found.",
                    )
                else:
                    st.info("No lumpsum deployments recorded in the last 365 days.")

    # ===================================================================
    # Save Overall Plan — snapshot of Step 1 (tax harvesting + rebalancing),
    # Step 2 (STP advice) and Step 3 (lumpsum inputs) for later reference.
    # ===================================================================
    st.markdown("---")
    st.markdown("#### 💾 Save Overall Plan for Future Reference")
    st.caption(
        "Stores the currently displayed Step 1 / Step 2 / Step 3 advice as a dated snapshot "
        "you can reload under 'Load Overall Plan' instead of recalculating."
    )
    _sv_c1, _sv_c2, _sv_c3 = st.columns([0.34, 0.33, 0.33])
    with _sv_c1:
        _sv_plan_label = st.text_input(
            "Plan name",
            value=st.session_state.get("sec2_overall_plan_label", "My MF Plan"),
            key="sec2_overall_plan_label_input",
            help="Name to identify this saved plan.",
        )
        st.session_state["sec2_overall_plan_label"] = _sv_plan_label
    with _sv_c2:
        _sv_has_data = bool(
            st.session_state.get("sec2_step1_snapshot")
            or st.session_state.get("sec2_step2_snapshot")
            or float(st.session_state.get("sec2_lumpsum_amount", 0.0) or 0.0) > 0
        )
        st.markdown("")
        if st.button(
            "Save Overall Plan",
            key="sec2_save_overall_plan_btn",
            use_container_width=True,
            type="primary",
            disabled=not _sv_has_data,
            help="Saves the displayed Step 1 tax-harvest/rebalance plan, Step 2 STP advice and Step 3 lumpsum inputs.",
        ):
            _sv_plan_data = {
                "schema_version": 1,
                "saved_at": datetime.now(UTC).isoformat(),
                "person_scope": person_scope,
                "target_date": str(_target_date),
                "target_allocation": {
                    "eq_range": st.session_state.get("mf_eq_range"),
                    "debt_range": st.session_state.get("mf_debt_range"),
                    "gold_range": st.session_state.get("mf_gold_range"),
                    "within_eq_range": st.session_state.get("mf_within_eq_range"),
                    "existing_plan_pct": existing_plan_pct,
                    "existing_plan_pct_mid": existing_plan_pct_mid,
                    "is_valid_plan": bool(is_valid_plan),
                },
                "inputs": {
                    "lumpsum_amount": float(st.session_state.get("sec2_lumpsum_amount", 0.0) or 0.0),
                    "lumpsum_person": str(st.session_state.get("sec2_lumpsum_person", "") or "").strip().lower(),
                    "stp_duration_months": int(st.session_state.get("sec2_lumpsum_duration_mo", 12) or 12),
                },
                "context": {
                    "total_mf": float(total_mf or 0.0),
                    "actual_exp_mv": actual_exp_mv,
                    "actual_exp_pct": actual_exp_pct,
                    "existing_plan_pct": existing_plan_pct,
                    "existing_plan_pct_mid": existing_plan_pct_mid,
                    "is_valid_plan": bool(is_valid_plan),
                    "projected_exp_mv": projected_exp_mv,
                    "projected_exp_pct": projected_exp_pct,
                    "sip_monthly": float(_sip_monthly or 0.0),
                    "stp_monthly": float(_stp_monthly or 0.0),
                },
                "outputs": {
                    "step1": st.session_state.get("sec2_step1_snapshot") or {},
                    "step2": st.session_state.get("sec2_step2_snapshot") or {},
                    "step3": {
                        "retained_debt_lumpsum": float(_retained_debt_lumpsum)
                        if "_retained_debt_lumpsum" in locals()
                        else 0.0,
                        "excess_stp_pool_dur": float(_excess_stp_pool_dur)
                        if "_excess_stp_pool_dur" in locals()
                        else 0.0,
                        "stp_pool_mo": float(_stp_pool_mo) if "_stp_pool_mo" in locals() else 0.0,
                        "unallocated_excess": float(_unallocated_excess)
                        if "_unallocated_excess" in locals()
                        else 0.0,
                        "park_rows": _park_rows if "_park_rows" in locals() else [],
                        "c3_rows": _c3_rows if "_c3_rows" in locals() else [],
                        "eq_targets": _eq_targets if "_eq_targets" in locals() else [],
                        "stp_fund_rows": _stp_fund_rows if "_stp_fund_rows" in locals() else [],
                    },
                },
            }
            _sv_new_id = save_saved_plan(person_scope, _sv_plan_label, "full", _sv_plan_data)
            # Also persist the strategic target-allocation weights to the allocation-plan
            # store so "Use Existing Plan for Rebalancing" keeps working with this label.
            _sv_alloc_ok = True
            try:
                save_allocation_plan(person_scope, _sv_plan_label, existing_plan_pct)
            except Exception:  # noqa: BLE001
                _sv_alloc_ok = False
            if _sv_new_id > 0 and _sv_alloc_ok:
                st.success(
                    f"Overall plan '{_sv_plan_label}' saved for {person_scope}! "
                    "Load it anytime under 'Load Overall Plan' to view targets and advice without recalculating."
                )
                st.rerun()
            elif _sv_new_id > 0:
                st.warning(
                    f"Overall plan '{_sv_plan_label}' saved (advice + inputs), but target-allocation "
                    "weights could not be persisted."
                )
                st.rerun()
            else:
                st.error("Failed to save overall plan. Please try again.")
    with _sv_c3:
        st.markdown("")
        _sv_loaded = st.session_state.get("sec2_overall_plan_loaded")
        if st.button(
            "Clear saved plan & recalculate",
            key="sec2_clear_overall_plan_btn",
            use_container_width=True,
            disabled=not (
                st.session_state.get("sec2_step1_snapshot")
                or st.session_state.get("sec2_step2_snapshot")
                or _sv_loaded
            ),
            help="Drops the saved snapshot so the next render recomputes Step 1 / Step 2 from current data.",
        ):
            st.session_state.pop("sec2_step1_snapshot", None)
            st.session_state.pop("sec2_step2_snapshot", None)
            st.session_state.pop("sec2_overall_plan_loaded", None)
            st.success("Saved plan cleared. Next render recalculates from current data.")
            st.rerun()

    # ===================================================================
    # STAGE 2: Investor Profile & Context Inputs (MF-Only)
    # ===================================================================
    st.markdown("##### Stage 2: Investor Profile & Context")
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

    c_liq, c_goal = st.columns([0.35, 0.65])
    with c_liq:
        liquidity_buffer = st.number_input(
            "Liquidity / emergency buffer needed (₹ Lakh)",
            min_value=0.0,
            value=float(st.session_state.get("mf_liquidity_buffer", 0.0)),
            step=1.0,
            key="mf_liquidity_buffer",
        )
    with c_goal:
        goals_constraints = st.text_area(
            "Goals, constraints & notes",
            value=st.session_state.get("mf_goals_constraints", ""),
            height=68,
            placeholder="e.g. Maintain 75:25 Equity:Debt across family, maximize ₹1.25L LTCG exemption per PAN...",
            key="mf_goals_constraints",
        )

    drift_pct = {
        b: round(existing_plan_pct_mid.get(b, 0.0) - actual_exp_pct[b], 1)
        for b in EXPOSURE_BUCKETS
    }

    # ===================================================================
    # STAGE 3: AI Review of Existing Plan vs. Actual Exposure
    # ===================================================================
    st.markdown("##### Stage 3: AI Review of Existing Plan vs. Actual Exposure")
    if st.button("Ask AI to Review Existing Plan & Suggest Updates", key="get_ai_rec_btn",
                 type="primary", use_container_width=True):
        existing_plan_weights = dict(existing_plan_pct) if is_valid_plan else None
        suggested_exp, rationale, critique_dict, used_llm = _ai_recommend_allocation(
            int(age),
            risk,
            int(horizon),
            float(target_return),
            ctx,
            existing_plan=existing_plan_weights,
            actual_pct=actual_exp_pct,
            drift_pct=drift_pct,
            liquidity_buffer_lakh=float(liquidity_buffer),
            goals_notes=goals_constraints,
            total_mf=total_mf,
            family_plan=family_weights,
            target_ranges=existing_plan_pct_mid,
            sip_entries=sip_entries,
            stp_entries=stp_entries,
            sip_stp_flow=monthly_flow_by_bucket,
            projected_exp_mv=projected_exp_mv,
            projected_exp_pct=_db_projected_exp_pct if _saved_stp_overrides else projected_exp_pct,
            harvest_rows=harvest_rows,
            stp_adjustments=stp_adj,
        )
        mapped_fund_alloc = _exposure_to_fund_buckets(suggested_exp, cur_fund_bucket_mv)
        st.session_state["mf_target_allocation"] = mapped_fund_alloc
        st.session_state["mf_target_suggested_exp"] = suggested_exp
        st.session_state["mf_target_rationale"] = rationale
        st.session_state["mf_target_critique"] = critique_dict.get("critique", "")
        st.session_state["mf_target_used_llm"] = used_llm
        st.session_state["mf_target_existing_plan"] = existing_plan_weights or dict(existing_plan_pct)
        st.session_state["mf_target_actual_pct"] = actual_exp_pct
        st.success(("LLM-based" if used_llm else "Rule-based") + " plan review & recommendation generated.")

    suggested_exp = st.session_state.get("mf_target_suggested_exp")
    if not suggested_exp:
        return

    rationale = st.session_state.get("mf_target_rationale", "")
    critique = st.session_state.get("mf_target_critique", "")
    plan_pct = st.session_state.get("mf_target_existing_plan") or existing_plan_pct
    actual_pct = st.session_state.get("mf_target_actual_pct") or actual_exp_pct

    if critique:
        st.markdown("###### AI Critique of Your Existing Allocation Plan")
        st.info(critique)
    if rationale:
        st.markdown("###### Benchmark Glide-Path Note")
        st.write(rationale)
    st.caption(
        f"Method: {'LLM (copilot backend)' if st.session_state.get('mf_target_used_llm') else 'Deterministic rule-based glide path'}"
    )

    _sug_eq, sug_within_eq = _overall_to_two_tier(suggested_exp)
    _plan_eq, plan_within_eq = _overall_to_two_tier(plan_pct)
    _act_eq, act_within_eq = _overall_to_two_tier(actual_pct)

    comparison_rows = []
    for b in EXPOSURE_BUCKETS:
        actual_p = _range_midpoint(actual_pct.get(b, 0.0))
        plan_p = _range_midpoint(plan_pct.get(b, 0.0))
        suggested_p = _range_midpoint(suggested_exp.get(b, 0.0))
        suggested_amt = total_mf * suggested_p / 100.0 if total_mf else 0.0
        if b in eq_buckets:
            def _within_disp(v):
                r = _as_range(v)
                if r["min"] == r["max"]:
                    return f"{r['min']:.1f}%"
                return f"{r['min']:.0f}–{r['max']:.0f}%"
            within_cmp = f"{_within_disp(act_within_eq[b])} / {_within_disp(plan_within_eq[b])} / {_within_disp(sug_within_eq[b])}"
        else:
            within_cmp = "— (Debt Sleeve)"
        # Plan range display
        plan_r = _as_range(plan_pct.get(b, 0.0))
        plan_range_disp = f"{plan_r['min']:.0f}–{plan_r['max']:.0f}%" if plan_r["min"] != plan_r["max"] else f"{plan_r['min']:.1f}%"
        comparison_rows.append({
            "Exposure Bucket": b,
            "Within-Eq (Act/Plan/AI)": within_cmp,
            "Actual Overall %": round(actual_p, 1),
            "Plan Overall %": plan_range_disp,
            "AI Overall %": round(suggested_p, 1),
            "AI Suggested ₹": round(suggested_amt, 0),
            "Change vs. Plan %": round(suggested_p - plan_p, 1),
            "Drift vs. Actual %": round(suggested_p - actual_p, 1),
        })
    st.markdown("###### 3-Way Comparison: Actual vs. Existing Plan vs. AI Suggested")
    ui.safe_dataframe(pd.DataFrame(comparison_rows), empty_message="No exposure data.")

    b1, b2 = st.columns(2)
    with b1:
        if st.button("Adopt AI Suggested Plan for Rebalancing", key="adopt_ai_plan_btn", use_container_width=True):
            st.session_state["mf_target_allocation"] = _exposure_to_fund_buckets(
                suggested_exp, cur_fund_bucket_mv
            )
            st.success("AI suggested exposure plan mapped and adopted for Tab 4 Rebalancing!")
    with b2:
        ai_plan_label = st.text_input(
            "Plan name",
            value=st.session_state.get(f"mf_ai_plan_label_{person_scope}", "Default"),
            key=f"mf_ai_plan_label_input_{person_scope}",
            help="Name for this saved AI plan",
        )
        st.session_state[f"mf_ai_plan_label_{person_scope}"] = ai_plan_label
        if st.button("Overwrite Saved Existing Plan with AI Suggestion", key="overwrite_plan_btn", use_container_width=True):
            try:
                save_allocation_plan(person_scope, ai_plan_label, suggested_exp, datetime.now(UTC).isoformat())
            except TypeError:
                save_allocation_plan(person_scope, ai_plan_label, suggested_exp)
            st.session_state["mf_target_allocation"] = _exposure_to_fund_buckets(
                suggested_exp, cur_fund_bucket_mv
            )
            st.success(f"Saved existing exposure plan updated for {person_scope}!")
            st.rerun()

    # Store current person selection for change detection on next rerun
    st.session_state["mf_prev_selected_persons"] = _selected_persons


BUCKET_INDEX_PROXY = {
    "Large Cap": ["NIFTY100TRI", "NIFTY50TRI"],
    "Mid Cap": ["NIFTYMIDCAP150TRI", "NIFTY500TRI"],
    "Small Cap": ["NIFTYSMALLCAP250TRI", "NIFTY500TRI"],
    "International": [],
    "Debt": [],
}
HORIZON_YEARS = {"3Y": 3, "5Y": 5, "7Y": 7, "Max available": None}


def _cached_nav_series(
    code: str, isin: str | None = None
) -> list[tuple[str, float]]:
    """Read cached AMFI NAV history for a scheme (offline, no network),
    resolving short RTA stub series to their full 6-digit AMFI history.

    When ``code`` itself carries little or no cache, the scheme's ISIN is
    resolved to its canonical AMFI scheme code (``isin -> amfi_scheme_code``)
    and that code's cache is used instead — so KFintech stub / product codes
    still surface their NAV history instead of ``—``.
    """
    try:
        svc = MFDataService(provider="mfapi")
        hist = svc.cached_nav_history(code) or []
        if len(hist) < 30 and isin:
            amfi = svc.resolve_amfi_code(isin, None)
            if amfi and amfi != code:
                hist2 = svc.cached_nav_history(amfi) or []
                if len(hist2) > len(hist):
                    hist = hist2
        if len(hist) > 5:
            return hist
        if len(hist) >= 1:
            ref_dt, ref_nav = hist[-1]
            for cand in svc.cached_scheme_codes() or []:
                if cand == code:
                    continue
                cand_hist = svc.cached_nav_history(cand) or []
                if len(cand_hist) > 5:
                    for d, n in cand_hist:
                        if d == ref_dt and abs(float(n) - float(ref_nav)) < 1e-4:
                            return cand_hist
        return hist
    except Exception:  # noqa: BLE001
        return []


def _load_nav_series_map_uncached(
    codes: list[str], isin_by_code: dict[str, str] | None = None
) -> dict[str, list]:
    """Load cached NAV series per scheme code, falling back to local disk cache / mfapi.in."""
    import json
    import urllib.request
    from pathlib import Path

    isin_by_code = isin_by_code or {}
    cache_dir = Path("data/nav_cache")
    out: dict[str, list] = {}
    for c in codes:
        try:
            s = _cached_nav_series(c, isin_by_code.get(c))
        except Exception:  # noqa: BLE001
            s = None
        if not s or len(s) < 30:
            c_str = str(c).strip()
            disk_file = cache_dir / f"{c_str}.json"
            disk_series = []
            if disk_file.exists():
                try:
                    disk_series = json.loads(disk_file.read_text())
                except Exception:
                    disk_series = []
            if len(disk_series) < 30 and c_str.isdigit():
                try:
                    url = f"https://api.mfapi.in/mf/{c_str}"
                    with urllib.request.urlopen(url, timeout=10) as resp:
                        payload = json.loads(resp.read().decode("utf-8"))
                    parsed = []
                    for item in payload.get("data", []):
                        parts = str(item.get("date", "")).split("-")
                        if len(parts) == 3:
                            parsed.append((f"{parts[2]}-{parts[1]}-{parts[0]}", float(item["nav"])))
                    if len(parsed) >= 30:
                        parsed.sort(key=lambda x: x[0])
                        cache_dir.mkdir(parents=True, exist_ok=True)
                        disk_file.write_text(json.dumps(parsed))
                        disk_series = parsed
                except Exception:
                    pass
            if len(disk_series) > len(s or []):
                s = disk_series
        out[c] = s or []
    return out


@st.cache_data(max_entries=64)
def _cached_nav_series_map(
    codes: tuple[str, ...],
    isin_items: tuple[tuple[str, str], ...],
    person_id: int | None,
    include_closed: bool,
    include_switches: bool,
    as_of_date: str | None,
    db_mtime: int | None,
    nav_cache_mtime: int | None,
) -> dict[str, list]:
    return _load_nav_series_map_uncached(list(codes), dict(isin_items))


def _load_nav_series_map(
    codes: list[str],
    isin_by_code: dict[str, str] | None = None,
    *,
    person_id: int | None = None,
    include_closed: bool = True,
    include_switches: bool = True,
    as_of_date=None,
    db_path: str | None = None,
) -> dict[str, list]:
    from app.mf_ui import _mf_cache_inputs

    db_mtime, nav_cache_mtime, _source_stamp = _mf_cache_inputs(
        "data/mf", db_path
    )
    return _cached_nav_series_map(
        tuple(str(code) for code in codes),
        tuple(sorted((str(code), str(isin)) for code, isin in (isin_by_code or {}).items())),
        person_id,
        include_closed,
        include_switches,
        str(as_of_date)[:10] if as_of_date is not None else None,
        db_mtime,
        nav_cache_mtime,
    )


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
        if not r.get("bucket"):
            continue
        cur_bucket_mv[r["bucket"]] += r["market_value"]
    cur_bucket_pct = {b: (cur_bucket_mv[b] / total_mv * 100) if total_mv else 0.0 for b in BUCKETS}

    if "mf_bw" not in st.session_state:
        src = st.session_state.get("mf_target_allocation") or cur_bucket_pct
        st.session_state["mf_bw"] = {b: float(src.get(b, 0.0)) for b in BUCKETS}
    bw = st.session_state["mf_bw"]

    st.markdown("##### Tweak allocation (bucket weights must total 100%)")
    cols = st.columns(len(BUCKETS))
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
                "bucket": r["bucket"] or "Unmapped",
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
        if not r.get("bucket"):
            continue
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
        # Process buckets in drift order — most overweight bucket gets first
        # dibs on the LTCG exemption pool. Within each bucket, lots are sold
        # FIFO (earliest purchased first) per Indian tax rules.
        sorted_overweight = sorted(overweight_buckets, key=lambda b: cur_bucket_pct[b] - float(alloc.get(b, 0)), reverse=True)
        headroom = LTCG_EXEMPTION
        plan_b = []
        for b in sorted_overweight:
            if headroom <= 0:
                break
            bucket_candidates = [l for l in candidates if l["bucket"] == b]
            bucket_candidates.sort(key=lambda l: l.get("lot_date") or "")
            bucket_used = 0.0
            for lot in bucket_candidates:
                if bucket_used >= headroom:
                    break
                gain = lot["gain_if_redeemed"]
                if gain <= 0:
                    continue
                space = headroom - bucket_used
                if gain <= space:
                    units = lot["units"]
                    bucket_used += gain
                else:
                    units = round(lot["units"] * space / gain, 4) if gain > 0 else 0.0
                    bucket_used = headroom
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
            headroom -= bucket_used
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


def _legacy_summary_values(
    ctx: AppContext,
    include_closed: bool = True,
    include_switches: bool = False,
    include_charges: bool = False,
    as_of_date=None,
) -> dict:
    """Canonical MF Value / Invested / Gain / MF XIRR for the top banner."""
    from app.mf_ui import cached_mf_xirr
    from app.pages.portfolio import _mf_scope

    _mf, _nav_by_scheme, mf_txs, _folder = _mf_scope(ctx)
    if not _mf.get("has_mf_data"):
        return {"mf_val": 0.0, "mf_inv": 0.0, "gain": 0.0, "xirr": None,
                "has_data": False}
    target_date = (
        as_of_date
        or getattr(ctx.filters, "end_date", None)
        or date.today()
    )
    scheme_rows_options = {}
    if not include_closed:
        scheme_rows_options["include_closed"] = False
    if include_switches:
        scheme_rows_options["include_switches"] = True
    if include_charges:
        scheme_rows_options["include_charges"] = True
    if as_of_date is not None:
        scheme_rows_options["as_of_date"] = target_date
    _rows, _nav2, _gains, total_cost, total_mv, _txs = _scheme_rows(
        ctx, **scheme_rows_options
    )
    return pp_perf.compute_canonical_mf_summary(
        rows=_rows,
        mf_txs=(_txs or mf_txs or []),
        nav_series_loader=lambda codes, isins: _load_nav_series_map(
            codes,
            isins,
            person_id=getattr(ctx.filters, "person_id", None),
            include_closed=include_closed,
            include_switches=include_switches,
            as_of_date=target_date,
            db_path=ctx.xirr_db_path,
        ),
        fallback_portfolio_xirr=lambda txs, mv: _portfolio_xirr(
            txs,
            mv,
            person_id=getattr(ctx.filters, "person_id", None),
            as_of_date=target_date,
            include_closed=include_closed,
            include_switches=include_switches,
            include_charges=include_charges,
            db_path=ctx.xirr_db_path,
        ),
        as_of_date=target_date,
        total_cost_override=total_cost,
        total_mv_override=total_mv,
        person_id=getattr(ctx.filters, "person_id", None),
        include_closed=include_closed,
        include_switches=include_switches,
        include_charges=include_charges,
        xirr_calculator=lambda txs, navs, **kwargs: cached_mf_xirr(
            txs, navs, db_path=ctx.xirr_db_path, **kwargs
        ),
    )


def _mf_documentation_path() -> Path:
    """Path to the Mutual Funds (MF) feature documentation."""
    return Path(__file__).resolve().parents[2] / "docs" / "MUTUAL_FUNDS.md"


def _render_documentation() -> None:
    """Render the MF feature documentation (docs/MUTUAL_FUNDS.md) on this page."""
    with st.expander("Mutual Funds (MF) — Documentation", expanded=False):
        path = _mf_documentation_path()
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            st.caption(f"Documentation file not found: {path}")
            return
        st.markdown(text)


def render(ctx: AppContext) -> None:
    # Session-state recalculation version.  Incremented when the user clicks
    # "Recalculate MF Analytics" — invalidates all MF @st.cache_data caches so
    # computations run once with fresh data, instead of re-running on every
    # page load.  Data-change invalidation (source file mtime, db mtime, nav
    # cache mtime) still happens automatically via the cache keys.
    if "mf_recalc_version" not in st.session_state:
        st.session_state["mf_recalc_version"] = 0
    recalc_version = st.session_state["mf_recalc_version"]

    # Manual recalculation control: computations are cached and only re-run
    # when source data changes (statement files, db, nav cache mtime) OR when
    # the user clicks "Recalculate MF Analytics" below.  Nothing is computed
    # in real-time on every page load.
    col_btn, col_info = st.columns([1, 4])
    with col_btn:
        if st.button("🔄 Recalculate MF Analytics", key="mf_recalc_btn",
                     help="Clear all MF caches and recompute XIRR, benchmark XIRR, alpha, and analytics from fresh data.  Use this after uploading new statements or when you want fresh NAV-based values."):
            st.cache_data.clear()
            st.session_state["mf_recalc_version"] = st.session_state.get("mf_recalc_version", 0) + 1
            st.rerun()
    with col_info:
        st.caption(f"MF cache version: {st.session_state['mf_recalc_version']} · caches invalidate automatically when statement files, xirr DB, or NAV cache change.")
    """Entry point for the Mutual Funds Annual Review & Rebalancing page."""
    _render_documentation()

    # ---- Top-level Profile / Person filter (mirrors Page 2 Direct Equity) ----
    # Read-only: distinct people from data/xirr.sqlite3; no DB writes.
    from app.mf_ui import _mf_cache_inputs

    db_mtime, nav_cache_mtime, _source_stamp = _mf_cache_inputs(
        "data/mf", ctx.xirr_db_path
    )
    people = _load_mf_people(
        ctx.xirr_db_path,
        getattr(ctx.filters, "person_id", None),
        True,
        True,
        ctx.filters.end_date,
        db_mtime,
        nav_cache_mtime,
        recalc_version=recalc_version,
    )

    st.markdown("### Mutual Funds")
    # ---- Person selection: multiselect for multi-person plan building ---
    # st.multiselect is the robust way to handle multi-select in Streamlit
    # (checkboxes with keys/columns are fragile due to widget identity issues).
    from app.mf_ui import _mf_cache_inputs

    db_mtime, nav_cache_mtime, _source_stamp = _mf_cache_inputs(
        "data/mf", ctx.xirr_db_path
    )
    people = _load_mf_people(
        ctx.xirr_db_path,
        getattr(ctx.filters, "person_id", None),
        True,
        True,
        ctx.filters.end_date,
        db_mtime,
        nav_cache_mtime,
        recalc_version=recalc_version,
    )

    _mf_all_persons = sorted({name for _pid, name in people})
    if not _mf_all_persons:
        _mf_all_persons = ["Deepak", "Reema"]

    # Initialize session state on first load — select ALL persons so that
    # multi-person saved plans (scope "Deepak + Reema") match correctly.
    if "mf_selected_persons" not in st.session_state:
        st.session_state["mf_selected_persons"] = list(_mf_all_persons)

    _default_selected = [
        p for p in st.session_state["mf_selected_persons"] if p in _mf_all_persons
    ] or [_mf_all_persons[0]]

    _mf_selected_persons = st.multiselect(
        "Select Person(s)",
        options=_mf_all_persons,
        default=_default_selected,
        key="mf_selected_persons_multiselect",
        help="Select one or more persons to build an aggregated plan.",
    )

    # Ensure at least one person is selected
    if not _mf_selected_persons:
        st.warning("Select at least one person.")
        _mf_selected_persons = [_mf_all_persons[0]]

    st.session_state["mf_selected_persons"] = _mf_selected_persons

    # Determine the scope name for save/load/display purposes:
    # - Single person → that person's name
    # - All persons selected → "All people"
    # - Multiple but not all → joined names like "Deepak + Reema"
    _all_selected = set(_mf_selected_persons) == set(_mf_all_persons)
    _sorted_persons = sorted(_mf_selected_persons)
    if len(_sorted_persons) == 1:
        _mf_selected_person_name = _sorted_persons[0]
    elif _all_selected:
        _mf_selected_person_name = "All people"
    else:
        _mf_selected_person_name = " + ".join(_sorted_persons)
    _mf_selected_person_name = _normalize_person_scope(_mf_selected_person_name)
    st.session_state["mf_person_scope_name"] = _mf_selected_person_name

    # Single person → scoped ctx; multiple → aggregation of selected persons
    _mf_selected_person_id = None
    if len(_mf_selected_persons) == 1:
        # Look up person_id from people list
        for _pid, _pname in people:
            if _pname == _mf_selected_persons[0]:
                _mf_selected_person_id = _pid
                break

    st.caption(
        f"Profile: {_mf_selected_person_name} · MF tables, folios, XIRR and cache keys "
        "scoped to the selected person(s) (read-only; data/xirr.sqlite3 is not written)."
    )

    # Person-scoped context: every MF table / folio / XIRR / cache key on this
    # page follows the selected profile immediately.
    ctx = _mf_profile_context(ctx, _mf_selected_person_id, _mf_selected_person_name)

    from app.components.mf_advisor import render_mf_advisor
    render_mf_advisor(ctx)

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


# ---------------------------------------------------------------------------
# Section 1b: Personal Holding Performance, Calendar Returns & Risk Analytics
# ---------------------------------------------------------------------------

def _fmt_opt_pct(v) -> str:
    if v is None:
        return "—"
    try:
        fv = float(v)
        if fv > 150.0 or fv < -95.0:
            return "—"
        return f"{fv:.2f}%"
    except (TypeError, ValueError):
        return "—"

def _fmt_opt_signed_pct(v) -> str:
    """Format a decimal fraction as a signed percent (or None -> '—')."""
    if v is None:
        return "—"
    try:
        return f"{float(v) * 100:+.1f}%"
    except (TypeError, ValueError):
        return "—"


def _fmt_inr_l_cr(amount) -> str:
    """Indian Rupee in L / Cr (whole-rupee below 1 lakh)."""
    try:
        v = float(amount)
    except (TypeError, ValueError):
        return "—"
    if v >= 1e7:
        return f"₹{v / 1e7:.2f} Cr"
    if v >= 1e5:
        return f"₹{v / 1e5:.2f} L"
    return _format_inr(v)


def _fmt_ltcg_free(value, pct) -> str:
    """'₹2.45 Cr (89%)' style LTCG/load-free cell; None -> '—'."""
    if value is None:
        return "—"
    try:
        v = float(value)
    except (TypeError, ValueError):
        return "—"
    try:
        p = float(pct)
    except (TypeError, ValueError):
        p = 0.0
    return f"{_fmt_inr_l_cr(v)} ({p:.0f}%)"


def _fmt_next_unlock(unlock_date, unlock_value) -> str:
    """'14 Jan 2027 (₹18.4 L)' or '100% Unlocked'; None -> '—'."""
    if unlock_date is None:
        return "100% Unlocked"
    try:
        d = unlock_date if isinstance(unlock_date, date) else date.fromisoformat(
            str(unlock_date)[:10])
    except (TypeError, ValueError):
        return "—"
    return f"{d:%d %b %Y} ({_fmt_inr_l_cr(unlock_value)})"


def _fmt_min_max(min_val, max_val) -> str:
    """'+4.2% / +24.8%' rolling-window min/max; None -> '—'."""
    if min_val is None or max_val is None:
        return "—"
    try:
        mn = float(min_val) * 100
        mx = float(max_val) * 100
    except (TypeError, ValueError):
        return "—"
    return f"{mn:+.1f}% / {mx:+.1f}%"


def _year_partial(txs, series, Y) -> bool:
    """True if the scheme's first purchase falls mid-year ``Y``."""
    f = pp_perf.first_purchase_date(txs)
    if f is None:
        return False
    start = date(Y, 1, 1)
    if f <= start:
        return False
    dates = ([d for d, _ in pp_perf.normalise_nav_series(series or [])]
             + [t["date"] for t in (txs or [])])
    if not dates:
        return False
    T = max(dates)
    end = date(Y, 12, 31) if Y < T.year else T
    return f <= end


_RISK_KEY_MAP = {
    "Annualized Return": "annualized_return",
    "Volatility": "volatility",
    "Max Drawdown": "max_drawdown",
    "Current Drawdown": "current_drawdown",
    "Sharpe": "sharpe",
    "Sortino": "sortino",
}


def _risk_cell(risk: dict | None, key: str) -> str:
    """Format one risk_metrics cell for the Drawdowns & Risk Ratios table."""
    if not risk:
        return "—"
    v = risk.get(_RISK_KEY_MAP.get(key, key))
    if key == "Max Drawdown":
        if isinstance(v, dict):
            val = v.get("max_drawdown")
            if val is None:
                return "—"
            cell = f"{float(val) * 100:.1f}%"
            if v.get("peak_date"):
                cell += f" ({v['peak_date']} → {v['trough_date']})"
            return cell
        if v is None:
            return "—"
        return f"{float(v) * 100:.1f}%" 
    if key in ("Annualized Return", "Volatility", "Current Drawdown"):
        if v is None:
            return "—"
        return f"{v * 100:.1f}%"
    if v is None:
        return "—"
    return f"{v:.2f}"


def _render_personal_performance_section(ctx: AppContext, rows: list[dict] | None,
                                         mf_txs: list | None) -> None:
    """Section 1b: strictly personal holding performance, calendar returns
    and risk analytics (user transaction ledger + daily NAVs only)."""
    st.markdown(
        "##### 2 · Personal Holding Performance, Calendar Returns & Risk Analytics"
    )
    # Only currently held schemes (positive units, market value and
    # market-value weight) participate in this section. Redeemed /
    # switched-out schemes (e.g. ABSL Focused Fund, FTI STIP) must not
    # dilute the personal XIRR / risk metrics.
    rows = _active_holding_rows(rows)
    target_as_of = ctx.filters.end_date or date.today()
    if not isinstance(target_as_of, date):
        target_as_of = date.fromisoformat(str(target_as_of)[:10])
    codes: list[str] = []
    for r in (rows or []):
        c = r.get("scheme_code")
        if c and c not in codes:
            codes.append(c)
    # scheme_code -> ISIN map from the transaction ledger so series lookups can
    # fall back to `isin -> amfi_scheme_code` when a code lacks cached NAVs.
    isin_by_code: dict[str, str] = {}
    for t in (mf_txs or []):
        c = t.get("scheme_code") if isinstance(t, dict) else getattr(t, "scheme_code", None)
        i = t.get("isin") if isinstance(t, dict) else getattr(t, "isin", None)
        if c and i and str(c).strip() and str(i).strip() and c not in isin_by_code:
            isin_by_code[str(c).strip()] = str(i).strip()
    nav_cache_scope = {
        "person_id": ctx.filters.person_id,
        "include_closed": False,
        "include_switches": True,
        "as_of_date": target_as_of,
        "db_path": ctx.xirr_db_path,
    }
    series_by = _load_nav_series_map(codes, isin_by_code, **nav_cache_scope)
    # Normalise NAV series into (date, nav) tuples for the analytics layer.
    series_by = {
        c: [
            (d, nav) for d, nav in pp_perf.normalise_nav_series(s)
            if d <= target_as_of
        ]
        for c, s in series_by.items()
    }

    # Fallback: if a raw CAMS/KFintech code (e.g. PPLFGZ, PP001ZG, PPAFDG) had no cached NAV
    # series by code/ISIN, resolve its AMFI scheme code via known aliases + scheme-name lookup
    # so trailing 1Y/2Y/3Y/5Y/7Y XIRRs have full multi-year historical NAVs.
    known_amfi_map = {
        "PPLFGZ": ("143269", "INF879O01068"),   # Parag Parikh Liquid Fund - Direct Plan - Growth
        "PP001ZG": ("122639", "INF879O01027"),  # Parag Parikh Flexi Cap Fund - Direct Plan - Growth
        "PPAFDG": ("152109", "INF879O01225"),   # Parag Parikh Arbitrage Fund - Direct Plan - Growth
    }
    row_by_code = {str(r.get("scheme_code") or ""): r for r in (rows or []) if r.get("scheme_code")}
    for c in codes:
        if len(series_by.get(c) or []) >= 2:
            continue
        cu = str(c).strip().upper()
        r_info = row_by_code.get(str(c)) or {}
        s_name = str(r_info.get("scheme_name") or "").strip()
        resolved_series = []

        # A) Direct alias map (code + ISIN)
        if cu in known_amfi_map:
            amfi_c, isin_c = known_amfi_map[cu]
            extra = _load_nav_series_map(
                [amfi_c], {amfi_c: isin_c}, **nav_cache_scope
            ).get(amfi_c) or []
            resolved_series = pp_perf.normalise_nav_series(extra)

        # B) Name-based AMFI lookup (expanding abbreviations like LF -> Liquid Fund)
        if not resolved_series and s_name:
            try:
                import mf.data as mf_data
                expanded = (
                    s_name.replace(" LF ", " Liquid Fund ")
                    .replace(" Pl ", " Plan ")
                    .replace(" Dir ", " Direct ")
                )
                for fn_name in ("resolve_amfi_scheme_code", "resolve_amfi_code", "search_amfi_code", "find_scheme_code"):
                    fn = getattr(mf_data, fn_name, None)
                    if callable(fn):
                        amfi_c = fn(expanded) or fn(s_name)
                        if amfi_c and str(amfi_c) != str(c):
                            extra = _load_nav_series_map(
                                [str(amfi_c)], isin_by_code, **nav_cache_scope
                            ).get(str(amfi_c)) or []
                            resolved_series = pp_perf.normalise_nav_series(extra)
                            if resolved_series:
                                break
            except Exception:
                pass

        if not resolved_series and float(r_info.get("nav") or 0) > 0:
            resolved_series = [(target_as_of, float(r_info["nav"]))]
        if resolved_series:
            series_by[c] = resolved_series
    # Restrict the transaction ledger to the active (held) schemes so
    # redeemed / switched-out schemes (e.g. ABSL Focused Fund, FTI
    # STIP) do not distort the portfolio XIRR / risk metrics.
    tx_code_set = {str(c).strip() for c in codes if c is not None}
    def _tx_code(t):
        c = t.get("scheme_code") if isinstance(t, dict) else getattr(t, "scheme_code", None)
        return str(c).strip() if c is not None else ""
    active_txs = [t for t in (mf_txs or []) if _tx_code(t) in tx_code_set]
    tx_by = pp_perf.txs_by_scheme(active_txs)

    # Benchmark (PME) series per scheme, keyed by scheme code (for rolling
    # returns benchmark hit-rate and Tab 1 PME/alpha).
    _as_of = target_as_of
    benchmark_by_scheme: dict[str, list[tuple[date, float]]] = {}
    buckets_by_scheme: dict[str, str] = {}
    for r in (rows or []):
        code = r.get("scheme_code")
        bucket = r.get("bucket")
        if not code or not bucket:
            continue
        buckets_by_scheme[str(code)] = bucket
        sch_tx = tx_by.get(code, [])
        sch_nav = series_by.get(code) or []
        tx_start = min((t["date"] for t in sch_tx), default=_as_of)
        nav_start = sch_nav[0][0] if sch_nav else tx_start
        start = min(tx_start, nav_start)
        bench = pp_perf.load_benchmark_series(
            bucket, start, _as_of, market_db_path=ctx.market_db_path)
        benchmark_by_scheme[str(code)] = bench or []

    summary = pp_perf.personal_performance_summary(
        active_txs, series_by, codes=codes,
        benchmark_series_by_scheme=benchmark_by_scheme)
    port = summary["portfolio"]
    total_mv = sum(float(r.get("market_value") or 0) for r in (rows or []))

    # Pooled Total / Portfolio XIRR over ALL transactions (active + closed /
    # exited schemes). Closed schemes contribute their historical buy/sell /
    # dividend flows even though they carry zero open units; they stay out of
    # the per-scheme active-holdings table but count toward the portfolio
    # money-weighted return.
    all_tx_codes = {
        str(_tx_code(t)).strip() for t in (mf_txs or []) if _tx_code(t)
    }
    all_series_by = {
        c: [
            (d, nav) for d, nav in pp_perf.normalise_nav_series(s)
            if d <= target_as_of
        ]
        for c, s in _load_nav_series_map(
            sorted(all_tx_codes),
            isin_by_code,
            person_id=ctx.filters.person_id,
            include_closed=True,
            include_switches=True,
            as_of_date=target_as_of,
            db_path=ctx.xirr_db_path,
        ).items()
    }
    all_tx_by = pp_perf.txs_by_scheme(list(mf_txs or []))
    port_all = pp_perf.portfolio_trailing_xirrs(all_tx_by, all_series_by)
    closed_codes = sorted(all_tx_codes - tx_code_set)

    tx_by = pp_perf.txs_by_scheme(active_txs)



    tab1, tab2, tab3, tab4 = st.tabs([
        "Trailing Personal XIRR (1Y–7Y)",
        "Calendar Year Returns (2020–2026 YTD)",
        "Drawdowns & Risk Ratios",
        "Rolling Returns (3Y / 5Y)",
    ])

    # Tab 1: trailing personal XIRR (1Y–7Y).
    with tab1:
        cols1 = ["Scheme", "Bucket", "Weight %", "Since Inception XIRR",
                 "Benchmark XIRR", "Alpha",
                 "1Y XIRR", "2Y XIRR", "3Y XIRR", "5Y XIRR", "7Y XIRR"]
        data1: list[dict] = [{
            "Scheme": "Total / Portfolio",
            "Bucket": "",
            "Weight %": "100.00%",
            "Since Inception XIRR": _fmt_opt_pct(port.get("since_inception_xirr")),
        }]
        port_bm_xirr = pp_perf.portfolio_benchmark_xirr(
            tx_by, series_by, benchmark_by_scheme, _as_of,
            market_db_path=ctx.market_db_path,
            buckets_by_scheme=buckets_by_scheme)
        port_since = port.get("since_inception_xirr")
        port_alpha = None
        if port_since is not None and port_bm_xirr is not None:
            port_alpha = round(port_since - port_bm_xirr, 2)
        data1[0]["Benchmark XIRR"] = _fmt_opt_pct(port_bm_xirr)
        data1[0]["Alpha"] = f"{port_alpha:+.2f}%" if port_alpha is not None else "—"
        for k in ("1y", "2y", "3y", "5y", "7y"):
            data1[0][f"{k[:-1]}Y XIRR"] = _fmt_opt_pct(
                port_all.get(k))
        for r in (rows or []):
            if float(r.get("units") or 0) <= 0.01 or float(r.get("market_value") or 0) <= 100:
                continue
            code = r.get("scheme_code")
            sch = summary["schemes"].get(code)
            if sch is None:
                continue
            w = (float(r.get("market_value") or 0) / total_mv * 100.0) if total_mv > 0 else 0.0
            eff_since_xirr = (
                sch["since_inception_xirr"]
                if sch["since_inception_xirr"] is not None
                else r.get("xirr_pct")
            )
            row = {
                "Scheme": r.get("scheme_name") or code,
                "Bucket": r.get("bucket") or "—",
                "Weight %": f"{w:.2f}%",
                "Since Inception XIRR": _fmt_opt_pct(eff_since_xirr),
            }
            str_code = str(code)
            # Debt / Arbitrage buckets have no index benchmark; use a flat
            # 6.5% benchmark XIRR regardless of cashflows.
            if r.get("bucket") in ("Debt", "Arbitrage"):
                bm_xirr = 6.5
            else:
                bench = benchmark_by_scheme.get(str_code) or []
                sch_txs = tx_by.get(str_code, [])
                bm_xirr, _raw_alpha = pp_perf.personal_benchmark_xirr_for_scheme(
                    sch_txs, series_by.get(str_code, []), bench, _as_of,
                )
            alpha = (
                round(float(eff_since_xirr) - float(bm_xirr), 2)
                if (eff_since_xirr is not None and bm_xirr is not None and sch["since_inception_xirr"] is not None)
                else None
            )
            row["Benchmark XIRR"] = _fmt_opt_pct(bm_xirr)
            row["Alpha"] = f"{alpha:+.2f}%" if alpha is not None else "—"
            for k in ("1y", "2y", "3y", "5y", "7y"):
                row[f"{k[:-1]}Y XIRR"] = _fmt_opt_pct(sch["trailing_xirr"].get(k))
            data1.append(row)
        ui.safe_dataframe(pd.DataFrame(data1, columns=cols1),
                          empty_message="No scheme data.")


    # Tab 2: calendar year returns (2020–2026 YTD).
    with tab2:
        year_labels = ["2026 YTD", "2025", "2024", "2023", "2022", "2021", "2020"]
        cols2 = ["Scheme", "Bucket"] + year_labels
        data2: list[dict] = [{"Scheme": "Total / Portfolio", "Bucket": ""}]
        for lbl in year_labels:
            y = lbl.replace(" YTD", "")
            data2[0][lbl] = _fmt_opt_signed_pct(port["calendar_year_returns"].get(y))
        for r in (rows or []):
            if float(r.get("units") or 0) <= 0.01 or float(r.get("market_value") or 0) <= 100:
                continue
            code = r.get("scheme_code")
            sch = summary["schemes"].get(code)
            if sch is None:
                continue
            row = {"Scheme": r.get("scheme_name") or code,
                   "Bucket": r.get("bucket") or "—"}
            txs = tx_by.get(code, [])
            series = series_by.get(code, [])
            for lbl in year_labels:
                y = lbl.replace(" YTD", "")
                v = sch["calendar_year_returns"].get(y)
                cell = _fmt_opt_signed_pct(v)
                if v is not None and _year_partial(txs, series, int(y)):
                    cell += " *"
                row[lbl] = cell
            data2.append(row)
        ui.safe_dataframe(pd.DataFrame(data2, columns=cols2),
                          empty_message="No scheme data.")

    # Tab 3: drawdowns & risk ratios (with Holding Period selector).
    period = st.segmented_control("Holding Period", ["All", "3Y", "1Y"],
                                   key="mf_personal_risk_period")
    if period is None or period == "All":
        window = None
    else:
        window = int(str(period)[:-1])
    port_series = [(pp_perf.to_date(x["date"]), float(x["nav"])) for x in pp_perf.portfolio_daily_return_series(tx_by, series_by)]
    port_risk = pp_perf.risk_metrics(port_series, window_years=window)
    risk_keys = ["Annualized Return", "Volatility", "Max Drawdown",
                 "Current Drawdown", "Sharpe", "Sortino"]
    with tab3:
        cols3 = ["Scheme", "Bucket"] + risk_keys
        data3: list[dict] = [{"Scheme": "Total / Portfolio", "Bucket": ""}]
        for k in risk_keys:
            data3[0][k] = _risk_cell(port_risk, k)
        for r in (rows or []):
            if float(r.get("units") or 0) <= 0.01 or float(r.get("market_value") or 0) <= 100:
                continue
            code = r.get("scheme_code")
            sch = summary["schemes"].get(code)
            if sch is None:
                continue
            txs = tx_by.get(code, [])
            series = series_by.get(code, [])
            risk = pp_perf.risk_metrics_from_returns(
                pp_perf.daily_return_series(txs, series), window_years=window)
            row = {"Scheme": r.get("scheme_name") or code,
                   "Bucket": r.get("bucket") or "—"}
            for k in risk_keys:
                row[k] = _risk_cell(risk, k)
            data3.append(row)
        ui.safe_dataframe(pd.DataFrame(data3, columns=cols3),
                          empty_message="No scheme data.")

    # Tab 4: rolling returns (3Y / 5Y) — scheme-level NAV consistency.
    with tab4:
        cols4 = ["Scheme", "Bucket",
                 "3Y Median", "3Y Min / Max", "3Y > Benchmark",
                 "5Y Median", "5Y Min / Max", "5Y > Benchmark"]
        data4: list[dict] = []
        for r in (rows or []):
            if float(r.get("units") or 0) <= 0.01 or float(r.get("market_value") or 0) <= 100:
                continue
            code = r.get("scheme_code")
            sch = summary["schemes"].get(code)
            if sch is None:
                continue
            w3 = sch.get("rolling_3y") or {}
            w5 = sch.get("rolling_5y") or {}
            row = {
                "Scheme": r.get("scheme_name") or code,
                "Bucket": r.get("bucket") or "—",
                "3Y Median": _fmt_opt_pct(w3["median"] * 100.0 if w3.get("median") is not None else None),
                "3Y Min / Max": _fmt_min_max(w3.get("min"), w3.get("max")),
                "3Y > Benchmark": _fmt_opt_pct(w3["beat_benchmark_pct"] * 100.0 if w3.get("beat_benchmark_pct") is not None else None),
                "5Y Median": _fmt_opt_pct(w5["median"] * 100.0 if w5.get("median") is not None else None),
                "5Y Min / Max": _fmt_min_max(w5.get("min"), w5.get("max")),
                "5Y > Benchmark": _fmt_opt_pct(w5["beat_benchmark_pct"] * 100.0 if w5.get("beat_benchmark_pct") is not None else None),
            }
            data4.append(row)
        ui.safe_dataframe(pd.DataFrame(data4, columns=cols4),
                          empty_message="No scheme data.")