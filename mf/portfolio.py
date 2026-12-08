"""AMFI portfolio disclosure fetching (best-effort).

Fetches scheme holding records from AMFI/AMC portfolio disclosure
exports (CSV files or CSV-over-HTTP URLs) and persists them via
``mf.data.save_scheme_holdings``. The look-through engine then picks
the records up from the store.

Also provides a best-effort adapter for the MF Forecast
"Mutual Fund Holdings" REST API (``https://mfforecast.com/api-mutual-fund-holdings``,
configured via the ``MFFORECAST_API_KEY`` env var), which yields live
``asset_allocation`` (equity/debt/cash) plus per-holding ``isin`` /
``weight_pct`` (and optionally market-cap hints) records that are
persisted into the look-through ``SchemeAllocationCache`` with
``source = "api_holdings"``. Fallback priority: ``api_holdings`` >
``amfi_file`` > ``category_estimate`` (rule-based, in the UI).
"""
from __future__ import annotations

import csv
import fnmatch
import io
import logging
import os
from pathlib import Path

from mf.data import _norm_holding_row, load_scheme_holdings_csv, save_scheme_holdings
from src.mf.lookthrough import (
    SOURCE_API,
    _fetch_from_public_holdings_api,
    allocation_from_api,
    scheme_allocation_from_holdings,
)

logger = logging.getLogger(__name__)

DEFAULT_SOURCE_PATTERNS = ("*portfolio*.csv", "*disclosure*.csv", "*amfi*.csv")
DEFAULT_FOLDER = "data/mf"

MFFORECAST_API_URL = "https://mfforecast.com/api-mutual-fund-holdings"
MFFORECAST_API_URL_ENV = "MFFORECAST_API_URL"
MFFORECAST_API_KEY_ENV = "MFFORECAST_API_KEY"


def find_amfi_portfolio_files(folder: str | Path | None = None) -> list[Path]:
    """Return candidate AMFI portfolio CSV files under *folder*."""
    folder = Path(folder) if folder else Path(DEFAULT_FOLDER)
    if not folder.is_dir():
        return []
    return sorted(
        p for p in folder.iterdir()
        if p.is_file() and any(fnmatch.fnmatch(p.name, pat) for pat in DEFAULT_SOURCE_PATTERNS)
    )


def _load_csv_text(text: str) -> list[dict]:
    """Parse CSV text into normalised holding records."""
    out: list[dict] = []
    for row in csv.DictReader(io.StringIO(text)):
        norm = _norm_holding_row(row)
        if norm:
            out.append(norm)
    return out


def _load_source(src) -> list[dict]:
    """Load holding records from a path or an http(s) CSV URL."""
    s = str(src)
    if s.startswith(("http://", "https://")):
        import urllib.request

        with urllib.request.urlopen(s, timeout=20) as f:
            text = f.read().decode("utf-8-sig", errors="replace")
        return _load_csv_text(text)
    return load_scheme_holdings_csv(s)


def _safe_load_source(src) -> list[dict]:
    """Load *src*, returning [] when it is unreadable/invalid."""
    try:
        return _load_source(src)
    except Exception:  # noqa: BLE001
        return []


def fetch_amfi_portfolios(sources=None) -> list[dict]:
    """Fetch holding records from the given sources (default: discovered files)."""
    if sources is None:
        sources = find_amfi_portfolio_files()
    records: list[dict] = []
    for src in sources or []:
        for rec in _safe_load_source(src):
            if rec not in records:
                records.append(rec)
    return records


def refresh_scheme_holdings(sources=None) -> int:
    """Fetch AMFI portfolio records and persist them. Returns count saved."""
    records = fetch_amfi_portfolios(sources)
    if not records:
        return 0
    return save_scheme_holdings(records)


# ---------------------------------------------------------------------------
# MF Forecast "Mutual Fund Holdings" REST API adapter
# ---------------------------------------------------------------------------

def _env_value(key: str) -> str | None:
    val = os.getenv(key)
    if val is None:
        return None
    val = val.strip()
    return val or None


def normalize_api_holdings_payload(scheme_code, payload) -> dict | None:
    """Normalize an MF Forecast holdings payload into a cache record.

    The payload carries ``asset_allocation`` (``equity_pct`` /
    ``debt_pct`` / ``cash_pct``) and a ``holdings`` list
    (``stock_name``, ``ticker``, ``isin``, ``weight_pct`` [+ optional
    ``market_cap``]). The API's ``asset_allocation`` is authoritative for
    the asset split; per-holding market-cap buckets (when present) feed
    the Large/Mid/Small/International look-through.
    """
    if not isinstance(payload, dict):
        return None
    code = str(payload.get("scheme_code") or payload.get("scheme")
                or payload.get("amfi_code") or scheme_code or "").strip()
    if not code:
        return None
    as_of = str(payload.get("as_of_date") or payload.get("as_of")
                 or payload.get("date") or "").strip()[:10]
    aa = payload.get("asset_allocation") or payload.get("assetAllocation") or {}
    raw = payload.get("holdings") or payload.get("holdingsList") or []
    holdings: list[dict] = []
    if isinstance(raw, list):
        for h in raw:
            if not isinstance(h, dict):
                continue
            isin = str(h.get("isin") or h.get("stock_isin") or "").strip().upper()
            if not isin:
                continue
            try:
                w = float(h["weight_pct"] if h.get("weight_pct") is not None else h.get("weight"))
            except (TypeError, ValueError):
                continue
            if w <= 0:
                continue
            holdings.append({
                "stock_isin": isin,
                "stock_name": h.get("stock_name") or h.get("name"),
                "ticker": h.get("ticker") or h.get("symbol") or "",
                "weight_pct": w,
                "market_cap": h.get("market_cap") or h.get("market_cap_bucket") or h.get("cap"),
                "sector": h.get("sector"),
            })
    if not holdings and not aa:
        return None
    if aa:
        allocation = allocation_from_api(aa, holdings)
    else:
        allocation = scheme_allocation_from_holdings(holdings)
    return {
        "scheme_code": code,
        "as_of_date": as_of,
        "allocation": allocation,
        "constituents": holdings,
        "source": SOURCE_API,
    }


class MFForecastHoldingsProvider:
    """Adapter for the MF Forecast "Mutual Fund Holdings" REST API.

    Configured via the ``MFFORECAST_API_KEY`` env var (or explicit
    ``api_key``). The base URL defaults to
    ``https://mfforecast.com/api-mutual-fund-holdings`` and can be
    overridden via the ``MFFORECAST_API_URL`` env var.
    """

    name = "mfforecast"

    def __init__(self, api_key=None, timeout: float = 20.0, base_url: str | None = None):
        self.api_key = api_key if api_key is not None else _env_value(MFFORECAST_API_KEY_ENV)
        self.base_url = base_url or _env_value(MFFORECAST_API_URL_ENV) or MFFORECAST_API_URL
        self.timeout = timeout

    @property
    def is_configured(self) -> bool:
        return bool(self.api_key)

    def _get(self, scheme_code: str):
        import httpx

        resp = httpx.get(
            self.base_url,
            params={"scheme_code": str(scheme_code)},
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Accept": "application/json",
            },
            timeout=self.timeout,
        )
        if resp.status_code != 200:
            try:
                body = str(resp.text or "")[:200]
            except Exception:  # noqa: BLE001
                body = ""
            logger.warning(
                "MFForecast API non-200: url=%s status=%s body=%s",
                self.base_url, resp.status_code, body,
            )
            resp.raise_for_status()
        return resp.json()

    def fetch(self, scheme_code: str) -> dict | None:
        """Fetch one scheme's holdings payload; ``None`` when unavailable."""
        if not self.is_configured:
            return None
        try:
            payload = self._get(scheme_code)
        except Exception:  # noqa: BLE001
            return None
        if not isinstance(payload, dict):
            return None
        return normalize_api_holdings_payload(scheme_code, payload)


def fetch_api_holdings(scheme_codes, provider=None) -> dict[str, dict]:
    """Fetch holdings records for the given scheme codes via the API."""
    provider = provider or MFForecastHoldingsProvider()
    if not provider.is_configured:
        return {}
    out: dict[str, dict] = {}
    for code in scheme_codes or []:
        rec = provider.fetch(code)
        if rec is not None:
            out[code] = rec
    return out


def refresh_scheme_holdings_from_api(scheme_codes, cache=None, provider=None) -> dict:
    """Fetch MF Forecast holdings and persist them into the look-through cache.

    Returns ``{"api": <count saved>, "requested": <n>}``.
    """
    from src.mf.lookthrough import SchemeAllocationCache

    cache = cache or SchemeAllocationCache()
    provider = provider or MFForecastHoldingsProvider()
    requested = len(scheme_codes or [])
    if not provider.is_configured:
        return {"api": 0, "requested": requested}
    records = fetch_api_holdings(scheme_codes, provider=provider)
    for code in scheme_codes or []:
        rec = records.get(code)
        if rec is not None:
            cache.save_scheme(code, rec)
    return {"api": len(records), "requested": requested}


def refresh_scheme_holdings_public(scheme_codes, cache=None) -> dict[str, dict]:
    """Refresh look-through records for the given schemes via the public holdings API.

    Uses ``_fetch_from_public_holdings_api`` (which persists each record
    into the ``SchemeAllocationCache`` with ``source = SOURCE_API``).
    ICICI/AMC product codes are bridged to 6-digit AMFI scheme codes
    (via ``resolve_amfi_scheme_code``) before the API call, since the
    public holdings API expects AMFI codes.
    Arbitrage / Debt schemes are skipped (never fetched from the public API).
    Returns ``{scheme_code: record}`` for the schemes that were fetched.
    """
    from src.mf.lookthrough import (
        SchemeAllocationCache,
        _is_amfi_scheme_code,
        resolve_amfi_scheme_code,
    )

    cache = cache if cache is not None else SchemeAllocationCache()
    out: dict[str, dict] = {}
    for code in scheme_codes or []:
        amfi_code = resolve_amfi_scheme_code(code)
        if not _is_amfi_scheme_code(amfi_code):
            amfi_code = code
        rec = _fetch_from_public_holdings_api(amfi_code, cache=cache)
        if rec is not None:
            out[code] = rec
    return out


def refresh_all_holdings(scheme_codes, cache=None, provider=None) -> dict:
    """Refresh API (priority 1) then AMFI file (priority 2) holdings."""
    provider = provider or MFForecastHoldingsProvider()
    codes = list(scheme_codes or [])
    result: dict = {"api": 0, "amfi": 0}
    if provider.is_configured:
        result.update(refresh_scheme_holdings_from_api(codes, cache=cache, provider=provider))
    n = refresh_scheme_holdings()
    result["amfi"] = n
    return result
