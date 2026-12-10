"""MF data integration (Stage 7): NAV providers, cache, and disclosure/metadata loaders.

- NAV sources: AMFI/MFAPI.in (free, primary) or mftool (optional if installed).
- Caching: persisted to ``mf_nav_cache`` (isolated analytics DB) with source +
  provider + fetched_at, and freshness helpers.
- Disclosures (scheme stock holdings) and fund metadata are loaded from
  user-provided AMFI/AMC CSVs with explicit source tracking — never invented.

Network access is best-effort and always failure-tolerant; callers receive an
empty result plus a warning rather than an exception.
"""
from __future__ import annotations

import csv
import sqlite3
from datetime import UTC, date, datetime
from pathlib import Path

from mf.importers import _norm_isin
from mf.service import _flow_bucket, _parse_iso_date
from models.mf_analytics import (
    MFFundMeta,
    MFNavCache,
    MFSchemeHolding,
    get_mf_analytics_session,
)

MFAPI_BASE = "https://api.mfapi.in/mf"

# Local lookup table (data/mf_lookthrough.sqlite3) mapping AMC/product codes and
# scheme names to their 6-digit AMFI scheme codes. Populated separately; never
# invented here.
_AMFI_CODE_MAP_DB = "data/mf_lookthrough.sqlite3"

# AMFI's master scheme list (NAVAll.txt): every AMFI scheme with its ISIN column.
# Used as a best-effort ISIN -> 6-digit AMFI code search when the local map misses.
_AMFI_NAV_ALL_URL = "https://portal.amfiindia.com/spages/NAVAll.txt"


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _parse_mfapi_date(d: str) -> str | None:
    """MFAPI returns DD-MM-YYYY; normalise to ISO YYYY-MM-DD."""
    for fmt in ("%d-%m-%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(str(d).strip(), fmt).date().isoformat()
        except ValueError:
            continue
    return None


class MFAPINavProvider:
    """Free AMFI-nav provider via api.mfapi.in (scheme_code = AMFI code)."""

    name = "mfapi"

    def __init__(self, timeout: float = 15.0):
        self.timeout = timeout

    def _get(self, scheme_code: str) -> dict | None:
        try:
            import httpx
            resp = httpx.get(f"{MFAPI_BASE}/{scheme_code}", timeout=self.timeout)
            resp.raise_for_status()
            return resp.json()
        except Exception:  # noqa: BLE001
            return None

    def get_nav_history(self, scheme_code: str) -> list[tuple[str, float]]:
        payload = self._get(scheme_code)
        if not payload:
            return []
        out: list[tuple[str, float]] = []
        for row in payload.get("data", []) or []:
            iso = _parse_mfapi_date(row.get("date", ""))
            try:
                nav = float(row.get("nav"))
            except (TypeError, ValueError):
                continue
            if iso and nav > 0:
                out.append((iso, nav))
        out.sort(key=lambda x: x[0])
        return out

    def get_scheme_details(self, scheme_code: str) -> dict:
        payload = self._get(scheme_code) or {}
        meta = payload.get("meta", {}) or {}
        return {
            "scheme_code": scheme_code,
            "scheme_name": meta.get("scheme_name"),
            "fund_house": meta.get("fund_house"),
            "category": meta.get("scheme_category"),
            "source": "mfapi",
        }


class MftoolNavProvider:
    """Optional provider using the ``mftool`` package if installed."""

    name = "mftool"

    def get_nav_history(self, scheme_code: str) -> list[tuple[str, float]]:
        try:
            from mftool import Mftool  # type: ignore
        except ImportError:
            return []
        try:
            mf = Mftool()
            hist = mf.get_scheme_historical_nav(scheme_code) or {}
            rows = hist.get("data", []) if isinstance(hist, dict) else []
            out = []
            for row in rows:
                iso = _parse_mfapi_date(row.get("date", ""))
                try:
                    nav = float(row.get("nav"))
                except (TypeError, ValueError):
                    continue
                if iso and nav > 0:
                    out.append((iso, nav))
            out.sort(key=lambda x: x[0])
            return out
        except Exception:  # noqa: BLE001
            return []

    def get_scheme_details(self, scheme_code: str) -> dict:
        try:
            from mftool import Mftool  # type: ignore
            mf = Mftool()
            return {"scheme_code": scheme_code, "scheme_name": mf.get_scheme_quote(scheme_code) or None, "source": "mftool"}
        except Exception:  # noqa: BLE001
            return {"scheme_code": scheme_code, "source": "mftool"}


PROVIDERS = {"mfapi": MFAPINavProvider, "mftool": MftoolNavProvider}


class MFDataService:
    """Coordinates NAV providers + the analytics cache with freshness tracking."""

    def __init__(self, provider: str = "mfapi", session=None):
        self.provider_name = provider
        self._provider = PROVIDERS.get(provider, MFAPINavProvider)()
        self._session = session

    def _ctx(self):
        from contextlib import contextmanager

        @contextmanager
        def _cm():
            if self._session is not None:
                yield self._session
            else:
                s = get_mf_analytics_session()
                try:
                    yield s
                finally:
                    s.close()

        return _cm()

    def cached_nav_history(self, scheme_code: str) -> list[tuple[str, float]]:
        """Read NAV history from the analytics cache (no network).

        Records are deduplicated by ``as_of_date``, sorted ascending by date,
        and filtered to ``nav > 0``.  Corrupted or stale entries (nav <= 0)
        are silently dropped so that downstream analytics never see a zero or
        negative NAV.
        """
        with self._ctx() as s:
            rows = (
                s.query(MFNavCache)
                .filter_by(scheme_code=scheme_code)
                .order_by(MFNavCache.as_of_date)
                .all()
            )
        # De-duplicate by as_of_date and keep only positive NAVs
        seen: set[str] = set()
        out: list[tuple[str, float]] = []
        for r in rows:
            if r.as_of_date in seen:
                continue
            seen.add(r.as_of_date)
            nav = float(r.nav)
            if nav > 0:
                out.append((r.as_of_date, nav))
        return out

    def cached_scheme_codes(self) -> list[str]:
        """Distinct scheme codes that have cached NAV observations."""
        with self._ctx() as s:
            rows = s.query(MFNavCache.scheme_code).distinct().all()
            return [r[0] for r in rows if r[0]]

    def _store_nav(self, scheme_code: str, records: list[tuple[str, float]]) -> None:
        if not records:
            return
        with self._ctx() as s:
            for iso, nav in records:
                row = (
                    s.query(MFNavCache)
                    .filter_by(scheme_code=scheme_code, as_of_date=iso)
                    .first()
                )
                if row is None:
                    row = MFNavCache(
                        scheme_code=scheme_code, as_of_date=iso, nav=nav,
                        source="amfi", provider=self.provider_name, fetched_at=_now_iso(),
                    )
                    s.add(row)
                else:
                    row.nav = nav
                    row.provider = self.provider_name
                    row.fetched_at = _now_iso()
            s.commit()

    def store_nav_records(self, scheme_code: str, records, source: str = "amfi_disclosure") -> int:
        """Upsert explicit NAV observations (e.g. from a current-valuation statement).

        ``records`` is an iterable of ``(iso_date, nav)``. Returns the number of
        rows written. Empty/invalid observations are ignored.
        """
        clean: list[tuple[str, float]] = []
        for d, v in records or []:
            try:
                iso = str(d)[:10]
                nav = float(v)
            except (TypeError, ValueError):
                continue
            if iso and len(iso) == 10 and nav > 0:
                clean.append((iso, nav))
        if not clean:
            return 0
        with self._ctx() as s:
            n = 0
            for iso, nav in clean:
                row = (
                    s.query(MFNavCache)
                    .filter_by(scheme_code=scheme_code, as_of_date=iso)
                    .first()
                )
                if row is None:
                    row = MFNavCache(
                        scheme_code=scheme_code, as_of_date=iso, nav=nav,
                        source=source, provider=self.provider_name, fetched_at=_now_iso(),
                    )
                    s.add(row)
                else:
                    row.nav = nav
                    row.source = source
                    row.provider = self.provider_name
                    row.fetched_at = _now_iso()
                n += 1
            s.commit()
            return n

    def get_nav_history(self, scheme_code: str, use_cache: bool = True) -> tuple[list[tuple[str, float]], str]:
        """Return (nav_records, status). Status: cache|fetched|empty."""
        cached = self.cached_nav_history(scheme_code) if use_cache else []
        if cached:
            return cached, "cache"
        fetched = self._provider.get_nav_history(scheme_code)
        if fetched:
            self._store_nav(scheme_code, fetched)
            return fetched, "fetched"
        return [], "empty"

    def get_latest_nav(self, scheme_code: str, use_cache: bool = True) -> float | None:
        records, _ = self.get_nav_history(scheme_code, use_cache=use_cache)
        return records[-1][1] if records else None

    def nav_freshness(self, scheme_code: str) -> dict:
        """Return latest cached NAV date + age in days."""
        records = self.cached_nav_history(scheme_code)
        if not records:
            return {"scheme_code": scheme_code, "latest_date": None, "age_days": None, "status": "missing"}
        latest = records[-1][0]
        try:
            age = (date.today() - date.fromisoformat(latest)).days
        except ValueError:
            age = None
        return {"scheme_code": scheme_code, "latest_date": latest, "age_days": age,
                "status": "ok" if (age is not None and age <= 7) else "stale"}

    def get_scheme_details(self, scheme_code: str) -> dict:
        details = self._provider.get_scheme_details(scheme_code)
        self._store_metadata(details)
        return details

    def _store_metadata(self, details: dict) -> None:
        if not details:
            return
        with self._ctx() as s:
            row = s.query(MFFundMeta).filter_by(scheme_code=details["scheme_code"]).first()
            if row is None:
                row = MFFundMeta(scheme_code=details["scheme_code"])
                s.add(row)
            row.scheme_name = details.get("scheme_name") or row.scheme_name
            row.fund_house = details.get("fund_house") or row.fund_house
            row.category = details.get("category") or row.category
            row.source = details.get("source") or "mfapi"
            row.fetched_at = _now_iso()
            s.commit()

    # ------------------------------------------------------------------
    # ISIN / scheme-name -> 6-digit AMFI scheme-code resolution
    # ------------------------------------------------------------------
    def resolve_amfi_code(
        self, isin: str | None, scheme_name: str | None
    ) -> str | None:
        """Resolve an ISIN / scheme name to a 6-digit AMFI scheme code.

        Resolution order:
          1. Local ``amfi_code_map`` table (product code / scheme name -> AMFI code).
          2. Best-effort network search (``_search_scheme_by_isin``; tolerates
             failure and is monkeypatchable in tests).

        Returns the resolved 6-digit code, or ``None`` when unresolvable so
        callers degrade gracefully (downstream NAV fetching keeps the original
        code and simply reports ``missing``).
        """
        isin = (isin or "").strip() or None
        scheme_name = (scheme_name or "").strip() or None
        if not isin and not scheme_name:
            return None
        resolved = _lookup_amfi_code_map(isin, scheme_name)
        if resolved:
            return resolved
        return self._search_scheme_by_isin(isin) if isin else None

    def _search_scheme_by_isin(self, isin: str) -> str | None:
        """Network search for an AMFI code by ISIN (best-effort).

        Looks the ISIN up in AMFI's master scheme list (NAVAll.txt). The result
        is cached on the service instance so a page render fetches the master
        list at most once. Network failures are tolerated and callers degrade
        gracefully (downstream NAV fetching keeps the original code).
        """
        key = (isin or "").strip().upper()
        if not key or len(key) != 12 or not key.isalnum():
            return None
        mapping = getattr(self, "_amfi_master_map", None)
        if mapping is None:
            mapping = self._load_amfi_master_map()
            self._amfi_master_map = mapping
        return mapping.get(key)

    def _load_amfi_master_map(self) -> dict[str, str]:
        """Download AMFI's NAVAll.txt and return {ISIN: 6-digit AMFI scheme code}.

        Returns an empty dict on network/HTTP failure so callers degrade
        gracefully offline.
        """
        import httpx

        try:
            resp = httpx.get(_AMFI_NAV_ALL_URL, timeout=10.0, follow_redirects=True)
            resp.raise_for_status()
        except Exception:  # noqa: BLE001 — offline or AMFI unreachable
            return {}
        mapping: dict[str, str] = {}
        for line in resp.text.splitlines():
            parts = [p.strip().strip('"') for p in line.split(";")]
            if len(parts) < 3 or not parts[0].isdigit():
                continue  # skip headers / category / AMC banner lines
            scheme_code = parts[0]
            for field in parts[1:3]:  # ISIN (div payout / growth), ISIN (reinvest)
                isin = field.upper()
                if len(isin) == 12 and isin.isalnum() and isin[:2].isalpha():
                    mapping.setdefault(isin, scheme_code)
        return mapping

    def backfill_nav_for_schemes(
        self, scheme_codes: list[str], min_rows: int = 0
    ) -> dict[str, float]:
        """Fetch + cache NAV history for schemes with sparse cache.

        For each scheme code with fewer than ``min_rows`` cached observations,
        ``get_nav_history`` fetches from the configured provider and upserts the
        result (full history, so a partial cache is topped up). Network failures
        are tolerated per scheme. Schemes whose cache already holds
        ``>= min_rows`` observations are skipped.

        With the default ``min_rows=0`` the previous behaviour is preserved:
        schemes with no cached observations are fetched, schemes with any cache
        are skipped.

        Returns ``{scheme_code: latest_nav}`` for schemes that now have a cached
        NAV.
        """
        results: dict[str, float] = {}
        threshold = min_rows or 1
        for code in scheme_codes or []:
            if not code:
                continue
            recs = self.cached_nav_history(code)
            if len(recs) >= threshold:
                continue
            try:
                fetched = self._provider.get_nav_history(code)
            except Exception:  # noqa: BLE001 — network failures tolerated
                fetched = []
            if fetched:
                self._store_nav(code, fetched)
                results[code] = fetched[-1][1]
        return results


def _lookup_amfi_code_map(
    isin: str | None, scheme_name: str | None
) -> str | None:
    """Best-effort lookup of a 6-digit AMFI code from the local
    ``amfi_code_map`` table.

    The table maps AMC/product codes (e.g. ``P8017``) and scheme names to their
    6-digit AMFI scheme code. Matched case-insensitively on scheme name
    (exact, then contains) or exactly on code. Returns the first match, else
    ``None``.
    """
    from pathlib import Path

    db = Path(_AMFI_CODE_MAP_DB)
    if not db.exists():
        return None
    try:
        con = sqlite3.connect(str(db))
        try:
            rows = con.execute(
                "SELECT amfi_code, scheme_name, code FROM amfi_code_map"
            ).fetchall()
        finally:
            con.close()
    except Exception:  # noqa: BLE001 — table may be absent/uninitialised
        return None
    name_l = (scheme_name or "").lower()
    isin_l = (isin or "").lower().strip()
    exact = None
    contains = None
    for amfi_code, sname, code in rows:
        if not amfi_code:
            continue
        ac = str(amfi_code).strip()
        if sname and name_l and sname.lower() == name_l:
            return ac
        if name_l and name_l in str(sname or "").lower():
            contains = ac
        if isin_l and code and isin_l == str(code).lower().strip():
            exact = ac
    return exact or contains


def reconcile_mf_schemes_by_isin(db_path: str = "data/portfolio.sqlite3") -> dict:
    """One-time DB migration/cleanup: canonicalise MF schemes by ISIN.

    Reads ``mf_transactions`` from ``db_path`` (default ``data/portfolio.sqlite3``),
    normalises every stored ISIN, resolves each ISIN (or product-code stub held in
    ``scheme_code``) to a single canonical 6-digit AMFI scheme code via
    :class:`MFDataService` (the ``amfi_code_map`` table in
    ``data/mf_lookthrough.sqlite3``, then AMFI's master scheme list), rewrites
    ``scheme_code`` to the canonical code, and merges duplicate transactions
    across overlapping CAMS + KFintech statements keyed on

        (normalized_folio, canonical_amfi_code, flow_bucket,
         round(abs(amount), 1), round(abs(units), 3))

    where ``flow_bucket`` is ``INFLOW`` / ``OUTFLOW`` / ``DIVIDEND`` (coarse
    direction).  Two rows sharing the same key are treated as duplicates whenever
    their trade dates fall within ``<= 3 calendar days`` of each other, absorbing
    KFintech CAS ``TRXN_DATE`` vs ``POSTED_DATE`` offsets and ``PURCHASE`` vs
    ``SIP`` side relabels.  So overlapping transactions are counted exactly once
    in Cost, Market Value and XIRR. Idempotent: safe to re-run (the second run
    merges nothing).

    Returns a stats dict with keys ``rows``, ``isins_normalised``,
    ``schemes_resolved``, ``duplicate_keys`` and ``rows_merged``.
    """
    import os

    db_path = str(db_path)
    stats = {
        "rows": 0,
        "isins_normalised": 0,
        "schemes_resolved": 0,
        "duplicate_keys": 0,
        "rows_merged": 0,
    }
    if not os.path.exists(db_path):
        stats["skipped"] = "db_missing"
        return stats

    svc = MFDataService()  # offline-safe: local map first, AMFI master list best-effort

    con = sqlite3.connect(db_path)
    try:
        tables = {
            r[0] for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "mf_transactions" not in tables:
            stats["skipped"] = "no_mf_transactions_table"
            return stats

        cols = {r[1] for r in con.execute("PRAGMA table_info(mf_transactions)").fetchall()}
        # Idempotent migration: carry ISIN + folio on the transaction rows.
        for col in ("isin", "folio"):
            if col not in cols:
                try:
                    con.execute(f"ALTER TABLE mf_transactions ADD COLUMN {col} TEXT")
                except sqlite3.OperationalError:  # race / already added
                    pass
        con.commit()
        cols = {r[1] for r in con.execute("PRAGMA table_info(mf_transactions)").fetchall()}

        rows = con.execute(
            "SELECT id, folio, scheme_code, trade_date, side, units, amount, "
            "isin, notes, source_file FROM mf_transactions"
        ).fetchall()
    finally:
        con.close()

    stats["rows"] = len(rows)
    updates: list[tuple] = []
    deletes: list[int] = []
    by_key: dict[tuple, list[dict]] = {}

    # Build the set of (folio, isin) pairs already covered by KFintech CAS files
    # so CAMS rows for the same folio+ISIN can be skipped (avoid double counting
    # schemes that are 0.000 units in KFintech CAS but still appear in CAMS CAS).
    kfintech_folio_isin: set[tuple[str, str]] = set()
    for (rid, folio, scheme_code, trade_date, side, units, amount, stored_isin,
         notes, source_file) in rows:
        sf = str(source_file or "").lower()
        # KFintech CAS detail files match "*Details.xls" / "*Details.xlsx".
        if "details" in sf:
            folio_n = str(folio or "").strip().upper()
            isin_n = _norm_isin(stored_isin)
            if folio_n and isin_n:
                kfintech_folio_isin.add((folio_n, isin_n))

    for (rid, folio, scheme_code, trade_date, side, units, amount, stored_isin,
         notes, source_file) in rows:
        folio_n = str(folio or "").strip().upper()
        isin_n = _norm_isin(stored_isin)
        scheme = str(scheme_code or "").strip()
        side_n = str(side or "").strip().upper()
        row_sf = str(source_file or "").lower()
        try:
            units_f = float(units or 0)
        except (TypeError, ValueError):
            units_f = 0.0
        try:
            amount_f = float(amount or 0)
        except (TypeError, ValueError):
            amount_f = 0.0

        # Skip CAMS rows for folio+ISIN already covered by KFintech CAS.
        if ("details" not in row_sf) and (folio_n, isin_n) in kfintech_folio_isin:
            continue

        # Resolve to one canonical 6-digit AMFI code per ISIN.
        resolved = None
        if isin_n:
            resolved = svc.resolve_amfi_code(isin_n, None)
        if not resolved and scheme:
            # scheme_code may itself carry an AMC product stub (e.g. K123D).
            resolved = _lookup_amfi_code_map(scheme, None)

        key_scheme = resolved or isin_n or scheme.upper()
        if resolved and resolved != scheme:
            stats["schemes_resolved"] += 1
            new_notes = f"{notes or ''} | reconciled {scheme} -> {resolved}".strip(" |")
            updates.append((rid, resolved, isin_n, new_notes))
        elif isin_n and str(stored_isin or "").strip() != isin_n:
            stats["isins_normalised"] += 1
            updates.append((rid, scheme, isin_n, notes))

        # Normalized dedup key (no date — the <=3-day window is applied below).
        key = (folio_n, key_scheme, _flow_bucket(side_n),
               round(abs(amount_f), 1), round(abs(units_f), 3))
        by_key.setdefault(key, []).append(
            {"id": rid, "scheme": scheme, "date": _parse_iso_date(trade_date),
             "source_file": str(source_file or "")}
        )

    # Merge duplicate keys: cluster rows sharing the same key whose trade dates
    # fall within <= 3 calendar days of each other (chained transitively).
    # Rows from the same source_file are never deduplicated (multiple identical
    # SIP/STP/Switch rows inside one registrar file are distinct installments).
    # Keep the lowest id (first imported) per cluster, delete the rest.
    for key, members in by_key.items():
        # Sort by date (None last), then by id for deterministic ordering.
        members.sort(key=lambda m: (m["date"] is None, m["date"], m["id"]))
        clusters: list[list[dict]] = []
        for m in members:
            placed = False
            if m["date"] is not None:
                for cluster in clusters:
                    if any(
                        cm["date"] is not None
                        and abs((m["date"] - cm["date"]).days) <= 3
                        and not (
                            cm["source_file"]
                            and cm["source_file"] == m["source_file"]
                        )
                        for cm in cluster
                    ):
                        cluster.append(m)
                        placed = True
                        break
            if not placed:
                clusters.append([m])

        for cluster in clusters:
            if len(cluster) > 1:
                stats["duplicate_keys"] += 1
                cluster.sort(key=lambda m: m["id"])
                deletes.extend(m["id"] for m in cluster[1:])
                stats["rows_merged"] += len(cluster) - 1

    if updates or deletes:
        con = sqlite3.connect(db_path)
        try:
            for rid, scheme_code, isin_n, notes in updates:
                con.execute(
                    "UPDATE mf_transactions SET scheme_code=?, isin=?, notes=? WHERE id=?",
                    (scheme_code, isin_n or None, notes or None, rid),
                )
            for rid in deletes:
                con.execute("DELETE FROM mf_transactions WHERE id=?", (rid,))
            con.commit()
        finally:
            con.close()

    return stats


def is_fresh(as_of_date: str | None, max_days: int = 45) -> bool:
    """True if ``as_of_date`` is within ``max_days`` of today."""
    if not as_of_date:
        return False
    try:
        return (date.today() - date.fromisoformat(str(as_of_date)[:10])).days <= max_days
    except (ValueError, TypeError):
        return False


def _norm_holding_row(row: dict) -> dict | None:
    isin = str(row.get("stock_isin") or row.get("isin") or "").strip().upper()
    scheme = str(row.get("scheme_code") or row.get("scheme") or "").strip()
    try:
        weight = float(row.get("weight_pct") or row.get("weight") or 0)
    except (TypeError, ValueError):
        return None
    as_of = str(row.get("as_of_date") or row.get("as_of") or "").strip()[:10]
    if not isin or not scheme or weight <= 0:
        return None
    return {
        "scheme_code": scheme,
        "as_of_date": as_of,
        "stock_isin": isin,
        "stock_name": row.get("stock_name") or row.get("name"),
        "weight_pct": weight,
        "sector": row.get("sector"),
        "market_cap": row.get("market_cap") or row.get("cap"),
        "source": row.get("source") or "amfi_disclosure",
    }


def load_scheme_holdings_csv(path: str | Path) -> list[dict]:
    """Load scheme holdings disclosures from a CSV (AMFI/AMC factsheet export)."""
    p = Path(path)
    if not p.exists():
        return []
    out: list[dict] = []
    with p.open("r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            norm = _norm_holding_row(row)
            if norm:
                out.append(norm)
    return out


def save_scheme_holdings(records: list[dict], session=None) -> int:
    """Persist normalised holding records into the analytics DB. Returns count saved."""
    if not records:
        return 0

    def _do(s):
        n = 0
        for rec in records:
            row = (
                s.query(MFSchemeHolding)
                .filter_by(
                    scheme_code=rec["scheme_code"],
                    as_of_date=rec["as_of_date"],
                    stock_isin=rec["stock_isin"],
                )
                .first()
            )
            if row is None:
                row = MFSchemeHolding(
                    scheme_code=rec["scheme_code"], as_of_date=rec["as_of_date"],
                    stock_isin=rec["stock_isin"],
                )
                s.add(row)
            row.stock_name = rec.get("stock_name")
            row.weight_pct = rec["weight_pct"]
            row.sector = rec.get("sector")
            row.market_cap = rec.get("market_cap")
            row.source = rec.get("source")
            row.fetched_at = _now_iso()
            n += 1
        s.commit()
        return n

    if session is not None:
        return _do(session)
    s = get_mf_analytics_session()
    try:
        return _do(s)
    finally:
        s.close()


def load_scheme_holdings_from_store(session=None) -> tuple[dict[str, list[dict]], dict[str, str | None]]:
    """Return latest disclosed holdings per scheme + their as_of_date map."""
    def _do(s):
        rows = s.query(MFSchemeHolding).all()
        latest: dict[str, str] = {}
        for r in rows:
            if r.scheme_code not in latest or (r.as_of_date and r.as_of_date > latest[r.scheme_code]):
                latest[r.scheme_code] = r.as_of_date
        holdings: dict[str, list[dict]] = {sc: [] for sc in latest}
        for r in rows:
            if r.as_of_date == latest.get(r.scheme_code):
                holdings[r.scheme_code].append({
                    "stock_isin": r.stock_isin,
                    "stock_name": r.stock_name,
                    "weight_pct": float(r.weight_pct),
                    "sector": r.sector,
                    "market_cap": r.market_cap,
                })
        return holdings, latest

    if session is not None:
        return _do(session)
    s = get_mf_analytics_session()
    try:
        return _do(s)
    finally:
        s.close()


def _to_float(v):
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def load_fund_metadata_csv(path: str | Path) -> list[dict]:
    """Load fund metadata (category, benchmark, expense ratio, AUM, manager) from CSV."""
    p = Path(path)
    if not p.exists():
        return []
    out: list[dict] = []
    with p.open("r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            code = str(row.get("scheme_code") or "").strip()
            if not code:
                continue
            out.append({
                "scheme_code": code,
                "scheme_name": row.get("scheme_name"),
                "fund_house": row.get("fund_house"),
                "category": row.get("category"),
                "benchmark": row.get("benchmark"),
                "expense_ratio_regular": _to_float(row.get("expense_ratio_regular")),
                "expense_ratio_direct": _to_float(row.get("expense_ratio_direct")),
                "aum_crore": _to_float(row.get("aum_crore")),
                "fund_manager": row.get("fund_manager"),
                "as_of_date": str(row.get("as_of_date") or "")[:10] or None,
                "source": row.get("source") or "amfi_disclosure",
            })
    return out


def save_fund_metadata(records: list[dict], session=None) -> int:
    """Persist fund metadata records into the analytics DB. Returns count saved."""
    if not records:
        return 0

    def _do(s):
        n = 0
        for rec in records:
            row = s.query(MFFundMeta).filter_by(scheme_code=rec["scheme_code"]).first()
            if row is None:
                row = MFFundMeta(scheme_code=rec["scheme_code"])
                s.add(row)
            for field in ("scheme_name", "fund_house", "category", "benchmark",
                          "expense_ratio_regular", "expense_ratio_direct", "aum_crore",
                          "fund_manager", "as_of_date", "source"):
                if rec.get(field) is not None:
                    setattr(row, field, rec[field])
            row.fetched_at = _now_iso()
            n += 1
        s.commit()
        return n

    if session is not None:
        return _do(session)
    s = get_mf_analytics_session()
    try:
        return _do(s)
    finally:
        s.close()


def get_fund_metadata_map(session=None) -> dict[str, dict]:
    """Return {scheme_code: metadata-dict} from the analytics DB."""
    def _do(s):
        out: dict[str, dict] = {}
        for r in s.query(MFFundMeta).all():
            out[r.scheme_code] = {
                "scheme_code": r.scheme_code, "scheme_name": r.scheme_name,
                "fund_house": r.fund_house, "category": r.category, "benchmark": r.benchmark,
                "expense_ratio_regular": float(r.expense_ratio_regular) if r.expense_ratio_regular is not None else None,
                "expense_ratio_direct": float(r.expense_ratio_direct) if r.expense_ratio_direct is not None else None,
                "aum_crore": float(r.aum_crore) if r.aum_crore is not None else None,
                "fund_manager": r.fund_manager, "as_of_date": r.as_of_date, "source": r.source,
            }
        return out

    if session is not None:
        return _do(session)
    s = get_mf_analytics_session()
    try:
        return _do(s)
    finally:
        s.close()

        s.close()