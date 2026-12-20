"""MF look-through allocation engine.

Derives per-scheme look-through data from disclosed scheme holdings
(constituent weights):

* Asset allocation: Equity / Debt / Cash-Other percentages.
* Market-cap breakdown: Large Cap / Mid Cap / Small Cap (+ International).

The fetcher caches scheme allocations and constituents in a local
SQLite DB so repeated views do not hit the disclosure store/API
repeatedly. Schemes without holdings data are flagged missing — or,
when the scheme's SEBI category/name reveals a best-effort
approximation, are labelled ``category_estimate`` (clearly marked
in the UI); Debt / Hybrid funds are never forced into the
"Large Cap" bucket.

Cached records carry a provenance ``source``: ``api_holdings``
(live MF Forecast REST data) takes priority over ``amfi_file``
(imported AMFI/AMC CSV/Excel disclosure).
"""
from __future__ import annotations

import logging
import re
import sqlite3
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path

logger = logging.getLogger(__name__)

DEBT_HINTS = (
    "debt", "bond", "liquid", "gilt", "money market", "psu", "sdl",
    "overnight", "fixed income", "credit risk", "ncd", "debenture",
    "commercial paper", "certificate of deposit", "treasury bill", "t-bill",
)
CASH_HINTS = (
    "cash", "treps", "triparty repo", "reverse repo", "cblo",
    "net current assets", "net receivables", "margin",
)

MARKET_CAP_BUCKETS = ("Large Cap", "Mid Cap", "Small Cap", "International")
TOTAL_KEYS = (
    "equity_pct", "debt_pct", "cash_other_pct",
    "large_cap_pct", "mid_cap_pct", "small_cap_pct", "international_pct",
)

# Provenance for cached scheme records (fallback-chain order):
# api_holdings (live/cached MF Forecast) > amfi_file (AMFI/AMC CSV) >
# category_estimate (SEBI category rule-based, computed in the UI).
SOURCE_API = "api_holdings"
SOURCE_AMFI = "amfi_file"
SOURCE_CATEGORY = "category_estimate"
SOURCE_PRIORITY = {SOURCE_API: 0, SOURCE_AMFI: 1}

# Public AMFI holdings browser API (automated monthly holdings retrieval).
PUBLIC_HOLDINGS_API_BASE = "https://fund-holdings-browser.vercel.app/api/amfi"
PUBLIC_HOLDINGS_API_TIMEOUT = 15
# Cached look-through records older than this are considered stale.
DISCLOSURE_MAX_AGE_DAYS = 35

# Public MF search API (ICICI/AMC product code -> AMFI scheme code).
MFAPI_SEARCH_URL = "https://api.mfapi.in/mf/search"
AMFI_CODE_PATTERN = re.compile(r"^\d{6}$")
# SQLite cache for {product_code: amfi_code} mappings.
AMFI_CODE_MAP_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS amfi_code_map "
    "(code TEXT PRIMARY KEY, amfi_code TEXT NOT NULL, "
    "scheme_name TEXT, cached_at TEXT)"
)

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS mf_scheme_allocation (
        scheme_code TEXT NOT NULL,
        as_of_date TEXT,
        equity_pct REAL,
        debt_pct REAL,
        cash_other_pct REAL,
        source TEXT,
        PRIMARY KEY (scheme_code, as_of_date)
    )""",
    """CREATE TABLE IF NOT EXISTS mf_scheme_constituents (
        scheme_code TEXT NOT NULL,
        as_of_date TEXT,
        symbol TEXT,
        isin TEXT,
        name TEXT,
        weight_pct REAL,
        market_cap_bucket TEXT,
        PRIMARY KEY (scheme_code, symbol)
    )""",
)

DEFAULT_CACHE_DB = "data/mf_lookthrough.sqlite3"
# Override for tests (the amfi_code_map mapping cache DB path).
_AMFI_CODE_MAP_DB = DEFAULT_CACHE_DB


def _to_float(v) -> float | None:
    try:
        if v is None or v == "":
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def _source_priority(source) -> int:
    """Lower = higher precedence (api_holdings > amfi_file > other)."""
    return SOURCE_PRIORITY.get(source, len(SOURCE_PRIORITY))


def _ensure_source_column(conn) -> None:
    """Add the ``source`` column to ``mf_scheme_allocation`` if missing."""
    cols = [r[1] for r in conn.execute("PRAGMA table_info(mf_scheme_allocation)").fetchall()]
    if "source" not in cols:
        conn.execute("ALTER TABLE mf_scheme_allocation ADD COLUMN source TEXT")


def _ensure_cash_other_column(conn) -> None:
    """Add the cash/other allocation column to older cache databases."""
    cols = [r[1] for r in conn.execute("PRAGMA table_info(mf_scheme_allocation)").fetchall()]
    if "cash_other_pct" not in cols:
        conn.execute("ALTER TABLE mf_scheme_allocation ADD COLUMN cash_other_pct REAL")


def _holding_text(holding: dict) -> str:
    parts: list[str] = []
    for key in ("sector", "stock_name", "name", "market_cap", "market_cap_bucket"):
        value = holding.get(key)
        if value:
            parts.append(str(value))
    return " ".join(parts).lower()


def holding_asset_class(holding: dict) -> str | None:
    """Classify a disclosed holding as Equity / Debt / Cash-Other."""
    if not isinstance(holding, dict):
        return None
    text = _holding_text(holding)
    if any(k in text for k in CASH_HINTS):
        return "Cash/Other"
    if any(k in text for k in DEBT_HINTS):
        return "Debt"
    return "Equity"


def _normalize_cap_label(value) -> str | None:
    text = str(value).strip().lower()
    for label in MARKET_CAP_BUCKETS:
        if label.lower() in text:
            return label
    aliases = {"large": "Large Cap", "mid": "Mid Cap", "small": "Small Cap"}
    for alias, label in aliases.items():
        if alias in text:
            return label
    if "intl" in text or "international" in text:
        return "International"
    return None


def holding_market_cap_bucket(holding: dict) -> str | None:
    """Return the holding's market-cap bucket label, or None.

    Resolution order: explicit ``market_cap`` / ``market_cap_bucket`` →
    ``amfi_rank`` → the local AMFI market-cap lookup (by isin / ticker /
    symbol / name) built from the disclosed holdings.
    """
    if not isinstance(holding, dict):
        return None
    bucket = holding.get("market_cap_bucket") or holding.get("market_cap")
    if bucket:
        label = _normalize_cap_label(bucket)
        if label:
            return label
    rank = _to_float(holding.get("amfi_rank"))
    if rank is not None:
        if rank <= 100:
            return "Large Cap"
        if rank <= 250:
            return "Mid Cap"
        return "Small Cap"
    isin_val = str(holding.get("stock_isin") or holding.get("isin") or "").strip().upper()
    if isin_val and not isin_val.startswith("INE") and not isin_val.startswith("IN0"):
        return "International"
    if _BUILDING_MARKET_CAP_LOOKUP:
        return None
    key = (
        holding.get("stock_isin") or holding.get("isin")
        or holding.get("ticker") or holding.get("symbol") or ""
    ).strip().upper()
    if key:
        label = _load_market_cap_lookup().get(key)
        if label:
            return label
    name = (holding.get("stock_name") or holding.get("name") or "").strip().upper()
    if name:
        label = _load_market_cap_lookup().get(name)
        if label:
            return label
    return None


# Local AMFI market-cap lookup: isin / ticker / symbol / name -> bucket.
_MARKET_CAP_LOOKUP: dict[str, str] | None = None
_BUILDING_MARKET_CAP_LOOKUP = False


def set_market_cap_lookup(lookup: dict[str, str] | None) -> None:
    """Override the local AMFI market-cap lookup (used by tests / custom sources)."""
    global _MARKET_CAP_LOOKUP
    _MARKET_CAP_LOOKUP = dict(lookup) if lookup else None


def _load_market_cap_lookup() -> dict[str, str]:
    """Build {isin/ticker/symbol/name: bucket} from the local disclosed holdings."""
    global _BUILDING_MARKET_CAP_LOOKUP, _MARKET_CAP_LOOKUP
    if _MARKET_CAP_LOOKUP is None:
        mapping: dict[str, str] = {}
        _BUILDING_MARKET_CAP_LOOKUP = True
        try:
            from src.mf.market_cap import AMFIMarketCapService
            mapping.update(AMFIMarketCapService().load_lookup())
            from mf.data import load_scheme_holdings_from_store

            holdings_by_scheme, _as_of = load_scheme_holdings_from_store()
            for holdings in (holdings_by_scheme or {}).values():
                for h in holdings or []:
                    bucket = holding_market_cap_bucket(h)
                    if not bucket:
                        continue
                    for k in (h.get("stock_isin"), h.get("isin"), h.get("ticker"),
                              h.get("symbol"), h.get("stock_name"), h.get("name")):
                        if k:
                            mapping.setdefault(str(k).strip().upper(), bucket)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Market-cap lookup build failed: %s", exc)
        finally:
            _BUILDING_MARKET_CAP_LOOKUP = False
        _MARKET_CAP_LOOKUP = mapping
    return _MARKET_CAP_LOOKUP


def scheme_allocation_from_holdings(holdings) -> dict:
    """Compute the look-through allocation from disclosed holdings.

    Returns a dict with ``equity_pct``, ``debt_pct``, ``cash_other_pct``,
    ``market_cap`` (per-bucket pct) and ``total_pct``.
    """
    total = 0.0
    equity = 0.0
    debt = 0.0
    cash = 0.0
    caps = {b: 0.0 for b in MARKET_CAP_BUCKETS}
    for h in holdings or []:
        if not isinstance(h, dict):
            continue
        w = _to_float(h.get("weight_pct"))
        if w is None or w <= 0:
            continue
        total += w
        cls = holding_asset_class(h)
        if cls == "Debt":
            debt += w
        elif cls == "Cash/Other":
            cash += w
        else:
            equity += w
        bucket = holding_market_cap_bucket(h)
        if bucket:
            caps[bucket] += w
    return {
        "equity_pct": round(equity, 4),
        "debt_pct": round(debt, 4),
        "cash_other_pct": round(cash, 4),
        "market_cap": {b: round(caps[b], 4) for b in MARKET_CAP_BUCKETS},
        "total_pct": round(total, 4),
    }


_API_ALLOC_KEYS = {
    "equity_pct": ("equity_pct", "equityPct", "equity", "equity_percent"),
    "debt_pct": ("debt_pct", "debtPct", "debt", "debt_percent"),
    "cash_other_pct": ("cash_other_pct", "cash_pct", "cashPct", "cash", "cash_percent"),
}


def allocation_from_api(asset_allocation, holdings) -> dict:
    """Combine an API ``asset_allocation`` with per-holding constituents.

    The API's ``asset_allocation`` (``equity_pct`` / ``debt_pct`` /
    ``cash_pct``) is authoritative for the asset split; per-holding
    market-cap buckets (``scheme_allocation_from_holdings``) still
    provide the Large/Mid/Small/International look-through.
    """
    base = scheme_allocation_from_holdings(holdings or [])
    aa = asset_allocation if isinstance(asset_allocation, dict) else {}
    for out_key, keys in _API_ALLOC_KEYS.items():
        val = None
        for k in keys:
            v = aa.get(k)
            if v is not None:
                try:
                    val = float(v)
                    break
                except (TypeError, ValueError):
                    continue
        if val is not None:
            base[out_key] = round(val, 4)
    base["total_pct"] = round(
        base["equity_pct"] + base["debt_pct"] + base["cash_other_pct"], 4
    )
    return base


# ---------------------------------------------------------------------------
# Category-based estimate fallback (used only when no holdings data exists)
# ---------------------------------------------------------------------------

HYBRID_KEYWORDS = ("hybrid", "balanced", "multi asset", "equity savings")
MULTI_CAP_HINTS = ("flexi cap", "focused", "contra", "multi cap")
# Domestic Nifty index funds (Nifty 50 / 100 / 200 / 500 Index Fund) are
# 100% Large Cap (US/NASDAQ index funds are International and are
# handled earlier).
DOMESTIC_INDEX_HINTS = ("nifty 50", "nifty 100", "nifty 200", "nifty 500")
# Term / short-term funds (e.g. "Short Term Fund", "Dynamic Term Fund",
# "Ultra Short Term Fund", "Medium Term Fund") are 100% Debt instruments.
TERM_FUND_HINTS = (
    "short term", "ultra short term", "dynamic term", "medium term",
)

# Neutral market-cap split (in pct) used for equity funds where the SEBI
# category does not pin a single cap class (flexi / focused / contra / generic).
DEFAULT_CAP_SPLIT: dict[str, float] = {
    "Large Cap": 50.0,
    "Mid Cap": 30.0,
    "Small Cap": 20.0,
    "International": 0.0,
}

_FULL_CAP = {"Large Cap": 100.0, "Mid Cap": 0.0, "Small Cap": 0.0, "International": 0.0}
_MID_CAP = {"Large Cap": 0.0, "Mid Cap": 100.0, "Small Cap": 0.0, "International": 0.0}
_SMALL_CAP = {"Large Cap": 0.0, "Mid Cap": 0.0, "Small Cap": 100.0, "International": 0.0}
_INTL_CAP = {"Large Cap": 0.0, "Mid Cap": 0.0, "Small Cap": 0.0, "International": 100.0}


def _cap_split_for_equity_category(text: str) -> dict[str, float]:
    """Market-cap split (in pct) implied by an equity-scheme category/name."""
    if any(k in text for k in MULTI_CAP_HINTS):
        # flexi / focused / contra / multi-cap: spread across cap classes.
        return dict(DEFAULT_CAP_SPLIT)
    if "large cap" in text or any(k in text for k in DOMESTIC_INDEX_HINTS):
        return dict(_FULL_CAP)
    if "mid cap" in text:
        return dict(_MID_CAP)
    if "small cap" in text:
        return dict(_SMALL_CAP)
    return dict(DEFAULT_CAP_SPLIT)


def _category_allocation(equity_pct: float, debt_pct: float,
                        caps: dict[str, float]) -> dict:
    cash_other_pct = 0.0
    total = equity_pct + debt_pct + cash_other_pct
    return {
        "equity_pct": round(equity_pct, 2),
        "debt_pct": round(debt_pct, 2),
        "cash_other_pct": cash_other_pct,
        "market_cap": {b: round(caps.get(b, 0.0), 2) for b in MARKET_CAP_BUCKETS},
        "total_pct": round(total, 2),
    }


def scheme_allocation_from_category(category, scheme_name) -> dict | None:
    """Best-effort look-through allocation estimated from the scheme's
    SEBI category / scheme name.

    This is an *estimate* (SEBI category norms), used only when no live
    holdings data is available for a scheme; the UI labels such rows as
    ``category_estimate``. Returns ``None`` when the category/name
    reveals nothing (unknown scheme).
    """
    cat = (category or "").strip()
    name = (scheme_name or "").strip()
    cat_l = cat.lower()
    name_l = name.lower()
    text = f"{cat_l} {name_l}"

    # International / overseas funds: equity-dominated, International cap.
    if any(k in text for k in ("international", "foreign", "overseas", "usbf", "nasdaq", "intl")):
        return _category_allocation(100.0, 0.0, dict(_INTL_CAP))
    # Arbitrage and Debt schemes: treat as 100% Debt without external holdings lookup.
    if "arbitrage" in text or "debt scheme" in cat_l or any(k in text for k in DEBT_HINTS):
        return _category_allocation(0.0, 100.0, {b: 0.0 for b in MARKET_CAP_BUCKETS})
    # Term / short-term funds: time-bound debt instruments -> 100% Debt.
    if any(k in text for k in TERM_FUND_HINTS):
        return _category_allocation(0.0, 100.0, {b: 0.0 for b in MARKET_CAP_BUCKETS})
    # Hybrid schemes (explicit or keyword based). Conservative hybrids
    # have a small equity sleeve; aggressive/balanced/equity-savings/
    # multi-asset/arbitrage hybrids are mostly equity.
    if "hybrid scheme" in cat_l or any(k in name_l for k in HYBRID_KEYWORDS):
        if "conservative" in text:
            equity_pct = 30.0
        elif "aggressive" in text:
            equity_pct = 70.0
        elif "balanced" in text or "equity savings" in text or "multi asset" in text:
            equity_pct = 60.0
        else:
            equity_pct = 65.0
        # Scale the neutral cap split by the hybrid equity sleeve so the
        # market-cap buckets sum to equity_pct (e.g. 65% equity ->
        # 32.5% Large / 19.5% Mid / 13.0% Small).
        scale = equity_pct / 100.0
        scaled_caps = {
            b: round(float(dict(DEFAULT_CAP_SPLIT).get(b, 0.0)) * scale, 2)
            for b in MARKET_CAP_BUCKETS
        }
        return _category_allocation(equity_pct, 100.0 - equity_pct, scaled_caps)
    # Equity schemes: only estimate when the category/name pins a cap
    # class (or a known equity variant like value/focussed/dividend yield).
    cap_or_variant_hints = (
        any(
            k in text
            for k in ("large cap", "mid cap", "small cap", "value fund",
                      "dividend yield", "flexi", "focused", "contra")
        )
        or any(k in text for k in MULTI_CAP_HINTS)
        or any(k in text for k in DOMESTIC_INDEX_HINTS)
    )
    if not cap_or_variant_hints:
        return None
    caps = _cap_split_for_equity_category(text)
    return _category_allocation(100.0, 0.0, caps)


def compute_look_through(funds, weights=None) -> dict:
    """Combine per-fund look-through data into per-fund and total metrics.

    ``funds`` entries need ``scheme_code`` and ``allocation`` (a dict
    with ``equity_pct`` / ``debt_pct`` / ``cash_other_pct``). Optional
    keys: ``market_cap`` (per-bucket pct), ``weight``, ``as_of_date``.
    ``weights`` optionally maps ``scheme_code -> weight``; when omitted
    funds share equal weight. Funds without ``allocation`` are flagged
    in ``missing`` and excluded from the totals.
    """
    funds = list(funds or [])
    valid: list[dict] = []
    missing: list[str] = []
    for f in funds:
        if not f.get("allocation"):
            code = f.get("scheme_code")
            if code:
                missing.append(code)
            continue
        valid.append(f)
    if not valid:
        return {"funds": [], "total": {k: 0.0 for k in TOTAL_KEYS},
                "as_of_date": None, "missing": missing}

    if weights is None:
        wmap = {f["scheme_code"]: 1.0 / len(valid) for f in valid}
    else:
        wmap = {}
        for f in valid:
            code = f["scheme_code"]
            w = _to_float(weights.get(code)) if isinstance(weights, dict) else None
            # Explicit weights: 0 / missing weights are treated as 0.0
            # and such funds are skipped (no equal-weight fallback).
            wmap[code] = w if (w is not None and w > 0) else 0.0

    recs: list[dict] = []
    totals = {k: 0.0 for k in TOTAL_KEYS}
    wsum = 0.0
    as_of = None
    for f in valid:
        code = f["scheme_code"]
        w = wmap.get(code, 0.0)
        if w is None or w <= 0:
            # Zero / missing explicit weight: skip this fund.
            continue
        alloc = f["allocation"] or {}
        mc = f.get("market_cap") or {}
        rec = {
            "scheme_code": code,
            "equity_pct": alloc.get("equity_pct") or 0.0,
            "debt_pct": alloc.get("debt_pct") or 0.0,
            "cash_other_pct": alloc.get("cash_other_pct") or 0.0,
            "large_cap_pct": mc.get("Large Cap") or 0.0,
            "mid_cap_pct": mc.get("Mid Cap") or 0.0,
            "small_cap_pct": mc.get("Small Cap") or 0.0,
            "international_pct": mc.get("International") or 0.0,
            "weight": round(w, 4),
        }
        recs.append(rec)
        for k in TOTAL_KEYS:
            totals[k] += w * rec[k]
        wsum += w
        if as_of is None and f.get("as_of_date"):
            as_of = f.get("as_of_date")

    total = {
        k: round(totals[k] / wsum, 4) if wsum > 0 else 0.0
        for k in TOTAL_KEYS
    }
    return {"funds": recs, "total": total, "as_of_date": as_of,
            "missing": missing}


@lru_cache(maxsize=1)
def _load_holdings_store():
    from mf.data import load_scheme_holdings_from_store
    return load_scheme_holdings_from_store()


def _default_loader(scheme_code: str) -> dict | None:
    """Load one scheme's record from the local disclosure store."""
    holdings_by_scheme, as_of_by_scheme = _load_holdings_store()
    holdings = holdings_by_scheme.get(scheme_code) or []
    if not holdings:
        return None
    return {
        "scheme_code": scheme_code,
        "as_of_date": as_of_by_scheme.get(scheme_code),
        "allocation": scheme_allocation_from_holdings(holdings),
        "constituents": holdings,
    }


class SchemeAllocationCache:
    """SQLite cache for scheme look-through allocations + constituents."""

    def __init__(self, db_path: str | None = None):
        self.db_path = db_path or DEFAULT_CACHE_DB
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path)
        for stmt in SCHEMA:
            self._conn.execute(stmt)
        _ensure_source_column(self._conn)
        _ensure_cash_other_column(self._conn)
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def save_scheme(self, scheme_code: str, record: dict) -> None:
        allocation = record.get("allocation") or {}
        as_of = str(record.get("as_of_date") or "")[:10]
        src = record.get("source") or allocation.get("source") or SOURCE_AMFI
        self._conn.execute(
            "INSERT OR REPLACE INTO mf_scheme_allocation "
            "(scheme_code, as_of_date, equity_pct, debt_pct, cash_other_pct, source) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                scheme_code,
                as_of,
                allocation.get("equity_pct") or 0.0,
                allocation.get("debt_pct") or 0.0,
                allocation.get("cash_other_pct"),
                src,
            ),
        )
        for h in record.get("constituents") or []:
            symbol = str(
                h.get("stock_isin") or h.get("isin") or h.get("stock_name") or ""
            ).strip()
            if not symbol:
                continue
            self._conn.execute(
                "INSERT OR REPLACE INTO mf_scheme_constituents "
                "(scheme_code, as_of_date, symbol, isin, name, weight_pct, "
                "market_cap_bucket) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    scheme_code,
                    as_of,
                    symbol.upper(),
                    str(h.get("stock_isin") or h.get("isin") or "")[:12],
                    h.get("stock_name") or h.get("name"),
                    _to_float(h.get("weight_pct")) or 0.0,
                    holding_market_cap_bucket(h),
                ),
            )
        self._conn.commit()
    def load_scheme(self, scheme_code: str) -> dict | None:
        rows = self._conn.execute(
            "SELECT as_of_date, equity_pct, debt_pct, cash_other_pct, source "
            "FROM mf_scheme_allocation WHERE scheme_code = ? ORDER BY as_of_date DESC",
            (scheme_code,),
        ).fetchall()
        if not rows:
            return None
        # Prefer the highest-priority source, then the latest as_of_date.
        best = rows[0]
        for r in rows[1:]:
            if (_source_priority(r[4]) < _source_priority(best[4])
                    or (_source_priority(r[4]) == _source_priority(best[4])
                        and (r[0] or "") > (best[0] or ""))):
                best = r
        rows = self._conn.execute(
            "SELECT symbol, isin, name, weight_pct, market_cap_bucket "
            "FROM mf_scheme_constituents WHERE scheme_code = ? ORDER BY symbol",
            (scheme_code,),
        ).fetchall()
        constituents = [
            {
                "symbol": r[0],
                "isin": r[1],
                "name": r[2],
                "weight_pct": r[3],
                "market_cap_bucket": r[4],
            }
            for r in rows
        ]
        allocation = {
            "equity_pct": best[1] or 0.0,
            "debt_pct": best[2] or 0.0,
            "cash_other_pct": (
                best[3] if best[3] is not None
                else max(0.0, 100.0 - float(best[1] or 0.0) - float(best[2] or 0.0))
            ),
        }
        # Recompute the market-cap breakdown from the stored constituents
        # so the Large/Mid/Small/International look-through survives the
        # cache round-trip.
        if constituents:
            allocation["market_cap"] = scheme_allocation_from_holdings(constituents)["market_cap"]
        return {
            "scheme_code": scheme_code,
            "as_of_date": best[0],
            "allocation": allocation,
            "constituents": constituents,
            "source": best[4] or SOURCE_AMFI,
        }

    def load_allocation(self, scheme_code: str) -> dict | None:
        rec = self.load_scheme(scheme_code)
        return rec["allocation"] if rec else None

    def load_constituents(self, scheme_code: str) -> list[dict]:
        rec = self.load_scheme(scheme_code)
        return list(rec["constituents"]) if rec else []

    def is_stale(self, scheme_code: str) -> bool:
        """Return True when no record exists or the record is stale.

        A record is stale when its ``as_of_date`` is missing/unparseable
        or older than ``_is_disclosure_stale``'s default window (35 days).
        """
        rec = self.load_scheme(scheme_code)
        if rec is None:
            return True
        return _is_disclosure_stale(rec.get("as_of_date"))


def is_arbitrage_scheme(scheme_name: str | None = None, category: str | None = None) -> bool:
    """Return True when the scheme is an Arbitrage fund (treated as Debt, never Equity)."""
    text = f"{category or ''} {scheme_name or ''}".lower()
    return "arbitrage" in text


def is_debt_scheme(scheme_name: str | None = None, category: str | None = None) -> bool:
    """Return True for Arbitrage / Debt schemes.

    Arbitrage and Debt funds are always treated as 100% Debt: they never
    contribute equity or market-cap look-through, and the public
    holdings API is never queried for them.
    """
    text = f"{category or ''} {scheme_name or ''}".lower()
    cat_l = (category or "").lower()
    return (
        "arbitrage" in text
        or "debt scheme" in cat_l
        or any(k in text for k in DEBT_HINTS)
    )


def arbitrage_debt_allocation() -> dict:
    """Return 100% Debt allocation for Arbitrage funds (overrides hedged equity holdings)."""
    return _category_allocation(0.0, 100.0, {b: 0.0 for b in MARKET_CAP_BUCKETS})


# The same forced 100%-Debt allocation is used for Arbitrage / Debt schemes.
debt_allocation = arbitrage_debt_allocation


def forced_debt_record(scheme_code: str) -> dict:
    """Build the forced 100%-Debt record for an Arbitrage / Debt scheme."""
    return {
        "scheme_code": scheme_code,
        "as_of_date": None,
        "allocation": arbitrage_debt_allocation(),
        "constituents": [],
        "source": SOURCE_CATEGORY,
    }


def _is_disclosure_stale(as_of_date, max_age_days: int = 35) -> bool:
    """Return True when *as_of_date* is missing/unparseable or older than *max_age_days*.

    Cached look-through records are considered stale when their
    ``as_of_date`` cannot be determined or is more than
    ``max_age_days`` old (default 35).
    """
    if not as_of_date:
        return True
    try:
        if isinstance(as_of_date, datetime):
            d = as_of_date.date()
        elif isinstance(as_of_date, date):
            d = as_of_date
        else:
            d = date.fromisoformat(str(as_of_date).strip()[:10])
    except (TypeError, ValueError):
        return True
    try:
        age_days = (date.today() - d).days
    except TypeError:
        return True
    return age_days > max_age_days


# ---------------------------------------------------------------------------
# ICICI/AMC product-code -> AMFI scheme-code resolution
# ---------------------------------------------------------------------------

def _is_amfi_scheme_code(code) -> bool:
    """Return True when *code* is a 6-digit numeric AMFI scheme code."""
    return bool(AMFI_CODE_PATTERN.match(str(code or "").strip()))


def _iter_store_schemes() -> list[dict]:
    """Collect scheme rows from MFScheme / mf_fund_metadata / mf_nav_cache."""
    out: list[dict] = []
    seen: set[str] = set()

    def _add(code, name=None) -> None:
        key = str(code or "").strip().upper()
        if not key or key in seen:
            return
        seen.add(key)
        out.append({"code": key, "name": name, "amfi": _is_amfi_scheme_code(key)})

    # mf_fund_metadata (analytics DB)
    try:
        from mf.data import get_fund_metadata_map

        for code, meta in (get_fund_metadata_map() or {}).items():
            _add(code, meta.get("scheme_name") or meta.get("name"))
    except Exception:  # noqa: BLE001, S110
        pass
    # mf_nav_cache (analytics DB)
    try:
        from models.mf_analytics import MFNavCache, get_mf_analytics_session

        session = get_mf_analytics_session()
        try:
            rows = session.query(MFNavCache).all()
        finally:
            session.close()
        for r in rows:
            _add(r.scheme_code)
    except Exception:  # noqa: BLE001, S110
        pass
    # MFScheme (portfolio DB ORM)
    try:
        from models.db import SessionLocal
        from models.mf import MFScheme

        session = SessionLocal()
        try:
            rows = session.query(MFScheme).all()
        finally:
            session.close()
        for r in rows:
            _add(r.scheme_code, r.scheme_name)
    except Exception:  # noqa: BLE001, S110
        pass
    return out


def _find_amfi_code_in_stores(code: str, scheme_name: str | None) -> str | None:
    """Look *code* (or *scheme_name*) up in the local stores for a numeric AMFI code."""
    schemes = _iter_store_schemes()
    for s in schemes:
        if s["code"] == code and s["amfi"]:
            return s["code"]
    if scheme_name:
        q = str(scheme_name).strip().upper()
        for s in schemes:
            if s["amfi"] and s["name"] and str(s["name"]).strip().upper() == q:
                return s["code"]
    return None


def _mfapi_search_schemes(scheme_name: str) -> list[dict]:
    """Search the public MF search API by scheme name; return [{scheme_code, scheme_name}]."""
    import httpx

    try:
        resp = httpx.get(MFAPI_SEARCH_URL, params={"q": scheme_name},
                         timeout=PUBLIC_HOLDINGS_API_TIMEOUT)
        if hasattr(resp, "raise_for_status"):
            resp.raise_for_status()
        payload = resp.json()
    except Exception:  # noqa: BLE001
        return []
    if isinstance(payload, dict):
        payload = payload.get("data") or payload.get("results") or []
    if not isinstance(payload, list):
        return []
    out: list[dict] = []
    for item in payload:
        if isinstance(item, dict) and item.get("schemeCode"):
            out.append({
                "scheme_code": str(item["schemeCode"]),
                "scheme_name": item.get("schemeName"),
            })
    return out


def _match_search_result(scheme_name: str, results: list[dict]) -> dict | None:
    """Pick the search result best matching *scheme_name* (token + plan hints)."""
    if not results:
        return None
    q = str(scheme_name).strip().lower()
    tokens = [t for t in re.split(r"[^a-z0-9]+", q) if t]
    plan_tokens = ("direct", "regular", "growth", "idcw", "option")
    best: dict | None = None
    best_key: tuple | None = None
    for r in results:
        name = str(r.get("scheme_name") or "").strip().lower()
        hits = sum(1 for t in tokens if t in name)
        plan_hits = sum(1 for t in plan_tokens if t in q and t in name)
        key = (hits + plan_hits, 1 if name == q else 0)
        if best is None or key > best_key:
            best, best_key = r, key
    return best


def _amfi_code_map_db_path() -> str:
    return _AMFI_CODE_MAP_DB


def _load_amfi_code_map() -> dict[str, str]:
    """Load the {product_code: amfi_code} mapping cache from SQLite."""
    path = _amfi_code_map_db_path()
    if not path:
        return {}
    try:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path)
        try:
            conn.execute(AMFI_CODE_MAP_SCHEMA)
            conn.commit()
            rows = conn.execute("SELECT code, amfi_code FROM amfi_code_map").fetchall()
        finally:
            conn.close()
        return {str(r[0]): str(r[1]) for r in rows}
    except Exception:  # noqa: BLE001
        return {}


def _save_amfi_code_map(code: str, amfi_code: str, scheme_name: str | None = None) -> None:
    path = _amfi_code_map_db_path()
    if not path:
        return
    try:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path)
        try:
            conn.execute(AMFI_CODE_MAP_SCHEMA)
            conn.execute(
                "INSERT OR REPLACE INTO amfi_code_map "
                "(code, amfi_code, scheme_name, cached_at) VALUES (?, ?, ?, ?)",
                (str(code).strip().upper(), str(amfi_code),
                 scheme_name, date.today().isoformat()),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001, S110
        pass


def set_amfi_code_map_db(path: str | None) -> None:
    """Override the SQLite path used to cache product-code -> AMFI-code mappings."""
    global _AMFI_CODE_MAP_DB
    _AMFI_CODE_MAP_DB = path if path else DEFAULT_CACHE_DB


def _expand_abbreviated_name(name: str) -> str:
    """Expand common AMC abbreviation tokens in a scheme name.

    ``Dir``  -> ``Direct``
    ``Gr``   -> ``Growth``
    ``IDCW`` -> ``IDCW`` (kept as-is)
    ``DP``   -> ``Direct Plan`` (kept as-is)
    """
    mapping: dict[str, str] = {"DIR": "Direct", "GR": "Growth", "GR.": "Growth"}
    tokens = name.split()
    expanded: list[str] = []
    for tok in tokens:
        up = tok.upper().rstrip(".")
        if up in mapping:
            expanded.append(mapping[up])
        else:
            expanded.append(tok)
    return " ".join(expanded)


def resolve_amfi_scheme_code(code: str, scheme_name: str | None = None) -> str:
    """Resolve an ICICI/AMC product code to a 6-digit AMFI scheme code.

    Lookup order: already-numeric codes, the SQLite mapping cache,
    the local stores (MFScheme / mf_fund_metadata / mf_nav_cache), and
    finally the public ``api.mfapi.in`` search API (by scheme name).

    When the raw ``scheme_name`` contains tokens like ``Dir`` / ``Gr``
    they are first expanded so that a query such as
    ``Kotak Mid Cap Fund Dir Gr`` is treated as ``Kotak Mid Cap Fund
    Direct Growth`` and matches the appropriate AMFI code.
    """
    code = str(code or "").strip()
    if not code or _is_amfi_scheme_code(code):
        return code

    # Normalise abbreviated tokens in the scheme name before searching.
    name = _expand_abbreviated_name(scheme_name or "")

    cached = _load_amfi_code_map()
    if code in cached:
        return cached[code]

    amfi = _find_amfi_code_in_stores(code, name)
    if amfi is None and name:
        results = _mfapi_search_schemes(name)
        best = _match_search_result(name, results)
        if best is not None and best.get("scheme_code"):
            amfi = best["scheme_code"]
    if amfi and _is_amfi_scheme_code(amfi):
        _save_amfi_code_map(code, amfi, scheme_name)
        return amfi
    return code


def _normalize_public_holdings_payload(payload) -> list[dict]:
    """Normalize a public holdings-browser payload into holding dicts.

    Accepts the alias keys used by the API for identifiers and weights:
    ``isin`` / ``stock_isin``, ``name`` / ``stock_name``,
    ``weight_pct`` / ``pct_to_nav`` / ``weight``.
    """
    if isinstance(payload, dict):
        raw = payload.get("holdings")
        if raw is None:
            raw = payload.get("holdingsList")
        if raw is None:
            raw = payload.get("constituents")
        if isinstance(raw, dict):
            raw = [raw]
        if not isinstance(raw, list):
            return []
    elif isinstance(payload, list):
        raw = payload
    else:
        return []
    out: list[dict] = []
    for h in raw:
        if not isinstance(h, dict):
            continue
        isin = h.get("isin")
        if isin is None or str(isin).strip() == "":
            isin = h.get("stock_isin")
        if isin is None or str(isin).strip() == "":
            continue
        name = h.get("name")
        if name is None or name == "":
            name = h.get("stock_name")
        sector = h.get("sector")
        w = _to_float(h.get("weight_pct"))
        if w is None:
            w = _to_float(h.get("pct_to_nav"))
        if w is None:
            try:
                w = float(h.get("weight"))
            except (TypeError, ValueError):
                w = None
        if w is None or w <= 0:
            continue
        holding = {
            "stock_isin": str(isin).strip(),
            "isin": str(isin).strip(),
            "stock_name": name,
            "name": name,
            "sector": sector,
            "weight_pct": w,
        }
        for k in ("ticker", "symbol", "market_cap", "market_cap_bucket", "amfi_rank"):
            if h.get(k) is not None:
                holding[k] = h[k]
        out.append(holding)
    return out


def _fetch_from_public_holdings_api(scheme_code: str,
                                    cache: SchemeAllocationCache | None = None) -> dict | None:
    """Fetch one scheme's constituents from the public AMFI holdings browser API.

    Queries ``https://fund-holdings-browser.vercel.app/api/amfi/{scheme_code}``
    via httpx (15s timeout) and returns (and persists) a cache record with
    ``source = SOURCE_API``. Returns ``None`` on network/HTTP errors or
    when no holdings are found.
    """
    import httpx

    code = str(scheme_code or "").strip()
    if not code:
        return None
    # Arbitrage / Debt funds are never fetched from the public API.
    meta: dict = {}
    try:
        from mf.data import get_fund_metadata_map

        meta = (get_fund_metadata_map() or {}).get(code) or {}
    except Exception:  # noqa: BLE001
        meta = {}
    if is_debt_scheme(meta.get("name") or meta.get("scheme_name"),
                      meta.get("category")):
        return None
    url = f"{PUBLIC_HOLDINGS_API_BASE}/{code}"
    try:
        resp = httpx.get(url, timeout=PUBLIC_HOLDINGS_API_TIMEOUT)
        if hasattr(resp, "raise_for_status"):
            resp.raise_for_status()
        payload = resp.json()
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(payload, (dict, list)):
        return None
    holdings = _normalize_public_holdings_payload(payload)
    if not holdings:
        return None
    allocation = scheme_allocation_from_holdings(holdings)
    as_of = ""
    if isinstance(payload, dict):
        as_of = str(payload.get("as_of_date") or payload.get("date")
                     or payload.get("as_of") or "").strip()[:10]
    record = {
        "scheme_code": code,
        "as_of_date": as_of or None,
        "allocation": allocation,
        "constituents": holdings,
        "source": SOURCE_API,
    }
    if cache is None:
        cache = SchemeAllocationCache()
    cache.save_scheme(code, record)
    return record


def fetch_scheme_allocations(scheme_codes, cache: SchemeAllocationCache | None = None,
                              loader=None, force_refresh: bool = False,
                              scheme_names: dict[str, str] | None = None) -> dict[str, dict | None]:
    """Fetch (and cache) look-through records for the given scheme codes.

    Returns ``{scheme_code: record | None}``; ``None`` marks a scheme
    with no live holdings data (flagged missing).

    Cached records older than the disclosure staleness window
    (``_is_disclosure_stale``, 35 days by default) are treated as
    missing and re-fetched; ``force_refresh=True`` skips the cache
    entirely. Arbitrage / Debt schemes are always returned as 100%
    Debt and never trigger the local loader or the public holdings
    API.
    """
    cache = cache or SchemeAllocationCache()
    loader = loader or _default_loader
    out: dict[str, dict | None] = {}
    try:
        from mf.data import get_fund_metadata_map
        meta_map = get_fund_metadata_map() or {}
    except Exception:  # noqa: BLE001
        meta_map = {}

    for code in scheme_codes:
        meta = meta_map.get(code) or {}
        if is_debt_scheme(meta.get("name") or meta.get("scheme_name"),
                          meta.get("category")):
            # Arbitrage / Debt funds: strictly 100% Debt, no fetching.
            out[code] = forced_debt_record(code)
            continue
        # Bridge ICICI/AMC product codes to 6-digit AMFI scheme codes so
        # the public holdings API (which expects AMFI codes) can be used.
        hint_name = (
            (scheme_names or {}).get(code)
            or meta.get("scheme_name")
            or meta.get("name")
        )
        amfi_code = resolve_amfi_scheme_code(code, hint_name)
        if not _is_amfi_scheme_code(amfi_code):
            amfi_code = code
        rec = None if force_refresh else cache.load_scheme(amfi_code)
        if rec is not None and _is_disclosure_stale(rec.get("as_of_date")):
            # Stale cached record: drop it and re-fetch.
            rec = None
        if rec is None:
            raw = _fetch_from_public_holdings_api(amfi_code, cache=cache)
            if raw is None:
                raw = loader(code)
            if raw is None:
                out[code] = None
                continue
            raw.setdefault("source", SOURCE_AMFI)
            if raw.get("source") is None:
                raw["source"] = SOURCE_AMFI
            # Persist both API-sourced and local disclosure records under the
            # canonical AMFI scheme code so they survive restarts and obey
            # the monthly staleness window.
            cache.save_scheme(amfi_code, raw)
            rec = raw
        out[code] = rec
    return out




def is_target_hybrid_or_baf(name: str | None = None, category: str | None = None) -> bool:
    """Return True only for Aggressive Hybrid or Balanced Advantage / Dynamic Asset Allocation funds."""
    blob = f"{name or ''} {category or ''}".lower()
    if any(k in blob for k in ("arbitrage", "liquid", "overnight", "money market", "gilt", "corporate bond", "short duration", "medium duration", "dynamic bond", "credit risk", "floater", "banking & psu")):
        return False
    return any(
        k in blob
        for k in (
            "balanced advantage",
            "dynamic asset allocation",
            "aggressive hybrid",
            "equity & debt",
            "equity and debt",
        )
    )

def _allocation_from_sheet_rows(df_clean, wt_col, val_col, isin_col, name_col, holdings):
    """Compute realistic equity_pct and debt_pct (including cash/TREPS) from AMC section rows."""
    import re

    def _extract_pct_from_row(row) -> float | None:
        if wt_col:
            v = _to_float(row.get(wt_col))
            if v is not None and 0 < v <= 100.0:
                return v * 100.0 if v <= 1.0 else v
        vals = [
            str(c).strip() for c in row.tolist()
            if str(c).strip() and str(c).strip().lower() != "nan" and str(c).strip() != "|"
        ]
        # Prefer explicit percentage (> 1.0 and <= 100.0) if present among trailing numeric cells
        pct_candidates: list[float] = []
        dec_candidates: list[float] = []
        for cell in vals:
            fv = _to_float(cell)
            if fv is not None:
                if 1.0 < fv <= 100.0:
                    pct_candidates.append(fv)
                elif 0.0 < fv <= 1.0:
                    dec_candidates.append(fv * 100.0)
        if pct_candidates:
            return pct_candidates[-1]
        if dec_candidates:
            return dec_candidates[-1]
        return None

    eq_val = None
    debt_val = None
    cash_val = 0.0
    section = None  # "equity" | "debt"

    for _, row in df_clean.iterrows():
        cells = [
            str(c).strip() for c in row.tolist()
            if str(c).strip() and str(c).strip().lower() != "nan" and str(c).strip() != "|"
        ]
        if not cells:
            continue
        label = cells[0].lower()
        row_text = " ".join(cells).lower()
        pct = _extract_pct_from_row(row)

        if "equity & equity related" in row_text and len(row_text) < 90:
            section = "equity"
            if pct is not None and 15.0 <= pct <= 90.0:
                eq_val = pct
            continue

        if ("debt instruments" in row_text or "securitized debt" in row_text or "government securities" in row_text) and len(row_text) < 90:
            if "debt instruments" in label:
                section = "debt"
                if pct is not None and 1.0 <= pct <= 80.0:
                    debt_val = max(debt_val or 0.0, pct)
            elif section == "debt" and pct is not None and 0.0 < pct <= 80.0:
                debt_val = max(debt_val or 0.0, pct)
            continue

        if label == "total" and pct is not None:
            if section == "equity" and 15.0 <= pct <= 90.0:
                eq_val = max(eq_val or 0.0, pct)
            elif section == "debt" and 1.0 <= pct <= 80.0:
                debt_val = max(debt_val or 0.0, pct)
            continue

        if any(k in row_text for k in ("treps", "reverse repo", "cash margin", "net current assets")) and len(row_text) < 100:
            if pct is not None and -15.0 <= pct <= 60.0:
                cash_val += max(0.0, pct)

    if eq_val is not None or debt_val is not None:
        eq_f = float(eq_val or 0.0)
        debt_f = float(debt_val or 0.0)
        rem = max(0.0, 100.0 - eq_f - debt_f)
        cash_f = cash_val if (0.0 < cash_val <= rem + 2.0) else rem
        tot = eq_f + debt_f + cash_f
        if tot > 100.0:
            scale = 100.0 / tot
            eq_f *= scale
            debt_f *= scale
            cash_f *= scale
        all_debt = debt_f + cash_f
        if eq_f + all_debt > 100.0 and (eq_f + all_debt) > 0:
            scale = 100.0 / (eq_f + all_debt)
            eq_f *= scale
            all_debt *= scale
        total_d = round(max(0.0, 100.0 - eq_f), 4) if eq_f > 0 else round(debt_f + cash_f, 4)
        debt_total = round(max(0.0, 100.0 - eq_f), 4) if eq_f > 0 else round(min(100.0, debt_f + cash_f), 4)
        return {
            "equity_pct": round(eq_f, 4),
            "debt_pct": debt_total,
        }

    return scheme_allocation_from_holdings(holdings)

def import_monthly_disclosures_from_dir(
    disclosure_dir: str | Path = "data/disclosures",
    cache: SchemeAllocationCache | None = None,
    as_of_date: str | None = None,
) -> dict[str, int]:
    """Import official AMFI / AMC monthly portfolio Excel or CSV files into SchemeAllocationCache.

    Scoped strictly to Aggressive Hybrid and Balanced Advantage / Dynamic Asset Allocation schemes.
    Supports AMC layouts with title rows, ISIN + Market Value (Rs. in Lacs.) or weight columns,
    and dates such as ``30-Nov-2026`` or ``YYYY-MM-DD``.
    """
    import re
    import pandas as pd

    month_map = {
        "jan": "01", "feb": "02", "mar": "03", "apr": "04",
        "may": "05", "jun": "06", "jul": "07", "aug": "08",
        "sep": "09", "oct": "10", "nov": "11", "dec": "12",
    }

    def _infer_date(text: str) -> str:
        m = re.search(r"(20\d{2}[-_]\d{2}[-_]\d{2})", text)
        if m:
            return m.group(1).replace("_", "-")
        m_dmy = re.search(r"(\d{1,2})[-\s]([A-Za-z]{3})[-\s](20\d{2})", text)
        if m_dmy:
            dd = m_dmy.group(1).zfill(2)
            mm = month_map.get(m_dmy.group(2).lower(), "01")
            return f"{m_dmy.group(3)}-{mm}-{dd}"
        m_ym = re.search(r"(20\d{2})[-_](\d{2})", text)
        if m_ym:
            return f"{m_ym.group(1)}-{m_ym.group(2)}-28"
        return as_of_date or pd.Timestamp.today().strftime("%Y-%m-%d")

    base = Path(disclosure_dir)
    base.mkdir(parents=True, exist_ok=True)
    cache = cache or SchemeAllocationCache()
    files = sorted(
        p for p in base.rglob("*")
        if p.is_file() and p.suffix.lower() in {".xlsx", ".xls", ".csv"}
    )
    imported_schemes = 0
    imported_rows = 0

    for fpath in files:
        file_date = _infer_date(fpath.name)
        sheets: dict[str, pd.DataFrame] = {}
        try:
            if fpath.suffix.lower() == ".csv":
                sheets[fpath.stem] = pd.read_csv(fpath, header=None)
            else:
                for sname in pd.ExcelFile(fpath).sheet_names:
                    sheets[sname] = pd.read_excel(fpath, sheet_name=sname, header=None)
        except Exception:  # noqa: BLE001
            continue

        for sname, df in sheets.items():
            if df is None or df.empty or "derivative" in sname.lower():
                continue

            header_idx = None
            for idx in range(min(25, len(df))):
                row_vals = [str(v).strip().lower() for v in df.iloc[idx].tolist()]
                has_isin_or_name = any("isin" in v or "instrument" in v or "company" in v for v in row_vals)
                has_val_or_wt = any(
                    any(tok in v for tok in ("nav", "weight", "market", "value", "exposure", "%"))
                    for v in row_vals
                )
                if has_isin_or_name and has_val_or_wt:
                    header_idx = idx
                    break
            if header_idx is None:
                continue

            top_texts: list[str] = []
            for r_i in range(header_idx):
                for cell in df.iloc[r_i].tolist():
                    s = str(cell).strip()
                    if s and s.lower() != "nan" and s != "|":
                        top_texts.append(s)
            title_blob = " ".join(top_texts)
            sheet_date = _infer_date(f"{title_blob} {fpath.name}")
            eff_date = sheet_date or file_date

            icici_sheet_hints = {
                "e&df": "ICICI Prudential Equity & Debt Fund",
                "baf": "ICICI Prudential Balanced Advantage Fund",
            }
            clean_scheme_name = icici_sheet_hints.get(sname.strip().lower(), "")
            if not clean_scheme_name:
                # Pick the scheme name from title rows. Prefer explicit
                # "SCHEME NAME : <name>" cells (SBI / some AMCs label the
                # actual scheme this way), then fall back to the first
                # unique title cell mentioning Fund / Scheme.
                seen_t: list[str] = []
                for t in top_texts:
                    if t not in seen_t:
                        seen_t.append(t)
                # First pass: explicit "SCHEME NAME" / "SCHEME" label
                for i, t in enumerate(seen_t):
                    tl = t.lower()
                    if any(k in tl for k in ("scheme name", "scheme :", "fund name")):
                        # Take text after the colon if present
                        if ":" in t:
                            after_colon = t.split(":", 1)[1].strip()
                        else:
                            after_colon = ""
                        # If colon cell is empty after split, try next cell in same row
                        if not after_colon and i + 1 < len(seen_t):
                            after_colon = seen_t[i + 1].strip()
                        clean_scheme_name = after_colon
                        clean_scheme_name = re.sub(r"\s*\([^)]*\)", "", clean_scheme_name).strip()
                        break
                # Second pass: generic Fund / Advantage / Hybrid / Equity & Debt
                if not clean_scheme_name:
                    for t in seen_t:
                        if any(w in t.lower() for w in ("fund", "advantage", "hybrid", "equity & debt")):
                            clean_scheme_name = re.sub(r"\s*\([^)]*\)", "", t).strip()
                            break
            if not clean_scheme_name:
                clean_scheme_name = f"{title_blob} {sname}".strip()

            if is_debt_scheme(clean_scheme_name, title_blob):
                continue

            amfi_code = resolve_amfi_scheme_code(clean_scheme_name, clean_scheme_name)
            if not _is_amfi_scheme_code(amfi_code):
                # Fallback lookup by canonical scheme name substring
                known_map = {
                    "hdfc balanced advantage fund": "118968",
                    "icici prudential equity & debt fund": "120251",
                    "icici prudential balanced advantage fund": "120377",
                }
                for k_name, k_code in known_map.items():
                    if k_name in clean_scheme_name.lower():
                        amfi_code = k_code
                        break
            if not _is_amfi_scheme_code(amfi_code):
                continue

            raw_cols = [str(c).strip() for c in df.iloc[header_idx].tolist()]
            df_clean = df.iloc[header_idx + 1:].copy()
            # Deduplicate column names if needed
            seen_cols: dict[str, int] = {}
            uniq_cols: list[str] = []
            for c in raw_cols:
                base_c = c if c and c.lower() != "nan" else "col"
                cnt = seen_cols.get(base_c, 0) + 1
                seen_cols[base_c] = cnt
                uniq_cols.append(base_c if cnt == 1 else f"{base_c}_{cnt}")
            df_clean.columns = uniq_cols

            cols_l = {c.lower(): c for c in df_clean.columns}
            isin_col = next((c for k, c in cols_l.items() if "isin" in k), None)
            name_col = next(
                (c for k, c in cols_l.items() if any(w in k for w in ("instrument", "company", "issuer", "name"))),
                None,
            )
            wt_col = next(
                (c for k, c in cols_l.items() if any(w in k for w in ("% to nav", "% of nav", "weight", "% to net"))),
                None,
            )
            val_col = next(
                (c for k, c in cols_l.items() if any(w in k for w in ("market", "fair value", "exposure"))),
                None,
            )
            if wt_col is None and val_col is None:
                continue

            holdings = []
            for _, row in df_clean.iterrows():
                vals = [str(v).strip() for v in row.tolist() if str(v).strip() and str(v).strip().lower() != "nan" and str(v).strip() != "|"]
                if not vals:
                    continue
                isin_val = str(row.get(isin_col) or "").strip() if isin_col else ""
                if isin_val == "|":
                    isin_val = ""
                inst_val = str(row.get(name_col) or "").strip() if name_col else ""
                # Skip section headers like "EQUITY & EQUITY RELATED" or totals
                if not isin_val and not inst_val:
                    continue
                if inst_val.lower().startswith(("total", "net current assets", "grand total")):
                    continue

                wt_num = _to_float(row.get(wt_col)) if wt_col else None
                val_num = _to_float(row.get(val_col)) if val_col else None

                # If ICICI sheet has weight in trailing numeric column when wt_col wasn't named "% to nav"
                if wt_num is None and val_num is not None:
                    # Look for a small decimal/pct float after val_num in the row
                    for v in reversed(vals):
                        fv = _to_float(v)
                        if fv is not None and fv != val_num and 0 < fv <= 100:
                            wt_num = fv
                            break

                if wt_num is not None and wt_num > 0:
                    weight_pct = wt_num * 100.0 if wt_num <= 1.0 else wt_num
                elif val_num is not None and val_num > 0:
                    weight_pct = val_num
                else:
                    continue

                if not isin_val and not inst_val:
                    continue
                clean_isin = isin_val.upper() if re.match(r"^[A-Z]{2}[A-Z0-9]{10}$", isin_val.upper()) else ""
                if not clean_isin:
                    continue
                clean_isin = isin_val.upper() if re.match(r"^[A-Z]{2}[A-Z0-9]{10}$", isin_val.upper()) else ""
                if not clean_isin:
                    continue
                holdings.append({
                    "stock_isin": clean_isin,
                    "stock_name": inst_val or clean_isin,
                    "weight_pct": round(float(weight_pct), 6),
                })

            if not holdings:
                continue
            total_w = sum(h["weight_pct"] for h in holdings)
            if total_w > 0 and abs(total_w - 100.0) > 5.0 and total_w > 100.0:
                for h in holdings:
                    h["weight_pct"] = round((h["weight_pct"] / total_w) * 100.0, 6)

            alloc = _allocation_from_sheet_rows(df_clean, wt_col, val_col, isin_col, name_col, holdings)
            rec = {
                "scheme_code": amfi_code,
                "as_of_date": eff_date,
                "allocation": alloc,
                "constituents": holdings,
                "source": SOURCE_AMFI,
            }
            cache.save_scheme(amfi_code, rec)
            imported_schemes += 1
            imported_rows += len(holdings)

            # Also save under any other AMFI codes for the same fund (e.g.
            # Direct vs Regular plan variants share one portfolio disclosure).
            # This ensures portfolio data using a different AMFI code still
            # finds the imported disclosure holdings.
            try:
                results = _mfapi_search_schemes(clean_scheme_name)
                for r in results:
                    other_code = str(r.get("scheme_code") or "")
                    if (
                        other_code
                        and other_code != amfi_code
                        and _is_amfi_scheme_code(other_code)
                    ):
                        cache.save_scheme(other_code, rec)
                        imported_schemes += 1
            except Exception:  # noqa: BLE001, S110
                pass

    return {"files": len(files), "schemes": imported_schemes, "rows": imported_rows}
