"""ICICI portfolio transaction-history importer (XLS/XLSX/TSV/CSV)."""
from __future__ import annotations

import csv
import os
import re
import sqlite3
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd

from importers.base import NormalizedTransaction, fingerprint_transaction

COLUMN_ALIASES = {
    "symbol": {"stocksymbol", "symbol", "scrip", "scripname", "stock"},
    "security": {"companyname", "securityname", "security", "name"},
    "isin": {"isincode", "isin", "isinnumber", "isincodes"},
    "action": {"action", "buysell", "type", "side", "bs"},
    "quantity": {"quantity", "qty", "units", "holdingqty"},
    "price": {"transactionprice", "price", "rate", "tradeprice"},
    "brokerage": {"brokerage", "brokerageservicetax", "brokerservicetax", "brokerageincltaxes"},
    "charges": {"transactioncharges", "charges"},
    "stamp": {"stampduty", "stamp"},
    "stt": {"stt"},
    "turnover_charges": {"transactionandsebiturnturnovercharges", "turnovercharges"},
    "date": {"transactiondate", "tradedate", "date"},
    "exchange": {"exchange", "exchangecode"},
    "remarks": {"remarks", "remark", "description"},
    "order_no": {"orderno", "orderref"},
}

ISIN_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}\d$")

# ---------------------------------------------------------------------------
# Automatic ISIN resolution for order-book (ISIN-less) CSV imports
# ---------------------------------------------------------------------------
# Resolution order (see :func:`resolve_isin_for_ticker`):
#   a) local ``sector_mapping`` then existing non-null ``transactions``;
#   b) cached NSE ``EQUITY_L.csv`` (SYMBOL -> ISIN NUMBER), refreshed
#      periodically with a safe offline fallback;
#   c) repo ``market_data.prices`` alias lookup, then optional yfinance.
# ---------------------------------------------------------------------------

EQUITY_L_CSV = Path(os.environ.get("ISIN_EQUITY_L_CSV", "data/EQUITY_L.csv"))
EQUITY_L_URL = "https://www.nseindia.com/content/equities/EQUITY_L.csv"
try:
    EQUITY_REFRESH_HOURS = int(os.environ.get("ISIN_EQUITY_REFRESH_HOURS", "24") or 24)
except (TypeError, ValueError):
    EQUITY_REFRESH_HOURS = 24
MARKET_DB = os.environ.get("ISIN_MARKET_DB", "data/market_data.sqlite3")

_EQUITY_CACHE: dict = {"mapping": {}, "loaded_at": 0.0, "path": str(EQUITY_L_CSV)}
LAST_UNRESOLVED_TICKERS: list[str] = []
_ISIN_DB_CACHE: dict[str, tuple[dict[str, str], float]] = {}


def _ticker_variants(ticker: str) -> list[str]:
    """Return the full ticker and its ``.NS``/``.BO``-stripped base, deduped."""
    t = str(ticker or "").strip().upper()
    if not t:
        return []
    base = re.sub(r"\.(NS|BO)$", "", t)
    out: list[str] = []
    for cand in (t, base):
        if cand and cand not in out:
            out.append(cand)
    return out


def _add_unresolved(ticker: str) -> None:
    t = str(ticker or "").strip().upper()
    if t and t not in LAST_UNRESOLVED_TICKERS:
        LAST_UNRESOLVED_TICKERS.append(t)


def _parse_equity_csv(path: Path) -> dict[str, str]:
    """Parse an NSE EQUITY_L.csv into ``{SYMBOL: ISIN NUMBER}``."""
    mapping: dict[str, str] = {}
    with path.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
        reader = csv.DictReader(fh)
        norm = {(h or "").strip().lower().replace(" ", ""): h for h in (reader.fieldnames or [])}
        sym_col = norm.get("symbol") or norm.get("symbolofcompany")
        isin_col = norm.get("isinnumber")
        if not sym_col or not isin_col:
            return mapping
        for row in reader:
            sym = (row.get(sym_col) or "").strip().upper()
            isin = (row.get(isin_col) or "").strip().upper()
            if sym and isin and ISIN_RE.match(isin):
                mapping.setdefault(sym, isin)
    return mapping


def _fetch_equity_csv() -> dict[str, str] | None:
    """Download a fresh EQUITY_L.csv from NSE; returns the mapping or ``None``.

    Any network/HTTP failure returns ``None`` so callers fall back to the
    existing cached file (offline operation) instead of failing the import.
    """
    import tempfile

    req = urllib.request.Request(
        EQUITY_L_URL,
        headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) PortfolioAnalyzer/1.0",
            "Accept": "text/csv,application/csv,text/plain,*/*",
        },
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        if getattr(resp, "status", 200) != 200:
            return None
        data = resp.read()
    tmp_fd, tmp_path = tempfile.mkstemp(prefix="equity_l_", suffix=".csv")
    try:
        with os.fdopen(tmp_fd, "wb") as fh:
            fh.write(data)
        mapping = _parse_equity_csv(Path(tmp_path))
        if not mapping:
            return None
        path = Path(_EQUITY_CACHE["path"])
        path.parent.mkdir(parents=True, exist_ok=True)
        os.replace(tmp_path, path)  # atomic replace
        return mapping
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def _load_equity_csv(force: bool = False) -> dict[str, str]:
    """Return the cached SYMBOL->ISIN mapping, refreshing it when stale.

    A refresh re-downloads from NSE; when that fails the existing cache file
    (if any) is kept, so offline operation never breaks imports.
    """
    now = time.time()
    path = Path(_EQUITY_CACHE["path"])
    exists = path.exists()
    stale = force or (not exists) or (
        exists and (now - path.stat().st_mtime) > EQUITY_REFRESH_HOURS * 3600
    )
    mapping: dict[str, str] = dict(_EQUITY_CACHE["mapping"])
    if exists and not force:
        try:
            mapping = _parse_equity_csv(path)
        except Exception:  # noqa: BLE001
            mapping = dict(_EQUITY_CACHE["mapping"])
    if stale:
        try:
            fetched = _fetch_equity_csv()
        except Exception:  # noqa: BLE001
            fetched = None
        if fetched:
            mapping = fetched
    _EQUITY_CACHE.update(mapping=mapping, loaded_at=now)
    return mapping


def _db_symbol_isin_map(db_path: str) -> dict[str, str]:
    """``symbol -> isin`` built from ``sector_mapping`` then ``transactions``.

    ``sector_mapping`` is authoritative; existing non-null transaction rows act
    as a secondary reference (most recent row wins). Cached per ``db_path`` for
    5 minutes so repeated lookups during one import stay cheap and fresh.
    """
    entry = _ISIN_DB_CACHE.get(db_path)
    if entry and time.time() - entry[1] < 300:
        return entry[0]
    mapping: dict[str, str] = {}
    try:
        con = sqlite3.connect(db_path)
        try:
            cur = con.cursor()
            try:
                for isin, symbol in cur.execute(
                    "SELECT isin, symbol FROM sector_mapping "
                    "WHERE symbol IS NOT NULL AND TRIM(symbol) != ''"
                ):
                    if not isin:
                        continue
                    for v in _ticker_variants(symbol):
                        mapping.setdefault(v, str(isin).strip().upper())
            except sqlite3.OperationalError:  # table missing
                pass
            try:
                for isin, security in cur.execute(
                    "SELECT isin, security FROM transactions "
                    "WHERE isin IS NOT NULL AND TRIM(isin) != '' "
                    "AND security IS NOT NULL AND TRIM(security) != '' "
                    "ORDER BY id DESC"
                ):
                    if not isin:
                        continue
                    isin = str(isin).strip().upper()
                    for v in _ticker_variants(security):
                        mapping.setdefault(v, isin)
            except sqlite3.OperationalError:  # table missing
                pass
        finally:
            con.close()
    except sqlite3.Error:
        pass
    _ISIN_DB_CACHE[db_path] = (mapping, time.time())
    return mapping


def _resolve_via_market_data(ticker: str) -> str | None:
    """Fallback (c): repo ``market_data.prices`` alias lookup, then yfinance."""
    try:
        from market_data.prices import normalize_security_id  # lazy: repo module

        ident = normalize_security_id(ticker, db_path=MARKET_DB)
        if isinstance(ident, dict):
            isin = str(ident.get("isin") or "").strip().upper()
            if isin and ISIN_RE.match(isin):
                return isin
    # Intentionally swallow and fall through to yfinance when the market-data
    # alias lookup is unavailable.
    except Exception:  # noqa: BLE001, S110
        pass
    # Optional yfinance lookup (network) only when on-demand fetching is enabled.
    try:
        raw = os.environ.get("ICICI_PRICE_FETCH_FALLBACK", "true")
        if str(raw).strip().lower() in ("0", "false", "no", "off", ""):
            return None
        import yfinance as yf  # optional dependency, imported lazily

        base = re.sub(r"\.(NS|BO)$", "", str(ticker or "").strip().upper())
        info = yf.Ticker(base + ".NS").info or {}
        isin = str(info.get("isin") or "").strip().upper()
        if isin and ISIN_RE.match(isin):
            return isin
    except Exception:  # noqa: BLE001
        return None
    return None


def resolve_isin_for_ticker(ticker: str, db_path: str = "data/xirr.sqlite3") -> str | None:
    """Resolve a ticker (``RELIANCE`` / ``RELIANCE.NS``) to a 12-char ISIN.

    Fallback order:
      a) local ``sector_mapping`` then existing non-null ``transactions``;
      b) cached NSE ``EQUITY_L.csv`` (SYMBOL -> ISIN NUMBER), refreshed
         periodically with a safe offline fallback;
      c) repo ``market_data.prices`` alias lookup, then optional yfinance.

    Returns ``None`` when nothing resolves; callers leave ``isin=None``.
    """
    variants = _ticker_variants(ticker)
    if not variants:
        return None
    # (a) local DB: sector_mapping, then existing transactions.
    mapping = _db_symbol_isin_map(db_path)
    for v in variants:
        isin = mapping.get(v)
        if isin and ISIN_RE.match(isin):
            return isin
    # (b) NSE EQUITY_L.csv (symbols carry no exchange suffix).
    equity = _load_equity_csv()
    base = variants[1] if len(variants) > 1 else variants[0]
    for v in (base, variants[0]):
        isin = equity.get(v)
        if isin and ISIN_RE.match(isin):
            return isin
    # (c) repo market-data alias lookup, then optional yfinance.
    return _resolve_via_market_data(variants[0])


def _norm(value: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


def _match_columns(df: pd.DataFrame) -> dict[str, str]:
    mapping: dict[str, str] = {}
    used: set = set()
    for field, aliases in COLUMN_ALIASES.items():
        wanted = {_norm(a) for a in aliases}
        for col in df.columns:
            if col in used:
                continue
            if _norm(col) in wanted:
                mapping[field] = col
                used.add(col)
                break
    return mapping


def _value(rec, mapping, field):
    col = mapping.get(field)
    return rec.get(col) if col is not None else None


def _read_frame(path: str) -> pd.DataFrame:
    lower = str(path).lower()
    if lower.endswith((".xls", ".xlsx")):
        try:
            df = pd.read_excel(path)
            if _match_columns(df):
                return df
        except Exception:  # noqa: BLE001, S110
            pass
    # ``utf-8-sig`` transparently strips a UTF-8 BOM (ICICI order-book CSV
    # exports start with one) and still reads plain UTF-8 unchanged.
    with open(path, "r", encoding="utf-8-sig", errors="replace") as fh:
        sample = fh.readline()
    if "\t" in sample:
        return pd.read_csv(path, sep="\t", engine="python", encoding="utf-8-sig")
    if "," in sample:
        return pd.read_csv(path, sep=",", engine="python", encoding="utf-8-sig")
    return pd.read_csv(path, sep=None, engine="python", encoding="utf-8-sig")


def _to_float(value: Any) -> float | None:
    if value is None:
        return None
    s = str(value).replace(",", "").replace("`", "").strip()
    if not s or s.lower() in ("nan", "none", "null", ""):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _parse_date(value: Any) -> str | None:
    s = str(value or "").strip()
    if not s or s.lower() in ("nan", "nat", "none"):
        return None
    for fmt in ("%d-%b-%Y", "%d-%b-%y", "%d-%m-%Y", "%d/%m/%Y", "%Y-%m-%d", "%d %b %Y"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def _side(value: Any) -> str | None:
    s = _norm(value)
    if s in ("b", "buy", "bs"):
        return "BUY"
    if s in ("s", "sell"):
        return "SELL"
    return None


def parse_transactions_xls(path: str) -> list[dict]:
    """Parse an ICICI portfolio transaction export into normalized row dicts.
 
    Rows are returned in the same shape produced by src.pdf_parser.parse_pdf so
    they can be stored with SQLiteStore.replace_file_transactions.
    """
    df = _read_frame(path)
    mapping = _match_columns(df)
    name = os.path.basename(path)

    # ---- ICICI Direct Equity Order Book CSV (no ISIN column) ----------------
    if (
        "symbol" in mapping
        and "action" in mapping
        and "quantity" in mapping
        and "price" in mapping
        and "date" in mapping
        and "isin" not in mapping
    ):
        rows: list[dict] = []
        # Prefer the all-inclusive "Brokerage Incl. Taxes" column: it already
        # absorbs STT/stamp/turnover, so those are not added on top again.
        broker_col = next(
            (c for c in df.columns if _norm(c) == "brokerageincltaxes"),
            mapping.get("brokerage"),
        )
        for i, rec in enumerate(df.to_dict("records")):
            order_no = str(_value(rec, mapping, "order_no") or "").strip() or None
            side = _side(_value(rec, mapping, "action"))
            qty = _to_float(_value(rec, mapping, "quantity"))
            price = _to_float(_value(rec, mapping, "price"))
            trade_date = _parse_date(_value(rec, mapping, "date"))
            stock = str(_value(rec, mapping, "symbol") or "").strip()
            exchange = str(_value(rec, mapping, "exchange") or "").strip()
            if side is None or qty is None or qty <= 0 or price is None or price <= 0:
                # Cancelled / Rejected / Pending / Open / invalid: skip so
                # re-uploading overlapping statements stays idempotent.
                continue
            ticker = stock.upper()
            if "." not in ticker:
                exch_upper = exchange.upper()
                suffix = {"NSE": ".NS", "BSE": ".BO"}.get(
                    exch_upper, f".{exch_upper}" if exch_upper else ".NS"
                )
                ticker = ticker + suffix
            # --- Automatic ISIN resolution (sector_mapping -> transactions ->
            # --- EQUITY_L.csv -> market_data.prices/yfinance alias lookup) ---
            isin = resolve_isin_for_ticker(ticker)
            if isin is None and stock:
                _add_unresolved(ticker)
            gross = qty * price
            broker = _to_float(rec.get(broker_col)) or 0.0
            fees = broker  # Brokerage Incl. Taxes already absorbs STT/stamp/turnover
            net = gross + fees if side == "BUY" else gross - fees
            issues: list[str] = []
            if trade_date is None:
                issues.append("missing_date")
            if not stock:
                issues.append("missing_ticker")
            tx = NormalizedTransaction(
                source_file=name,
                page_number=1,
                row_index=i,
                trade_date=trade_date,
                settlement_date=trade_date,
                exchange=exchange,
                order_no=order_no,
                trade_no=None,
                isin=isin,
                security=ticker,
                side=side,
                quantity=qty,
                gross_rate=price,
                gross_amount=gross,
                brokerage=broker or None,
                gst=None,
                charges=None,
                net_amount=net,
                confidence=1.0 if not issues else 0.5,
                issues=issues,
                raw_cells=[],
            )
            tx.fingerprint = fingerprint_transaction(tx)
            rows.append({
                "settlement_date": tx.settlement_date,
                "trade_date": tx.trade_date,
                "isin": isin,
                "security": tx.security,
                "buy_sell": tx.side,
                "quantity": tx.quantity,
                "gross_rate": tx.gross_rate,
                "gross_amount": tx.gross_amount,
                "brokerage": tx.brokerage,
                "gst": tx.gst,
                "charges": tx.charges,
                "net_amount": tx.net_amount,
                "exchange": tx.exchange,
                "order_no": tx.order_no,
                "trade_no": tx.trade_no,
                "page_number": tx.page_number,
                "row_index": tx.row_index,
                "source_file": tx.source_file,
                "fingerprint": tx.fingerprint,
                "issues": list(tx.issues),
                "symbol": stock.upper() or None,
                "remarks": (str(_value(rec, mapping, "remarks") or "").strip() or None),
            })
        return rows

    # ---- Legacy ICICI portfolio transaction export (ISIN Code required) -----
    if "isin" not in mapping or "quantity" not in mapping:
        raise ValueError("Unrecognised transaction file: ISIN Code / Quantity columns not found")
    rows: list[dict] = []
    for i, rec in enumerate(df.to_dict("records")):
        isin = str(_value(rec, mapping, "isin") or "").strip().upper()
        if not isin or not ISIN_RE.match(isin):
            continue
        side = _side(_value(rec, mapping, "action"))
        qty = _to_float(_value(rec, mapping, "quantity"))
        if side is None or qty is None or qty == 0:
            continue
        price = _to_float(_value(rec, mapping, "price")) or 0.0
        broker = _to_float(_value(rec, mapping, "brokerage")) or 0.0
        charges = _to_float(_value(rec, mapping, "charges")) or 0.0
        stamp = _to_float(_value(rec, mapping, "stamp")) or 0.0
        gross = qty * price
        fees = broker + charges + stamp
        net = gross + fees if side == "BUY" else gross - fees
        trade_date = _parse_date(_value(rec, mapping, "date"))
        symbol = str(_value(rec, mapping, "symbol") or "").strip() or None
        security = str(_value(rec, mapping, "security") or "").strip() or symbol
        issues = []
        if trade_date is None:
            issues.append("missing_date")
        tx = NormalizedTransaction(
            source_file=name,
            page_number=1,
            row_index=i,
            trade_date=trade_date,
            settlement_date=trade_date,
            exchange=(str(_value(rec, mapping, "exchange") or "").strip() or None),
            order_no=None,
            trade_no=None,
            isin=isin,
            security=security,
            side=side,
            quantity=qty,
            gross_rate=price,
            gross_amount=gross,
            brokerage=broker or None,
            gst=None,
            charges=(charges + stamp) or None,
            net_amount=net,
            confidence=1.0 if not issues else 0.5,
            issues=issues,
            raw_cells=[],
        )
        tx.fingerprint = fingerprint_transaction(tx)
        rows.append({
            "settlement_date": tx.settlement_date,
            "trade_date": tx.trade_date,
            "isin": tx.isin,
            "security": tx.security,
            "buy_sell": tx.side,
            "quantity": tx.quantity,
            "gross_rate": tx.gross_rate,
            "gross_amount": tx.gross_amount,
            "brokerage": tx.brokerage,
            "gst": tx.gst,
            "charges": tx.charges,
            "net_amount": tx.net_amount,
            "exchange": tx.exchange,
            "order_no": tx.order_no,
            "trade_no": tx.trade_no,
            "page_number": tx.page_number,
            "row_index": tx.row_index,
            "source_file": tx.source_file,
            "fingerprint": tx.fingerprint,
            "issues": list(tx.issues),
            "symbol": symbol,
            "remarks": (str(_value(rec, mapping, "remarks") or "").strip() or None),
        })
    return rows
