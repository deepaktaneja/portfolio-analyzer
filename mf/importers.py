"""MF statement importer: CSV, Excel, CAMS and KFintech CAS statements."""
from __future__ import annotations

import re
from datetime import datetime

XLSX_MAGIC = b"PK\x03\x04"

# KFintech Consolidated Account Statement canonical header columns.
KFINTECH_HEADER_COLUMNS = {
    "folio", "trxn_date", "scheme_code", "short_name", "trxn_desc",
    "trxn_amount", "trxn_units", "purch_price", "trxn_sign", "trxn_account",
    "isincode",
}

# KFintech Investor Transaction Report (WITR) canonical header columns.
KFINTECH_WITR_COLUMNS = {
    "fundname", "investorname", "accountnumber", "productcode",
    "schemedescription", "transactiondate", "transactiondescription",
    "amount", "units", "nav", "schemeisin",
    "brokercode", "brokername",
}

# Core WITR columns required for detection/parsing (broker columns optional).
KFINTECH_WITR_REQUIRED_COLUMNS = {
    "fundname", "investorname", "accountnumber", "productcode",
    "schemedescription", "transactiondate", "transactiondescription",
    "amount", "units", "nav", "schemeisin",
}

# Leading fund-house token -> AMC name (used when AMC_NAME is blank).
_AMC_PREFIX_MAP = {
    "SUNDARAM": "Sundaram",
    "UTI": "UTI",
    "HDFC": "HDFC",
    "ICICI": "ICICI",
    "AXIS": "Axis",
    "KOTAK": "Kotak",
    "SBI": "SBI",
    "TATA": "Tata",
    "ADITYA": "Aditya Birla",
    "BIRLA": "Aditya Birla",
    "FRANKLIN": "Franklin",
    "TEMPLETON": "Franklin",
    "RELIANCE": "Reliance",
    "NIPPON": "Nippon",
    "HSBC": "HSBC",
    "BARODA": "Baroda",
    "CANARA": "Canara",
    "UNION": "Union",
    "PUNJAB": "Punjab",
    "IDBI": "IDBI",
    "INVESCO": "Invesco",
    "PRINCIPAL": "Principal",
    "DHFL": "DHFL",
    "JM": "JM",
    "MOTILAL": "Motilal",
    "MIRAE": "Mirae",
    "PGIM": "PGIM",
    "QUANT": "Quant",
    "QUANTUM": "Quantum",
    "SAHARA": "Sahara",
    "ESSEL": "Essel",
    "ZERODHA": "Zerodha",
    "GROW": "Groww",
    "IIFL": "IIFL",
    "MAHINDRA": "Mahindra",
    "L&T": "L&T",
}

SIDE_ALIASES = {
    "sip": "SIP",
    "purchase": "PURCHASE",
    "lump_sum": "PURCHASE",
    "redeem": "REDEMPTION",
    "redemption": "REDEMPTION",
    "withdraw": "REDEMPTION",
    "switch_in": "SWITCH_IN",
    "switch_out": "SWITCH_OUT",
    "stp": "STP",
    "swp": "SWP",
    "idcw": "IDCW",
    "dividend": "IDCW",
    "reinvest": "PURCHASE",
    "buy": "PURCHASE",
    "sell": "REDEMPTION",
    "exit": "REDEMPTION",
    "invest": "PURCHASE",
    "investment": "PURCHASE",
    "subscription": "PURCHASE",
    "allotment": "PURCHASE",
    "bonus": "PURCHASE",
    "growth": "PURCHASE",
    "accumulation": "PURCHASE",
}

# Column aliases for MF Central / AMC / CAS statement tables.
# NOTE: "type" is intentionally NOT a side alias (AMC statements have a separate
# "Type" = Equity/Bond column); "unit_balance"/"nav_date" are NOT trade fields so
# a current-valuation statement is never mistaken for a transaction statement.
MF_COLUMN_ALIASES = {
    "isin": {"isin", "isincode", "isin_code", "schemeisin"},
    "scheme_code": {"schemecode", "scheme_code", "amfi_code", "amficode", "code", "productcode", "product_code", "scheme"},
    "scheme_name": {"schemname", "scheme_name", "schemename", "fund", "fund_name", "schemedescription", "description", "name"},
    "trade_date": {"date", "transactiondate", "trade_date", "tradedate", "purchasedate", "dateoftransaction", "date_of_transaction"},
    "side": {"transactiontype", "transaction_type", "side", "transaction", "activity"},
    "units": {"units", "unit", "quantity", "qty", "allottedunits", "allotted_units"},
    "nav": {"nav", "price", "nav_price", "unit_price", "rate"},
    "amount": {"amount", "net_amount", "value", "transaction_amount", "gross_amount"},
    "folio": {"folio", "folionumber", "folio_number", "accountnumber"},
    "amc": {"mf_name", "mfname", "fund_house", "amc", "amc_name", "fundhouse"},
}


def _norm_col(name: str) -> str:
    import re
    return re.sub(r"[^a-z0-9]", "", str(name or "").lower())


def _detect_mf_columns(df) -> dict[str, str]:
    mapping: dict[str, str] = {}
    used: set = set()
    for field, aliases in MF_COLUMN_ALIASES.items():
        for col in df.columns:
            if col in used:
                continue
            if _norm_col(col) in {_norm_col(a) for a in aliases}:
                mapping[field] = col
                used.add(col)
                break
    return mapping


def detect_mf_statement(path) -> bool:
    """Heuristically detect whether a file is an MF statement (by name or columns)."""
    import os
    name = os.path.basename(str(path)).lower()
    if any(k in name for k in ("mf", "mutual", "cas", "mfcentral", "nav")):
        return True
    try:
        import pandas as pd
        if str(path).lower().endswith((".xlsx", ".xls")):
            df = pd.read_excel(path)
        else:
            df = pd.read_csv(path, sep=None, engine="python")
        cols = _detect_mf_columns(df)
        has_qty = "units" in cols or "nav" in cols
        has_key = "trade_date" in cols and ("scheme_code" in cols or "scheme_name" in cols)
        return bool(has_qty and has_key)
    except Exception:  # noqa: BLE001
        return False


def is_mf_statement(path) -> bool:
    """Backwards-compatible alias for :func:`detect_mf_statement`."""
    return detect_mf_statement(path)


_DATE_FORMATS = ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%m/%d/%Y", "%d-%b-%Y",
                 "%d %b %Y", "%d-%B-%Y", "%Y/%m/%d", "%d.%m.%Y")


def _to_float(v):
    import math
    if v is None:
        return None
    if isinstance(v, (int, float)):
        try:
            return None if math.isnan(v) else float(v)
        except (TypeError, ValueError):
            return None
    s = str(v).strip().replace(",", "")
    if s in ("", "nan", "none", "-", "nat", "--"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _to_iso(v):
    """Normalise assorted date strings (incl. ``27-SEP-2006``) to ISO YYYY-MM-DD."""
    if v is None:
        return None
    if hasattr(v, "date") and not isinstance(v, str):
        try:
            return v.date().isoformat()
        except Exception:  # noqa: BLE001, S110
            pass
    s = str(v).strip()
    if not s or s.lower() in ("nan", "nat", "none"):
        return None
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(s[:20], fmt).date().isoformat()
        except ValueError:
            continue
    try:
        import pandas as pd

        return pd.Timestamp(v).date().isoformat()
    except Exception:  # noqa: BLE001
        return s[:10] if len(s) >= 10 else None


def _xls_is_ooxml(path) -> bool:
    """True when a .xls file's binary signature is an OOXML (xlsx) zip.

    KFintech often exports *Details.xls whose first bytes are PK\\x03\\x04
    (a zipped OOXML workbook) despite the legacy extension. Such files must be
    read with openpyxl rather than xlrd.
    """
    try:
        with open(path, "rb") as f:
            return f.read(4) == XLSX_MAGIC
    except OSError:
        return False


def _read_excel(path, **kwargs):
    """Read an Excel file.

    Genuine BIFF ``.xls`` files are read with ``xlrd``; ``.xls`` files whose
    binary signature is an OOXML zip (common for KFintech *Details.xls exports)
    are routed to ``openpyxl``.
    """
    import pandas as pd

    p = str(path)
    if p.lower().endswith(".xls"):
        if _xls_is_ooxml(p):
            kwargs.setdefault("engine", "openpyxl")
        else:
            kwargs.setdefault("engine", "xlrd")
    return pd.read_excel(path, **kwargs)


def _read_raw(path):
    import pandas as pd
    if str(path).lower().endswith((".xlsx", ".xls")):
        return _read_excel(path, header=None)
    last = None
    for sep in (None, ",", "\t", ";"):
        try:
            raw = pd.read_csv(path, header=None, sep=sep, engine="python")
            if raw.shape[1] > 1:
                return raw
        except Exception as e:  # noqa: BLE001
            last = e
    if last is not None:
        raise last
    return pd.DataFrame()


def _load_table(path):
    """Read a statement into a DataFrame, auto-detecting the header row."""
    import pandas as pd
    raw = _read_raw(path)
    if raw is None or raw.empty:
        return pd.DataFrame()
    markers = ("tradedate", "transactiontype", "unitbalance", "schemecode", "units", "date", "navdate")
    best, best_score = 0, -1
    for i in range(min(6, len(raw))):
        row = raw.iloc[i]
        norm = [_norm_col(str(x)) for x in row.tolist()]
        # Count only genuinely non-empty cells (NaN/None/blank are not "non-empty").
        nonempty = sum(
            1
            for x, n in zip(row.tolist(), norm)
            if pd.notna(x) and str(x).strip().lower() not in ("", "nan", "none", "nat")
        )
        score = nonempty + (100 if any(m in norm for m in markers) else 0)
        if score > best_score:
            best_score, best = score, i
    header = [str(x).strip() for x in raw.iloc[best].tolist()]
    df = raw.iloc[best + 1:].copy()
    seen: dict[str, int] = {}
    cols = []
    for j, h in enumerate(header):
        name = h if h and str(h).strip().lower() not in ("", "nan", "none", "nat") else f"col{j}"
        if name in seen:
            seen[name] += 1
            name = f"{name}_{seen[name]}"
        else:
            seen[name] = 0
        cols.append(name)
    df.columns = cols
    return df.reset_index(drop=True)


def _norm_side(raw):
    """Map an AMC transaction-type string to a normalised side, or None (non-txn)."""
    if raw is None:
        return None
    s = _norm_col(raw)
    if not s:
        return None
    real = any(k in s for k in ("switch", "redempt", "redeem", "purchase", "sip", "stp",
                                "swp", "idcw", "dividend", "payout", "invest", "allotment",
                                "systematictransfer", "stpout", "unitsextinguished",
                                "gifting", "gift", "transferout", "switchoutto"))
    admin = any(k in s for k in ("nominee", "registered", "registration", "cancel", "address",
                                 "kra", "mandate", "panchange", "consolidation", "terminated",
                                 "correction", "contact", "nilbalance", "changeof",
                                 "nct", "vca", "can data", "stp rejection"))
    if admin and not real:
        return None
    # CAMS-specific outflow types
    if any(k in s for k in ("systematictransferto", "stpout", "switchoutto")):
        return "SWITCH_OUT"
    if "switch" in s and "out" in s:
        return "SWITCH_OUT"
    if "switch" in s and "in" in s:
        return "SWITCH_IN"
    if "stp" in s and "out" in s:
        return "STP_OUT"
    if "stp" in s and "in" in s:
        return "STP_IN"
    if any(k in s for k in ("redempt", "redeem", "withdraw", "swp", "extinguish",
                            "unitsextinguished", "extinguished")):
        return "REDEMPTION"
    if any(k in s for k in ("idcw", "dividend", "payout")):
        return "IDCW"
    # Gifting of units / transfer out -> outflow
    if any(k in s for k in ("gifting", "gift", "transferout")):
        return "REDEMPTION"
    if "switch" in s:
        return "SWITCH_IN"
    if "sip" in s:
        return "SIP"
    # "Purchase - Systematic" / "Purchase-Systematic" is a systematic
    # investment (SIP), not a one-off lump-sum purchase.
    if "systematic" in s and "purchase" in s:
        return "SIP"
    if any(k in s for k in ("purchase", "invest", "allotment", "subscription", "bonus",
                            "reinvest", "growth", "accumulation", "creation", "systematicpurchase")):
        return "PURCHASE"
    return SIDE_ALIASES.get(s)


def _normalize_cams_amc(mf_name: str) -> str:
    """Normalize a CAMS CAS ``MF_NAME`` value to a clean AMC name.

    Strips a trailing ``" Mutual Fund"`` suffix (case-insensitive) and returns
    the cleaned name, e.g. ``"ICICI Prudential Mutual Fund"`` -> ``"ICICI Prudential"``.
    Returns ``""`` for blank input.
    """
    s = (mf_name or "").strip()
    if not s:
        return ""
    if s.upper().endswith(" MUTUAL FUND"):
        s = s[: -len(" MUTUAL FUND")]
    return s.strip()


VAL_COLUMN_ALIASES = {
    "scheme_code": {
        "schemecode", "scheme_code", "code", "productcode", "product_code",
        "isin", "ticker", "symbol", "scripcode", "securitycode", "instrumentcode",
    },
    "scheme_name": {
        "scheme", "schemename", "scheme_name", "fund", "fund_name", "description",
        "nameoftheinstrument", "instrumentname", "securityname", "stockname",
    },
    "isin": {"isin", "isincode", "isin_code", "schemeisin"},
    "folio": {"folio", "folionumber", "folio_number"},
    "units": {
        "unitbalance", "unit_balance", "units", "unit", "balance",
        "quantity", "qty", "holdingquantity", "unitqty",
    },
    "nav_date": {
        "navdate", "nav_date", "date", "valuationdate", "valuation_date",
        "asondate", "portfoliodate", "disclosuredate", "dateofportfolio",
    },
    "current_value": {
        "currentvaluers", "currentvalue", "current_value", "marketvalue", "value",
        "marketfairvalue", "fairvalue", "marketvalueinlakhs", "valueinlakhs",
        "fairmarketvalue", "marketfairvaluerosinlakhs", "marketfairvaluersinlakhs",
    },
    "cost_value": {
        "costvaluers", "costvalue", "cost_value", "cost", "investedvalue",
    },
}


def _detect_val_columns(df) -> dict[str, str]:
    mapping: dict[str, str] = {}
    used: set = set()
    for field, aliases in VAL_COLUMN_ALIASES.items():
        for col in df.columns:
            if col in used:
                continue
            if _norm_col(col) in {_norm_col(a) for a in aliases}:
                mapping[field] = col
                used.add(col)
                break
    return mapping


def _kfintech_sheet_names(path) -> list[str]:
    """Sheet names of an Excel statement (empty for CSV / unreadable)."""
    import pandas as pd

    p = str(path)
    if not p.lower().endswith(( ".xlsx", ".xls")):
        return []
    try:
        engine = "openpyxl" if _xls_is_ooxml(p) else None
        return pd.ExcelFile(p, engine=engine).sheet_names
    except Exception:  # noqa: BLE001
        return []


def _infer_amc_from_short_name(short_name: str) -> str:
    """Infer AMC name from the leading fund-house token of SHORT_NAME."""
    s = str(short_name or "").strip()
    if not s:
        return ""
    first = s.split()[0].upper().strip(".,-")
    first = re.sub(r"^\d+\s*", "", first)
    return _AMC_PREFIX_MAP.get(first, first.title())


def _is_kfintech_cas_df(df) -> bool:
    """True when a raw (header=None) DataFrame exposes a KFintech CAS header row.

    Checks the first rows for the canonical KFintech column set
    {FOLIO, TRXN_DATE, SCHEME_CODE, SHORT_NAME, TRXN_DESC, TRXN_AMOUNT,
    TRXN_UNITS, PURCH_PRICE, TRXN_SIGN, TRXN_ACCOUNT, ISINCODE}.
    """
    if df is None or getattr(df, "empty", True):
        return False
    target = {_norm_col(c) for c in KFINTECH_HEADER_COLUMNS}
    for i in range(min(8, len(df))):
        norm = {_norm_col(str(x)) for x in df.iloc[i].tolist()}
        if target.issubset(norm):
            return True
    return False


def _is_kfintech_witr_df(df) -> bool:
    """True when a raw (header=None) DataFrame exposes a KFintech WITR header row.

    Checks the first rows for the 13-column KFintech Investor Transaction Report
    signature {FundName, Investor Name, Account Number, Product Code, Scheme
    Description, Transaction Date, Transaction Description, Amount, Units, NAV,
    SchemeISIN} (case/whitespace-insensitive).
    """
    if df is None or getattr(df, "empty", True):
        return False
    target = {_norm_col(c) for c in KFINTECH_WITR_REQUIRED_COLUMNS}
    for i in range(min(8, len(df))):
        norm = {_norm_col(str(x)) for x in df.iloc[i].tolist()}
        if target.issubset(norm):
            return True
    return False


def _kf_str(v) -> str:
    """Cell as text; ``None`` and literal nan/none/none become ``""``."""
    if v is None:
        return ""
    s = str(v).strip()
    return "" if s.lower() in ("", "nan", "none", "nat") else s


def _kf_folio_str(v) -> str:
    """Folio as text: preserve leading zeros, drop trailing ``.0`` from float reads."""
    s = _kf_str(v)
    if not s:
        return ""
    if re.fullmatch(r"\d+\.0", s):
        s = s[:-2]
    return s


def _kf_date(v) -> str | None:
    """Parse a KFintech TRXN_DATE (``27-DEC-2010``) to ISO; dayfirst fallback."""
    if v is None:
        return None
    if hasattr(v, "date") and not isinstance(v, str):
        return v.date().isoformat()
    s = str(v).strip()
    if not s or s.lower() in ("nan", "nat", "none"):
        return None
    try:
        return datetime.strptime(s, "%d-%b-%Y").date().isoformat()
    except ValueError:
        pass
    import pandas as pd

    try:
        return pd.to_datetime(s, dayfirst=True).date().isoformat()
    except Exception:  # noqa: BLE001
        return None


def _norm_isin(v) -> str:
    """Normalise an ISIN (SchemeISIN / ISINCODE / ISIN): uppercased, whitespace
    stripped, internal spaces collapsed. Empty / nan -> ``""``."""
    if v is None:
        return ""
    s = re.sub(r"\s+", "", str(v)).strip().upper()
    return "" if s.lower() in ("", "nan", "none", "nat", "--") else s


def parse_kfintech_transactions(df, source_file="") -> tuple[list[dict], list[str]]:
    """Parse a KFintech Consolidated Account Statement *DataFrame*.

    Expects ``df`` with the KFintech header row already promoted
    (FOLIO, TRXN_DATE, SCHEME_CODE, SHORT_NAME, TRXN_DESC, TRXN_AMOUNT,
    TRXN_UNITS, PURCH_PRICE, TRXN_SIGN, TRXN_ACCOUNT, ISINCODE, ...).

    Returns ``(rows, warnings)`` with row keys matching the CAMS importer
    output (folio, trade_date, scheme_code, scheme_name, side, units, amount,
    nav) plus isin, amc and stt/stamp_duty/charges when present in the sheet.
    Side/unit/amount sign conventions mirror the CAMS importer (absolute units
    and amounts; direction carried by ``side``) so FIFO lot tracking, XIRR and
    deduplication behave identically across registrars.
    """
    warnings: list[str] = []
    rows: list[dict] = []
    if df is None or getattr(df, "empty", True):
        return rows, warnings

    col_index = {_norm_col(c): c for c in df.columns}

    def col(*candidates):
        for cand in candidates:
            nc = _norm_col(cand)
            if nc in col_index:
                return col_index[nc]
        return None

    c_folio = col("FOLIO")
    c_trxn_date = col("TRXN_DATE")
    c_scheme_code = col("SCHEME_CODE")
    c_short_name = col("SHORT_NAME")
    c_isin = col("ISINCODE")
    c_amc = col("AMC_NAME")
    c_trxn_desc = col("TRXN_DESC")
    c_trxn_account = col("TRXN_ACCOUNT")
    c_trxn_sign = col("TRXN_SIGN")
    c_trxn_amount = col("TRXN_AMOUNT")
    c_trxn_units = col("TRXN_UNITS")
    c_purch_price = col("PURCH_PRICE")
    c_stt = col("STT_TAX")
    c_stamp = col("STAMP_DUTY")
    c_charge = col("TRXN_CHARGE")

    if any(c is None for c in (c_folio, c_trxn_date, c_scheme_code, c_short_name,
                               c_trxn_amount, c_trxn_units)):
        return [], ["KFintech CAS missing required columns: FOLIO, TRXN_DATE, "
                    + "SCHEME_CODE, SHORT_NAME, TRXN_AMOUNT, TRXN_UNITS"]

    def _cell(r, c):
        return r.get(c) if c is not None else None

    for i, r in df.iterrows():
        try:
            folio = _kf_folio_str(_cell(r, c_folio))
            trade_date = _kf_date(_cell(r, c_trxn_date))
            if not trade_date:
                continue  # cannot place a transaction without a date
            scheme_code = _kf_str(_cell(r, c_scheme_code))
            scheme_name = _kf_str(_cell(r, c_short_name))
            isin = _norm_isin(_cell(r, c_isin))
            amc = _kf_str(_cell(r, c_amc)) if c_amc else ""
            if not amc:
                amc = _infer_amc_from_short_name(scheme_name)

            acct = _kf_str(_cell(r, c_trxn_account)).upper()
            sign = _kf_str(_cell(r, c_trxn_sign)).upper()
            desc = _kf_str(_cell(r, c_trxn_desc))
            desc_low = desc.lower()

            if acct == "SI" or "switch in" in desc_low or "stp in" in desc_low or "transfer plan in" in desc_low:
                side = "SWITCH_IN"
            elif acct == "SO" or "switch out" in desc_low or "stp out" in desc_low or "transfer plan out" in desc_low:
                side = "SWITCH_OUT"
            elif acct == "DP" or (sign == "N"
                                  and ("idcw" in desc_low or "dividend" in desc_low)):
                side = "DIVIDEND"
            elif acct == "R" or sign == "-" or "redemption" in desc_low:
                side = "REDEMPTION"
            elif acct == "P" or sign == "+":
                if ("sip" in desc_low or "sys. investment" in desc_low
                        or "systematic" in desc_low):
                    side = "SIP"
                else:
                    side = "PURCHASE"
            else:
                continue  # non-financial / administrative row (e.g. acct "NF")

            amount = _to_float(_cell(r, c_trxn_amount))
            units = _to_float(_cell(r, c_trxn_units))
            nav = _to_float(_cell(r, c_purch_price))
            if amount is None:
                amount = 0.0
            if units is None:
                units = 0.0
            if amount == 0.0 and units == 0.0:
                continue  # administrative row with no financial movement

            stt = _to_float(_cell(r, c_stt))
            stamp_duty = _to_float(_cell(r, c_stamp))
            charges = _to_float(_cell(r, c_charge))

            rows.append({
                "source_file": source_file,
                "folio": folio,
                "trade_date": trade_date,
                "scheme_code": scheme_code,
                "scheme_name": scheme_name,
                "isin": isin,
                "amc": amc,
                "side": side,
                "amount": abs(amount),
                "units": abs(units),
                "nav": nav,
                "stt": stt,
                "stamp_duty": stamp_duty,
                "charges": charges,
            })
        except Exception as e:  # noqa: BLE001
            warnings.append(f"row {i}: {e}")
    return rows, warnings


def parse_kfintech_witr_transactions(df, source_file="") -> tuple[list[dict], list[str]]:
    """Parse a KFintech Investor Transaction Report (WITR) *DataFrame*.

    Expects ``df`` with the WITR header row already promoted
    (FundName, Investor Name, Account Number, Product Code, Scheme Description,
    Transaction Date, Transaction Description, Amount, Units, NAV, SchemeISIN,
    Broker Code, Broker Name).

    Returns ``(rows, warnings)`` with row keys matching the CAMS importer output
    (folio, trade_date, scheme_code, scheme_name, side, units, amount, nav)
    plus amc/investor_name/isin/broker_code/broker_name. Direction is carried by
    ``side`` with absolute amounts/units, matching the CAMS importer so FIFO lot
    tracking, XIRR and deduplication behave identically across registrars.
    """
    import pandas as pd

    warnings: list[str] = []
    rows: list[dict] = []
    if df is None or getattr(df, "empty", True):
        return rows, warnings

    col_index = {_norm_col(c): c for c in df.columns}

    def col(*candidates):
        for cand in candidates:
            nc = _norm_col(cand)
            if nc in col_index:
                return col_index[nc]
        return None

    c_fund = col("FundName")
    c_investor = col("Investor Name")
    c_account = col("Account Number")
    c_product = col("Product Code")
    c_scheme = col("Scheme Description")
    c_date = col("Transaction Date")
    c_desc = col("Transaction Description")
    c_amount = col("Amount")
    c_units = col("Units")
    c_nav = col("NAV")
    c_isin = col("SchemeISIN")
    c_broker_code = col("Broker Code")
    c_broker_name = col("Broker Name")

    if any(c is None for c in (c_fund, c_investor, c_account, c_product, c_scheme,
                               c_date, c_desc, c_amount, c_units)):
        return [], ["KFintech WITR missing required columns: FundName, Investor "
                    + "Name, Account Number, Product Code, Scheme Description, "
                    + "Transaction Date, Transaction Description, Amount, Units"]

    def _cell(r, c):
        return r.get(c) if c is not None else None

    for i, r in df.iterrows():
        try:
            amc = _kf_str(_cell(r, c_fund))
            investor_name = _kf_str(_cell(r, c_investor))
            folio = _kf_folio_str(_cell(r, c_account))
            scheme_code = _kf_str(_cell(r, c_product))
            scheme_name = _kf_str(_cell(r, c_scheme))
            isin = _norm_isin(_cell(r, c_isin)) if c_isin else ""
            trade_date = _kf_date(_cell(r, c_date))
            if not trade_date:
                continue  # cannot place a transaction without a date

            desc = _kf_str(_cell(r, c_desc))
            desc_low = desc.lower()
            desc_norm = re.sub(r"\s+", " ", desc_low)

            amount = _to_float(_cell(r, c_amount))
            units = _to_float(_cell(r, c_units))
            nav = _to_float(_cell(r, c_nav))
            if amount is None:
                amount = 0.0
            if units is None:
                units = 0.0

            # Skip non-financial / zero-effect rows.
            if (("address updated" in desc_low or "cancellation" in desc_low)
                    or (_cell(r, c_amount) is not None and pd.isna(_cell(r, c_amount))
                        and abs(units) == 0)):
                continue

            # Transaction description classifier (amount/unit signs break ties).
            if ("s t p in" in desc_norm or "stp in" in desc_norm
                    or "switch in" in desc_low or "lateral shift in" in desc_low):
                side = "SWITCH_IN"
            elif ("s t p out" in desc_norm or "stp out" in desc_norm
                    or "switch out" in desc_low or "lateral shift out" in desc_low):
                side = "SWITCH_OUT"
            elif ("rejection" in desc_low or "reversal" in desc_low
                  or "redemption" in desc_low or "sys. withdrawal" in desc_low
                  or "swp" in desc_low or amount < 0 or units < 0):
                side = "REDEMPTION"
            elif ("idcw" in desc_low or "dividend" in desc_low) and units == 0 and amount > 0:
                side = "DIVIDEND"
            elif ("systematic investment" in desc_low or "sys. investment" in desc_low
                  or "sip" in desc_low) and amount > 0 and units > 0:
                side = "SIP"
            elif amount > 0:
                side = "PURCHASE"
            else:
                continue  # unclassified / non-financial row

            broker_code = _kf_str(_cell(r, c_broker_code)) if c_broker_code else ""
            broker_name = _kf_str(_cell(r, c_broker_name)) if c_broker_name else ""

            rows.append({
                "source_file": source_file,
                "folio": folio,
                "trade_date": trade_date,
                "scheme_code": scheme_code,
                "scheme_name": scheme_name,
                "isin": isin,
                "amc": amc,
                "investor_name": investor_name,
                "side": side,
                "amount": abs(amount),
                "units": abs(units),
                "nav": nav,
                "broker_code": broker_code,
                "broker_name": broker_name,
            })
        except Exception as e:  # noqa: BLE001
            warnings.append(f"row {i}: {e}")
    return rows, warnings


def resolve_kfintech_amfi(
    rows: list[dict], resolve_fn=None
) -> list[dict]:
    """Resolve KFintech transaction rows to 6-digit AMFI scheme codes.

    ``resolve_fn(isin, scheme_name) -> str | None``. When it returns a code
    different from the row's ``scheme_code``, the original is kept in
    ``_resolved_from`` and ``scheme_code`` is replaced so downstream NAV
    fetching (which needs 6-digit AMFI codes) works automatically. Rows are
    mutated in place and returned for chaining. Rows without a resolver keep
    their original code, so within-file deduplication / FIFO / XIRR are
    unaffected.
    """
    if resolve_fn is None:
        return rows
    for row in rows or []:
        isin = row.get("isin") or ""
        code = row.get("scheme_code") or ""
        # When no ISIN is present, fall back to the scheme_code (e.g. AMC
        # product code ``P8017``) as the lookup key so
        # :func:`MFDataService.resolve_amfi_code` can match it against the
        # ``code`` column of the local amfi_code_map table. This keeps
        # product-code-only rows aligned with canonical AMFI codes.
        lookup_isin = isin or code
        resolved = resolve_fn(lookup_isin, row.get("scheme_name") or "")
        if resolved and resolved != code:
            row["_resolved_from"] = code
            row["scheme_code"] = resolved
    return rows


def _is_kfintech_cas(path) -> bool:
    """Auto-detect a KFintech Consolidated Account Statement.

    Detection: sheet named ``Consolidated Account Statement`` (Excel) or a
    header row whose columns contain the KFintech canonical set
    {FOLIO, TRXN_DATE, SHORT_NAME, TRXN_DESC, TRXN_AMOUNT, TRXN_UNITS,
    PURCH_PRICE, ISINCODE}.
    """
    for sn in _kfintech_sheet_names(path):
        if _norm_col(sn) == _norm_col("Consolidated Account Statement"):
            return True
    try:
        import pandas as pd

        p = str(path)
        if p.lower().endswith(( ".xlsx", ".xls")):
            raw = _read_excel(path, header=None, nrows=8)
        else:
            raw = pd.read_csv(path, header=None, sep=None, engine="python", nrows=8)
    except Exception:  # noqa: BLE001
        return False
    if raw is None or raw.empty:
        return False
    return _is_kfintech_cas_df(raw)


def parse_mf_statement(path) -> tuple[list[dict], list[str]]:
    """Parse an MF Central / AMC statement (CSV/XLSX/XLS) into normalised transactions.

    Returns (rows, warnings). Each row: scheme_code, scheme_name, trade_date (ISO),
    side, units, nav, amount. Administrative/non-unit rows (nominee registration,
    address updates, cancellations, etc.) are skipped.

    KFintech Consolidated Account Statement files (incl. ``.xls``-named OOXML
    archives) and KFintech Investor Transaction Report (WITR) files
    (``9410734WITR*.xls``) are auto-detected and routed to
    :func:`parse_kfintech_cas` / :func:`parse_kfintech_witr`.

    Every returned row carries ``source_file`` (basename of the statement file),
    ``folio`` (when present), and ``amc`` (normalized from ``MF_NAME`` when present).
    Units and amounts carry sign: negative for outflows
    (``REDEMPTION``, ``SWITCH_OUT``, ``SELL``, ``SWP``, ``WITHDRAW``, ``STP_OUT``),
    positive for inflows (``PURCHASE``, ``SIP``, ``SWITCH_IN``, ``STP_IN``,
    ``DIVIDEND_REINVEST``, ``BUY``).
    """
    import os

    warnings: list[str] = []
    try:
        if _is_kfintech_cas(path):
            return parse_kfintech_cas(path)
        if _is_kfintech_witr(path):
            return parse_kfintech_witr(path)
        df = _load_table(path)
    except Exception as e:  # noqa: BLE001
        return [], [f"Could not read MF statement: {path}: {e}"]
    if df is None or getattr(df, "empty", True):
        return [], [f"Could not read MF statement: {path}"]

    source_file = os.path.basename(str(path))
    cols = _detect_mf_columns(df)
    if "trade_date" not in cols or "units" not in cols:
        return [], ["MF statement missing required date/units columns"]

    OUTFLOW_SIDES = frozenset({"REDEMPTION", "SWITCH_OUT", "SELL", "SWP",
                               "WITHDRAW", "STP_OUT"})

    rows: list[dict] = []
    for i, r in df.iterrows():
        try:
            trade_date = _to_iso(r[cols["trade_date"]])
            if not trade_date:
                continue
            side = _norm_side(r[cols["side"]]) if "side" in cols else "PURCHASE"
            if side is None:
                continue  # recognised non-transaction event
            units = _to_float(r[cols["units"]])
            nav = _to_float(r[cols["nav"]]) if "nav" in cols else None
            amount = _to_float(r[cols["amount"]]) if "amount" in cols else None
            if amount is None:
                amount = (units or 0.0) * nav if nav else None
            units_abs = abs(units) if units is not None else 0.0
            amount_abs = abs(amount) if amount is not None else 0.0
            # Skip administrative rows with no financial movement.
            if units_abs == 0 and amount_abs == 0:
                continue  # non-unit / administrative row
            # Keep IDCW/dividend cash payouts even when units don't change.
            if units_abs == 0 and not (side == "IDCW" and amount_abs > 0):
                continue  # non-unit / administrative row
            if amount is None:
                warnings.append(f"row {i}: missing amount/nav, skipped")
                continue
            scheme_code = None
            if "scheme_code" in cols:
                v = r[cols["scheme_code"]]
                if v is not None and str(v).strip().lower() not in ("", "nan", "none"):
                    scheme_code = str(v).strip()
            scheme_name = None
            if "scheme_name" in cols:
                v = r[cols["scheme_name"]]
                if v is not None and str(v).strip().lower() not in ("", "nan", "none"):
                    scheme_name = str(v).strip()
            isin = None
            if "isin" in cols:
                v = r[cols["isin"]]
                if v is not None and str(v).strip().lower() not in ("", "nan", "none", "nat"):
                    isin = _norm_isin(v)
            folio = None
            if "folio" in cols:
                v = r[cols["folio"]]
                if v is not None and str(v).strip().lower() not in ("", "nan", "none"):
                    folio = str(v).strip()
            amc = ""
            if "amc" in cols:
                v = r[cols["amc"]]
                if v is not None and str(v).strip().lower() not in ("", "nan", "none"):
                    amc = _normalize_cams_amc(str(v).strip())
            # Enforce unit sign consistency.  By default the description-based
            # side determines the direction.  For ambiguous descriptions such
            # as "Gifting of units" (which can be an inflow when units are
            # received), trust the raw amount sign when it contradicts the
            # description, so a positive amount is treated as an inflow.
            raw_side_text = str(r[cols["side"]]).strip().lower() if "side" in cols else ""
            side_is_outflow = side in OUTFLOW_SIDES
            if (side == "REDEMPTION" and amount is not None and amount > 0
                    and any(k in raw_side_text for k in ("gift", "gifting", "transfer"))):
                side = "BUY"
                side_is_outflow = False
            if side_is_outflow:
                units_signed = -units_abs
                amount_signed = -amount_abs
            else:
                units_signed = units_abs
                amount_signed = amount_abs
            rows.append({
                "source_file": source_file,
                "folio": folio or "",
                "scheme_code": scheme_code or scheme_name,
                "scheme_name": scheme_name,
                "isin": isin,
                "amc": amc,
                "trade_date": trade_date,
                "side": side,
                "units": units_signed,
                "nav": nav,
                "amount": amount_signed,
            })
        except Exception as e:  # noqa: BLE001
            warnings.append(f"row {i}: {e}")
    return rows, warnings


def parse_kfintech_cas(path) -> tuple[list[dict], list[str]]:
    """Parse a KFintech Consolidated Account Statement file (.xls/.xlsx/CSV).

    Auto-detects the statement sheet (``Consolidated Account Statement``) and
    the header row, then delegates to :func:`parse_kfintech_transactions`.
    Returns ``(rows, warnings)`` with the same normalised keys as the CAMS
    importer so deduplication, FIFO tracking and XIRR behave identically.
    """
    import pandas as pd

    p = str(path)
    sheet = None
    try:
        engine = "openpyxl" if _xls_is_ooxml(p) else None
        xl = pd.ExcelFile(p, engine=engine)
        if "Consolidated Account Statement" in xl.sheet_names:
            sheet = "Consolidated Account Statement"
    except Exception:  # noqa: BLE001, S110
        pass
    try:
        if p.lower().endswith(( ".xlsx", ".xls")):
            df = (_read_excel(path, sheet_name=sheet, header=None)
                  if sheet else _read_excel(path, header=None))
        else:
            df = pd.read_csv(path, header=None, sep=None, engine="python")
    except Exception as e:  # noqa: BLE001
        return [], [f"Could not read KFintech CAS: {path}: {e}"]
    if df is None or df.empty:
        return [], ["KFintech CAS empty"]

    best, best_score = 0, -1
    for i in range(min(10, len(df))):
        norm = [_norm_col(str(x)) for x in df.iloc[i].tolist()]
        score = sum(1 for c in norm if c) + (
            200 if KFINTECH_HEADER_COLUMNS & set(norm) else 0)
        if score > best_score:
            best_score, best = score, i
    header = [str(x).strip() for x in df.iloc[best].tolist()]
    data = df.iloc[best + 1:].copy()
    seen: dict[str, int] = {}
    cols = []
    for j, h in enumerate(header):
        name = h if h and h.lower() not in ("nan", "none") else f"col{j}"
        if name in seen:
            seen[name] += 1
            name = f"{name}_{seen[name]}"
        else:
            seen[name] = 0
        cols.append(name)
    data.columns = cols
    data = data.reset_index(drop=True)

    return parse_kfintech_transactions(data, source_file=p)


def _is_kfintech_witr(path) -> bool:
    """Auto-detect a KFintech Investor Transaction Report (WITR).

    Detection: sheet name containing WITR/transaction-report keywords (Excel) or
    a header row whose columns contain the WITR canonical set
    {FundName, Investor Name, Account Number, Product Code, Scheme Description,
    Transaction Date, Transaction Description, Amount, Units, NAV, SchemeISIN}.
    """
    for sn in _kfintech_sheet_names(path):
        n = _norm_col(sn)
        if any(k in n for k in ("witr", "investortransactionreport",
                                "transactionreport", "investortransaction")):
            return True
    try:
        import pandas as pd

        p = str(path)
        if p.lower().endswith(( ".xlsx", ".xls")):
            raw = _read_excel(path, header=None, nrows=8)
        else:
            raw = pd.read_csv(path, header=None, sep=None, engine="python", nrows=8)
    except Exception:  # noqa: BLE001
        return False
    if raw is None or raw.empty:
        return False
    return _is_kfintech_witr_df(raw)


def parse_kfintech_witr(path) -> tuple[list[dict], list[str]]:
    """Parse a KFintech Investor Transaction Report file (.xls/.xlsx/CSV).

    Auto-detects the WITR sheet and header row, then delegates to
    :func:`parse_kfintech_witr_transactions`. Returns ``(rows, warnings)`` with
    the same normalised keys as the CAMS importer so deduplication, FIFO tracking
    and XIRR behave identically across registrars.
    """
    import pandas as pd

    p = str(path)
    sheet = None
    try:
        engine = "openpyxl" if _xls_is_ooxml(p) else None
        xl = pd.ExcelFile(p, engine=engine)
        for sn in xl.sheet_names:
            n = _norm_col(sn)
            if any(k in n for k in ("witr", "investortransactionreport",
                                    "transactionreport", "investortransaction")):
                sheet = sn
                break
    except Exception:  # noqa: BLE001, S110
        pass
    try:
        if p.lower().endswith(( ".xlsx", ".xls")):
            df = (_read_excel(path, sheet_name=sheet, header=None)
                  if sheet else _read_excel(path, header=None))
        else:
            df = pd.read_csv(path, header=None, sep=None, engine="python")
    except Exception as e:  # noqa: BLE001
        return [], [f"Could not read KFintech WITR: {path}: {e}"]
    if df is None or df.empty:
        return [], ["KFintech WITR empty"]

    best, best_score = 0, -1
    for i in range(min(10, len(df))):
        norm = [_norm_col(str(x)) for x in df.iloc[i].tolist()]
        score = sum(1 for c in norm if c) + (
            200 if KFINTECH_WITR_REQUIRED_COLUMNS & set(norm) else 0)
        if score > best_score:
            best_score, best = score, i
    header = [str(x).strip() for x in df.iloc[best].tolist()]
    data = df.iloc[best + 1:].copy()
    seen: dict[str, int] = {}
    cols = []
    for j, h in enumerate(header):
        name = h if h and h.lower() not in ("nan", "none") else f"col{j}"
        if name in seen:
            seen[name] += 1
            name = f"{name}_{seen[name]}"
        else:
            seen[name] = 0
        cols.append(name)
    data.columns = cols
    data = data.reset_index(drop=True)

    return parse_kfintech_witr_transactions(data, source_file=p)


def parse_current_valuation(path, include_zero_balance: bool = False) -> list[dict]:
    """Parse an AMC 'current valuation' statement into per-scheme holding rows.

    Each row: scheme_code, scheme_name, folio, units, nav (current/units),
    nav_date (ISO), current_value, cost_value. By default rows with no positive
    units are skipped (exited / zero-balance schemes). Set ``include_zero_balance``
    to True to also surface exited schemes (units <= 0) so callers can tell which
    historically-held schemes are no longer held per the registrar snapshot.

    Returns a list of row dicts keyed by the raw scheme code as it appears in
    the valuation file (e.g. AMC product code ``P8009``, stub ``952`` or ISIN).
    """
    try:
        df = _load_table(path)
    except Exception:  # noqa: BLE001
        return []
    if df is None or getattr(df, "empty", True):
        return []
    cols = _detect_val_columns(df)
    # Fallback: when a portfolio-disclosure statement has no scheme_code column
    # but carries ISINs, use ISIN as the scheme identifier. Downstream
    # resolve_kfintech_amfi() maps ISIN -> AMFI code, so NAV lookup works.
    if "scheme_code" not in cols and "isin" in cols:
        cols["scheme_code"] = cols["isin"]
    if "scheme_code" not in cols or "units" not in cols:
        return []
    out: list[dict] = []
    for _, r in df.iterrows():
        code = r.get(cols["scheme_code"])
        code = "" if code is None else str(code).strip()
        units = _to_float(r.get(cols["units"])) if "units" in cols else None
        if not code or code.lower() in ("nan", "none") or units is None:
            continue
        if units <= 0 and not include_zero_balance:
            continue
        cur = _to_float(r.get(cols["current_value"])) if "current_value" in cols else None
        cost = _to_float(r.get(cols["cost_value"])) if "cost_value" in cols else None
        navd = _to_iso(r.get(cols["nav_date"])) if "nav_date" in cols else None
        name = r.get(cols["scheme_name"]) if "scheme_name" in cols else None
        folio = r.get(cols["folio"]) if "folio" in cols else None
        nav = (cur / units) if (cur and units > 0) else None
        out.append({
            "scheme_code": code,
            "scheme_name": "" if name is None else str(name).strip(),
            "folio": "" if folio is None else str(folio).strip(),
            "units": units,
            "nav": nav,
            "nav_date": navd,
            "current_value": cur,
            "cost_value": cost,
        })
    return out
