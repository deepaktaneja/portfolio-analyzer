"""MF analytics integration service (Stage 7).

Assembles scheme holdings + valuations + XIRR (reusing the existing XIRR solver),
risk analytics, overlap/concentration and explainable quality assessments into a
single context consumed by the UI. Pure/deterministic given inputs.
"""
from __future__ import annotations

from datetime import date

from mf import analytics, overlap, quality
from src.mf.personal_performance import compute_mf_xirr

BUY_SIDES = frozenset({"SIP", "PURCHASE", "BUY", "LUMP_SUM", "SUBSCRIPTION",
                       "ALLOTMENT", "BONUS", "GROWTH", "ACCUMULATION", "REINVEST",
                       "SWITCH_IN", "STP_IN"})
SELL_SIDES = frozenset({"REDEMPTION", "SWITCH_OUT", "SWP", "WITHDRAW", "SELL", "STP_OUT"})
DIVIDEND_SIDES = frozenset({"IDCW", "DIVIDEND", "DIVIDEND_PAYOUT", "PAYOUT"})


# Coarse flow buckets for cross-statement deduplication.  Overlapping CAMS /
# KFintech rows often differ only in side label (``PURCHASE`` vs ``SIP``) or
# trade date (``TRXN_DATE`` vs ``POSTED_DATE`` off by 1-2 days); bucketing the
# direction and rounding amounts/units collapses those near-duplicates into one
# key while still keeping genuinely different transactions separate.
BUCKET_INFLOW = "INFLOW"
BUCKET_OUTFLOW = "OUTFLOW"
BUCKET_DIVIDEND = "DIVIDEND"


def _flow_bucket(side: str) -> str:
    """Normalize a transaction side into a coarse flow bucket.

    ``INFLOW``  -> purchases / SIPs / switch-ins
    ``OUTFLOW`` -> redemptions / switch-outs
    ``DIVIDEND``-> IDCW / dividend payouts
    Anything else keeps its own side label so unrelated flows never collide.
    """
    s = str(side or "").strip().upper()
    if s in BUY_SIDES:
        return BUCKET_INFLOW
    if s in SELL_SIDES:
        return BUCKET_OUTFLOW
    if s in DIVIDEND_SIDES:
        return BUCKET_DIVIDEND
    return f"OTHER:{s}"


def _parse_iso_date(d) -> date | None:
    """Parse a date value to ``date`` (ISO prefix), tolerant of None / bad input."""
    if d is None:
        return None
    try:
        return date.fromisoformat(str(d)[:10])
    except (ValueError, TypeError):
        return None


def _mf_duplicate_key(row: dict) -> tuple[str, str, str, float, float]:
    """Build a normalized duplicate key for MF transactions.

    Key: ``(normalized_folio, canonical_amfi_scheme_code, flow_bucket,
    round(abs(amount), 1), round(abs(units), 3))``

    The exact trade *date* is intentionally not part of the key: two rows that
    share the same folio, scheme, flow bucket and (rounded) amount/units are
    treated as duplicates whenever their dates fall within
    ``<= 3 calendar days`` of each other (see
    :func:`partition_new_mf_transactions` and the cleanup pass in
    ``reconcile_mf_schemes_by_isin``).  This absorbs KFintech CAS ``TRXN_DATE``
    vs ``POSTED_DATE`` offsets and ``PURCHASE`` vs ``SIP`` side relabels.
    """
    folio = str(row.get("folio") or "").strip().upper()
    scheme = (
        str(row.get("scheme_code") or row.get("isin") or row.get("scheme_name") or "")
        .strip()
        .upper()
    )
    side = str(row.get("side") or "").strip().upper()
    units = round(abs(float(row.get("units") or 0)), 3)
    amount = round(abs(float(row.get("amount") or 0)), 1)
    return (folio, scheme, _flow_bucket(side), amount, units)


def _is_closed_from_tx_balances(
    scheme_code: str,
    scheme_name_key: str,
    units_by_code: dict[str, float],
    units_by_name: dict[str, float],
) -> bool:
    """Prefer canonical-code balances; use a normalized name only as fallback."""
    if scheme_code in units_by_code:
        return units_by_code[scheme_code] <= 0.01
    return (
        bool(scheme_name_key)
        and scheme_name_key in units_by_name
        and units_by_name[scheme_name_key] <= 0.01
    )


def partition_new_mf_transactions(
    rows: list[dict],
    existing_rows: list[dict] | None = None,
    exclude_source_file: str | None = None,
) -> tuple[list[dict], list[dict]]:
    """Split MF transactions into new and duplicate rows.

    Duplicate detection uses ``(folio, scheme_code, flow_bucket, round(amount, 1),
    round(units, 3))`` after normalizing identifiers, sides (into coarse flow
    buckets), units and amounts.  Two rows sharing the same key are treated as
    duplicates whenever their dates fall within ``<= 3 calendar days`` of each
    other, absorbing KFintech CAS ``TRXN_DATE`` vs ``POSTED_DATE`` offsets and
    ``PURCHASE`` vs ``SIP`` side relabels.

    Rows that originate from the same ``source_file`` are never deduplicated
    against each other — multiple identical-amount SIP/STP/Switch rows inside a
    single registrar file are distinct real installments.  Deduplication only
    applies across different source files (e.g. overlapping CAMS CAS vs KFintech
    CAS).
    """
    # Index existing rows by dedup key -> list of parsed dates.
    existing_dates: dict[tuple, list[date]] = {}
    for t in existing_rows or []:
        if exclude_source_file and str(t.get("source_file") or "") == exclude_source_file:
            continue
        key = _mf_duplicate_key(t)
        d = _parse_iso_date(t.get("trade_date") or t.get("date") or t.get("posted_date"))
        existing_dates.setdefault(key, []).append((d, str(t.get("source_file") or "")))

    new_rows: list[dict] = []
    duplicate_rows: list[dict] = []
    seen_dates: dict[tuple, list[tuple[date | None, str]]] = {}
    for row in rows or []:
        key = _mf_duplicate_key(row)
        d = _parse_iso_date(row.get("trade_date") or row.get("date") or row.get("posted_date"))
        row_sf = str(row.get("source_file") or "")

        is_dup = False
        for ed, ed_sf in existing_dates.get(key, []):
            # existing_rows are previously imported: same source_file means
            # re-upload of the same file -> those ARE duplicates.
            if d is not None and ed is not None and abs((d - ed).days) <= 3:
                is_dup = True
                break
        if not is_dup:
            for sd, sd_sf in seen_dates.get(key, []):
                # Within the current batch, never deduplicate two rows from the
                # same non-empty source file — multiple identical-amount
                # SIP/STP/Switch rows inside one registrar file are distinct
                # real installments (not cross-file overlaps).
                if sd_sf and sd_sf == row_sf:
                    continue
                if d is not None and sd is not None and abs((d - sd).days) <= 3:
                    is_dup = True
                    break

        if is_dup:
            duplicate_rows.append(row)
            continue
        seen_dates.setdefault(key, []).append((d, row_sf))
        new_rows.append(row)
    return new_rows, duplicate_rows


def _scheme_valuation(txs: list[dict], nav: float | None, end_date: str) -> dict:
    units = 0.0
    invested = 0.0
    redeemed = 0.0
    for t in txs:
        side = str(t.get("side") or "").upper()
        u = abs(float(t.get("units") or 0))
        amt = abs(float(t.get("amount") or 0))
        if side in BUY_SIDES:
            units += u
            invested += amt
        elif side in SELL_SIDES:
            units = max(0.0, units - u)
            redeemed += amt
    units = max(0.0, units)
    current_value = units * nav if nav and nav > 0 else 0.0
    result = compute_mf_xirr(
        txs,
        {},
        person_id=None,
        include_closed=True,
        as_of_date=end_date,
        include_switches=True,
        include_charges=False,
        total_value_override=current_value,
    )
    return {
        "units": round(units, 4),
        "nav": nav,
        "current_value": round(current_value, 2),
        "invested": round(invested, 2),
        "redeemed": round(redeemed, 2),
        "unrealized_gain": round(current_value - max(0.0, invested - redeemed), 2),
        "xirr": result["xirr"],
        "missing_nav": not nav or nav <= 0,
    }


def build_mf_context(
    mf_transactions: list[dict],
    nav_records_by_scheme: dict[str, list[tuple[str, float]]],
    holdings_by_scheme: dict[str, list[dict]] | None = None,
    as_of_by_scheme: dict[str, str | None] | None = None,
    fund_metadata: dict[str, dict] | None = None,
    direct_holdings: dict[str, float] | None = None,
    benchmark_nav_by_scheme: dict[str, list[tuple[str, float]]] | None = None,
    end_date: str | None = None,
) -> dict:
    """Build the full MF analytics context from already-loaded inputs (deterministic)."""
    holdings_by_scheme = holdings_by_scheme or {}
    as_of_by_scheme = as_of_by_scheme or {}
    fund_metadata = fund_metadata or {}
    benchmark_nav_by_scheme = benchmark_nav_by_scheme or {}
    end_date = end_date or date.today().isoformat()
    warnings: list[str] = []

    by_scheme: dict[str, list[dict]] = {}
    for t in mf_transactions or []:
        code = str(t.get("scheme_code") or t.get("scheme_name") or "").strip()
        if code:
            by_scheme.setdefault(code, []).append(t)

    scheme_rows: list[dict] = []
    for code, txs in by_scheme.items():
        nav_series = nav_records_by_scheme.get(code, [])
        latest_nav = nav_series[-1][1] if nav_series else None
        nav_status = "ok" if nav_series else "missing"
        if latest_nav is None:
            # Fall back to the NAV quoted on the last transaction (KFintech CAS /
            # WITR statements carry PURCH_PRICE / NAV per unit) so an actively
            # held scheme with a temporarily stale cache still values.
            for t in reversed(txs or []):
                tnav = t.get("nav")
                if tnav:
                    try:
                        latest_nav = float(tnav)
                    except (TypeError, ValueError):
                        continue
                    nav_status = "fallback"
                    break
        val = _scheme_valuation(txs, latest_nav, end_date)
        summ = analytics.summarize_fund(nav_series, benchmark_nav_by_scheme.get(code)) if nav_series else {}
        meta = fund_metadata.get(code, {})
        amc = meta.get("fund_house") or txs[0].get("amc") or ""
        scheme_rows.append({
            "scheme_code": code,
            "scheme_name": meta.get("scheme_name") or txs[0].get("scheme_name") or code,
            "category": meta.get("category"),
            "expense_ratio": meta.get("expense_ratio_direct") or meta.get("expense_ratio_regular"),
            "amc": amc,
            **val,
            "analytics": summ,
            "nav_status": nav_status,
        })

    total_value = sum(r["current_value"] for r in scheme_rows)
    total_invested = sum(r["invested"] for r in scheme_rows)
    for r in scheme_rows:
        r["weight_pct"] = round(r["current_value"] / total_value * 100, 2) if total_value > 0 else 0.0

    matrix = overlap.overlap_matrix(holdings_by_scheme)
    overlap_flagged = overlap.flag_overlap(matrix["pairs"])
    overlap_max: dict[str, float] = {}
    for p in matrix["pairs"]:
        overlap_max[p["scheme_a"]] = max(overlap_max.get(p["scheme_a"], 0.0), p["weight_overlap_pct"])
        overlap_max[p["scheme_b"]] = max(overlap_max.get(p["scheme_b"], 0.0), p["weight_overlap_pct"])

    scheme_weights = {r["scheme_code"]: r["weight_pct"] for r in scheme_rows}
    indirect = overlap.look_through_exposure(scheme_weights, holdings_by_scheme)
    combined = overlap.combine_with_direct_equity(indirect, direct_holdings or {})
    sector_conc = overlap.sector_concentration(combined)
    marketcap_conc = overlap.market_cap_concentration(combined)
    scheme_asset_class = {
        r["scheme_code"]: overlap.asset_class_for_scheme(
            r["scheme_code"], r.get("category"), r.get("scheme_name")
        )
        for r in scheme_rows
    }
    asset_class_conc = overlap.asset_class_concentration(scheme_weights, scheme_asset_class)

    quality_rows: list[dict] = []
    for r in scheme_rows:
        s = r.get("analytics", {})
        quality_rows.append(quality.assess_fund_quality({
            "scheme_code": r["scheme_code"],
            "scheme_name": r["scheme_name"],
            "excess_3y": s.get("excess_3y"),
            "sharpe_ratio": s.get("sharpe_ratio"),
            "performance_consistency_1y": s.get("performance_consistency_1y"),
            "expense_ratio": r.get("expense_ratio"),
            "overlap_max": overlap_max.get(r["scheme_code"]),
        }))

    disclosures = overlap.disclosure_status(holdings_by_scheme, as_of_by_scheme)
    if holdings_by_scheme and not any(holdings_by_scheme.values()):
        warnings.append("No scheme holdings disclosures imported — overlap/indirect exposure unavailable.")

    return {
        "scheme_rows": scheme_rows,
        "total_value": round(total_value, 2),
        "total_invested": round(total_invested, 2),
        "total_unrealized_gain": round(sum(r["unrealized_gain"] for r in scheme_rows), 2),
        "overlap": matrix,
        "overlap_flagged": overlap_flagged,
        "indirect_exposure": indirect,
        "combined_exposure": combined,
        "sector_concentration": sector_conc,
        "market_cap_concentration": marketcap_conc,
        "asset_class_concentration": asset_class_conc,
        "quality": quality_rows,
        "disclosures": disclosures,
        "warnings": warnings,
    }


def _load_transactions_from_folder(folder: str) -> list[dict]:
    """Parse MF statement files (CSV/XLSX) from a folder into normalised transactions."""
    from pathlib import Path

    from mf.importers import parse_mf_statement

    p = Path(folder)
    if not p.exists():
        return []
    txs: list[dict] = []
    for f in sorted(p.rglob("*")):
        if not f.is_file() or f.suffix.lower() not in (".csv", ".xlsx", ".xls"):
            continue
        try:
            rows, _ = parse_mf_statement(str(f))
            new_rows, _duplicates = partition_new_mf_transactions(rows, txs)
            txs.extend(new_rows)
        except Exception:  # noqa: BLE001, S112
            continue
    return txs


def load_valuation_holdings(folder: str = "data/mf",
                            resolve_fn=None) -> dict[str, dict]:
    """Parse and aggregate registrar valuation snapshots under an investor folder.

    Scans ``<folder>/**/valuation/CurrentValuation*.xls*`` (or ``*.csv``).
    This supports folders containing multiple folios or people; rows sharing a
    canonical AMFI ``scheme_code`` are summed across all matching snapshots.
    Each row is canonicalized via ``resolve_fn`` /
    ``MFDataService.resolve_amfi_code`` so valuations line up with transactions.

    Returns a dict keyed by canonical scheme_code with keys: ``units``, ``nav``,
    ``market_value`` (aka current_value), ``cost_value``, ``folio``, ``amc``,
    ``scheme_name``, ``nav_date``. Zero-balance / exited schemes (units <= 0.01
    or market_value <= 100) are included so callers can tell which schemes the
    registrar no longer considers active.

    Returns ``{}`` when no valuation file is found or it cannot be parsed.
    """
    from pathlib import Path

    from mf.importers import parse_current_valuation, resolve_kfintech_amfi

    p = Path(folder)
    if not p.exists():
        return {}

    candidates = []
    for pat in ("CurrentValuation*.xls", "CurrentValuation*.xlsx",
                "CurrentValuation*.csv"):
        candidates.extend(sorted(p.rglob(pat)))
    if not candidates:
        return {}

    if resolve_fn is None:
        from mf.data import MFDataService

        resolve_fn = MFDataService(provider="mfapi").resolve_amfi_code

    out: dict[str, dict] = {}
    for val_path in sorted(set(candidates)):
        rows = parse_current_valuation(str(val_path), include_zero_balance=True)
        rows = resolve_kfintech_amfi(rows or [], resolve_fn=resolve_fn)
        for r in rows:
            code = str(r.get("scheme_code") or "").strip().upper()
            if not code:
                continue
            # When the valuation row carries no real ISIN, fall back to the raw
            # scheme_code as the lookup key. Valuation files may carry codes with
            # or without the ``P`` prefix that the local amfi_code_map uses
            # (e.g. valuation ``8145`` vs map ``P8145``), so try both forms to
            # keep valuation codes aligned with the transaction-derived codes.
            lookup_isin = r.get("isin") or ""
            code_candidates = [c for c in (lookup_isin, code) if c]
            # Valuation files may drop the leading letter of product codes
            # (e.g. valuation "MCOGT" vs map "HMCOGT", or "8017" vs "P8017").
            if code and len(code) <= 6:
                import string as _string

                code_candidates.extend(
                    letter + code for letter in _string.ascii_uppercase
                )
            resolved = None
            for candidate in code_candidates:
                resolved = resolve_fn(candidate, r.get("scheme_name") or "")
                if resolved:
                    break
            if resolved:
                code = resolved
            units = float(r.get("units") or 0)
            nav = r.get("nav")
            try:
                nav = float(nav) if nav is not None else None
            except (TypeError, ValueError):
                nav = None
            mv = float(r.get("current_value") or 0)
            cost = float(r.get("cost_value") or 0)
            if mv <= 0 and nav and units > 0:
                mv = units * nav
            folio = str(r.get("folio") or "")
            if code in out:
                existing = out[code]
                existing["units"] += units
                existing["market_value"] += mv
                existing["cost_value"] += cost
                if folio and folio not in existing["folios"]:
                    existing["folios"].append(folio)
                existing["nav_date"] = max(
                    str(existing.get("nav_date") or ""),
                    str(r.get("nav_date") or ""),
                )
                if existing["units"] > 0:
                    existing["nav"] = existing["market_value"] / existing["units"]
            else:
                out[code] = {
                    "scheme_code": code,
                    "scheme_name": r.get("scheme_name") or "",
                    "folio": folio,
                    "folios": [folio] if folio else [],
                    "amc": r.get("amc") or "",
                    "units": units,
                    "nav": nav,
                    "market_value": mv,
                    "cost_value": cost,
                    "nav_date": r.get("nav_date") or "",
                }
    return out


def load_mf_context(folder: str = "data/mf", fetch_nav: bool = False,
                    provider: str = "mfapi", direct_holdings: dict[str, float] | None = None,
                    end_date: str | None = None) -> dict:
    """Load MF data from local sources + NAV cache and build the analytics context.

    NAV fetching from AMFI/mftool is attempted only when ``fetch_nav`` is True; by
    default only the local cache is used (fast, offline, deterministic in tests).
    """
    from pathlib import Path

    from mf.data import (
        MFDataService,
        get_fund_metadata_map,
        load_fund_metadata_csv,
        load_scheme_holdings_csv,
        load_scheme_holdings_from_store,
        save_fund_metadata,
        save_scheme_holdings,
    )

    p = Path(folder)
    # Import any disclosure/metadata CSVs present in the folder.
    for name in ("holdings.csv", "fund_holdings.csv"):
        if (p / name).exists():
            save_scheme_holdings(load_scheme_holdings_csv(p / name))
    for name in ("metadata.csv", "fund_metadata.csv"):
        if (p / name).exists():
            save_fund_metadata(load_fund_metadata_csv(p / name))

    txs = _load_transactions_from_folder(folder)
    holdings_by_scheme, as_of_by_scheme = load_scheme_holdings_from_store()
    metadata = get_fund_metadata_map()

    # Gather scheme codes from transactions (fall back to disclosed schemes).
    scheme_codes = sorted({str(t.get("scheme_code") or "") for t in txs if t.get("scheme_code")})
    if not scheme_codes:
        scheme_codes = sorted(set(holdings_by_scheme) | set(metadata))

    svc = MFDataService(provider=provider)

    # Resolve KFintech (ISIN / product code) rows to 6-digit AMFI scheme codes so
    # downstream NAV fetching works automatically. The original code is kept in
    # ``_resolved_from``; dedup / FIFO / XIRR grouping below uses the resolved
    # code so CAMS + KFintech statements of the same scheme coalesce.
    from mf.importers import resolve_kfintech_amfi

    txs = resolve_kfintech_amfi(txs, resolve_fn=svc.resolve_amfi_code)

    # Once CAMS + KFintech rows share the canonical AMFI code, re-deduplicate
    # so overlapping transactions (same folio/date/scheme/side/amount/units)
    # are counted exactly once in Cost, Market Value and XIRR.
    txs, _resolved_dups = partition_new_mf_transactions(txs)

    # Re-derive scheme codes after AMFI resolution.
    scheme_codes = sorted({str(t.get("scheme_code") or "") for t in txs if t.get("scheme_code")})
    if not scheme_codes:
        scheme_codes = sorted(set(holdings_by_scheme) | set(metadata))

    nav_map: dict[str, list[tuple[str, float]]] = {}
    cached_codes = svc.cached_scheme_codes()
    for code in scheme_codes:
        if not code:
            continue
        recs, _status = svc.get_nav_history(code, use_cache=not fetch_nav)
        if not recs and cached_codes:
            # Bridge AMC product codes (e.g. P8017) to valuation codes (8017)
            # by suffix match so a valuation-seeded NAV still resolves.
            cu = code.upper()
            for cc in cached_codes:
                ccu = str(cc).upper()
                if ccu and ccu != cu and (cu.endswith(ccu) or ccu.endswith(cu)):
                    recs = svc.cached_nav_history(cc)
                    if recs:
                        break
        if recs:
            nav_map[code] = recs

    # Automatic NAV backfill: top up every imported scheme whose cached history
    # has fewer than 30 observations so active holdings never sit at
    # market_value = 0. Best-effort and failure-tolerant (offline => no-op).
    try:
        active_codes = sorted(
            {str(t.get("scheme_code") or "") for t in txs if t.get("scheme_code")}
        )
        import os as _os
        backfilled = (
            []
            if _os.environ.get("PYTEST_CURRENT_TEST")
            else svc.backfill_nav_for_schemes(active_codes, min_rows=30)
        )
        for code in backfilled:
            nav_map[code] = svc.cached_nav_history(code)
    except Exception:  # noqa: BLE001, S110 — backfill must never block import
        pass

    ctx = build_mf_context(
        txs, nav_map, holdings_by_scheme=holdings_by_scheme,
        as_of_by_scheme=as_of_by_scheme, fund_metadata=metadata,
        direct_holdings=direct_holdings, end_date=end_date,
    )
    ctx["has_mf_data"] = bool(txs or holdings_by_scheme or metadata)
    ctx["scheme_codes"] = scheme_codes
    ctx["transactions"] = txs

    # Ground-truth active holdings from the registrar valuation snapshot, so
    # exited schemes can be zeroed out in active holdings while their
    # historical cashflows stay in the pooled XIRR stream.
    try:
        ctx["valuation_holdings"] = load_valuation_holdings(folder)
    except Exception:  # noqa: BLE001 — valuation snapshot must never block import
        ctx["valuation_holdings"] = {}

    return ctx