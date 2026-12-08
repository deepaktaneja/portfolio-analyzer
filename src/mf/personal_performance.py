"""Personal (user-transaction) holding performance analytics.

All functions are pure and deterministic: they take the user's MF
transaction ledger and per-scheme NAV series and compute strictly
personal returns (trailing XIRR per horizon, calendar-year Modified
Dietz returns, unit-adjusted holding series with drawdown / risk
ratios). Nothing here uses AMC/fund-house advertised returns.

Trailing XIRR spec (per scheme and portfolio level): for horizon N
in ``HORIZONS`` (1, 2, 3, 5, 7), with ``T`` the latest valuation
date and ``T0 = T - N years``:

- if the user's first purchase in the scheme occurred after
  ``T0``, the trailing XIRR for that horizon is ``None`` (never
  backfilled);
- flows: initial outflow at ``T0`` of ``-(units_held_on_T0 *
  nav_on_T0)``; all actual user cashflows strictly between
  ``(T0, T]`` (buys negative, sells/dividends positive); terminal
  inflow at ``T`` of ``+(units_held_at_T * nav_at_T)``.
"""
from __future__ import annotations

from datetime import date

from mf.accounting import BUY_SIDES, DIVIDEND_SIDES, SELL_SIDES
from mf.analytics import annualized_volatility
from mf.analytics import max_drawdown as _mf_max_drawdown
from src.xirr import annualize_pct, compute_xirr, to_date

TRADING_DAYS = 252
RISK_FREE_ANNUAL = 0.065
HORIZONS = (1, 2, 3, 5, 7)


# ---------------------------------------------------------------------------
# Transaction normalisation
# ---------------------------------------------------------------------------

def _get(t, *names, default=None):
    if isinstance(t, dict):
        for n in names:
            if t.get(n) is not None:
                return t.get(n)
        return default
    for n in names:
        v = getattr(t, n, None)
        if v is not None:
            return v
    return default


def parse_tx(t) -> dict | None:
    """Normalise one transaction (dict or object) to a canonical dict."""
    code = _get(t, "scheme_code", "isin", "security")
    code = str(code or "").strip()
    if not code:
        return None
    d = _get(t, "trade_date", "date", "transaction_date")
    try:
        d = to_date(d)
    except Exception:  # noqa: BLE001
        return None
    side = str(_get(t, "side", "side_type", default="") or "").strip().upper()
    units = _get(t, "units", "quantity", "qty", default=0) or 0
    amount = _get(t, "amount", "net_amount", default=0) or 0
    return {
        "scheme_code": code,
        "date": d,
        "side": side,
        "units": float(units or 0),
        "amount": float(amount or 0),
    }


def txs_by_scheme(transactions) -> dict[str, list[dict]]:
    """Group normalised transactions by scheme code."""
    out: dict[str, list[dict]] = {}
    for t in transactions or []:
        tx = parse_tx(t)
        if tx is None:
            continue
        out.setdefault(tx["scheme_code"], []).append(tx)
    for lst in out.values():
        lst.sort(key=lambda r: r["date"])
    return out


def _norm_txs(txs) -> list[dict]:
    """Normalise a raw transaction list (dicts or objects)."""
    out: list[dict] = []
    for t in txs or []:
        tx = parse_tx(t)
        if tx is not None:
            out.append(tx)
    return out


# ---------------------------------------------------------------------------
# Unit / NAV lookups
# ---------------------------------------------------------------------------

def units_held_on(txs, d) -> float:
    """Units held on/before ``d`` (buys add, sells subtract)."""
    u = 0.0
    for t in txs or []:
        if t["date"] <= d:
            if t["side"] in BUY_SIDES:
                u += t["units"]
            elif t["side"] in SELL_SIDES:
                u -= t["units"]
    return max(0.0, u)


def first_purchase_date(txs) -> date | None:
    ds = [t["date"] for t in txs or [] if t["side"] in BUY_SIDES]
    return min(ds) if ds else None


def add_years(d: date, years: int) -> date:
    """Return ``d`` shifted by ``years`` (calendar years, Feb 29 safe)."""
    try:
        return d.replace(year=d.year + years)
    except ValueError:  # Feb 29 -> Feb 28
        return date(d.year + years, 2, 28)


def nav_on(series, d) -> float | None:
    """NAV at the latest observation date <= ``d`` (series is sorted)."""
    best = None
    for dd, v in series or []:
        if dd <= d and (best is None or dd >= best[0]):
            best = (dd, v)
    return best[1] if best else None


def tx_flows_between(txs, lo, hi) -> list[tuple[date, float]]:
    """Actual user cashflows strictly between ``lo`` and ``hi``."""
    flows: list[tuple[date, float]] = []
    for t in txs or []:
        if lo < t["date"] <= hi:
            if t["side"] in BUY_SIDES:
                flows.append((t["date"], -abs(t["amount"])))
            elif t["side"] in SELL_SIDES or t["side"] in DIVIDEND_SIDES:
                flows.append((t["date"], abs(t["amount"])))
    return flows


# ---------------------------------------------------------------------------
# Trailing personal XIRR (per scheme and portfolio level)
# ---------------------------------------------------------------------------

def personal_trailing_xirr(txs, series, n) -> float | None:
    """Trailing XIRR (%) for horizon ``n`` years, or None."""
    txs = _norm_txs(txs)
    if not txs or not series:
        return None
    dates = [d for d, _ in series] + [t["date"] for t in txs]
    if not dates:
        return None
    T = max(dates)
    T0 = add_years(T, -int(n))
    f = first_purchase_date(txs)
    if f is None or f > T0:
        return None
    flows: list[tuple[date, float]] = []
    u0 = units_held_on(txs, T0)
    nav0 = nav_on(series, T0)
    if u0 > 0 and nav0 is not None:
        flows.append((T0, -(u0 * nav0)))
    flows.extend(tx_flows_between(txs, T0, T))
    uT = units_held_on(txs, T)
    navT = nav_on(series, T)
    if uT > 0 and navT is not None:
        flows.append((T, uT * navT))
    if len(flows) < 2:
        return None
    xirr = compute_xirr(flows)
    if xirr is None:
        return None
    return annualize_pct(xirr)


def portfolio_trailing_xirrs(txs_by_scheme, series_by_scheme,
                             horizons=HORIZONS) -> dict[str, float | None]:
    """Portfolio-level trailing XIRRs for each horizon in ``horizons``."""
    out: dict[str, float | None] = {}
    all_dates: list[date] = []
    for lst in txs_by_scheme.values():
        all_dates.extend(t["date"] for t in lst)
    for s in series_by_scheme.values():
        all_dates.extend(d for d, _ in s)
    if not all_dates:
        return {f"{n}y": None for n in horizons}
    T = max(all_dates)
    fds = [first_purchase_date(lst) for lst in txs_by_scheme.values() if lst]
    fds = [f for f in fds if f is not None]
    for n in horizons:
        T0 = add_years(T, -int(n))
        if not fds or min(fds) > T0:
            out[f"{n}y"] = None
            continue
        flows: list[tuple[date, float]] = []
        for code, lst0 in txs_by_scheme.items():
            lst = _norm_txs(lst0)
            u0 = units_held_on(lst, T0)
            nav0 = nav_on(series_by_scheme.get(code, []), T0)
            if u0 > 0 and nav0 is not None:
                flows.append((T0, -(u0 * nav0)))
            flows.extend(tx_flows_between(lst, T0, T))
            uT = units_held_on(lst, T)
            navT = nav_on(series_by_scheme.get(code, []), T)
            if uT > 0 and navT is not None:
                flows.append((T, uT * navT))
        if len(flows) < 2:
            out[f"{n}y"] = None
            continue
        xirr = compute_xirr(flows)
        out[f"{n}y"] = annualize_pct(xirr) if xirr is not None else None
    return out


# ---------------------------------------------------------------------------
# Calendar year returns (Modified Dietz)
# ---------------------------------------------------------------------------

def modified_dietz(flows, t0, tn) -> float | None:
    """Modified Dietz return over [t0, tn] from (date, amount) flows."""
    if tn is None or tn <= t0:
        return None
    total_days = (tn - t0).days
    if total_days <= 0:
        return None
    num = 0.0
    den = 0.0
    for d, amt in flows or []:
        x = ((d - t0).days) / total_days
        if amt > 0:
            num += amt * (1.0 + x)
        elif amt < 0:
            den += (-amt) * (1.0 - x)
    if den <= 0:
        return None
    return num / den - 1.0


def _calendar_year_return(txs, series, Y) -> float | None:
    txs = _norm_txs(txs)
    dset = [t["date"] for t in txs] + [d for d, _ in series]
    if not dset:
        return None
    T = max(dset)
    start = date(Y, 1, 1)
    end = date(Y, 12, 31) if Y < T.year else T
    u_start = units_held_on(txs, start)
    u_end = units_held_on(txs, end)
    if u_end <= 0:
        return None
    f = first_purchase_date(txs)
    if f is None:
        return None
    if u_start > 0:
        t0 = start
    elif start < f <= end:
        t0 = f
    else:
        return None
    flows: list[tuple[date, float]] = []
    u0 = units_held_on(txs, t0)
    nav0 = nav_on(series, t0)
    if u0 > 0 and nav0 is not None:
        flows.append((t0, -(u0 * nav0)))
    flows.extend(tx_flows_between(txs, t0, end))
    u_end_nav = units_held_on(txs, end)
    nav_end = nav_on(series, end)
    if u_end_nav > 0 and nav_end is not None:
        flows.append((end, u_end_nav * nav_end))
    return modified_dietz(flows, t0, end)


def personal_calendar_year_returns(txs, series, years=None) -> dict[str, float | None]:
    """Calendar-year Modified Dietz returns keyed '2020', '2021', ...

    If ``years`` is None, all years present in the data are used.
    """
    if years is None:
        dset = [t["date"] for t in txs] + [d for d, _ in series]
        years = sorted({d.year for d in dset}) if dset else []
    return {f"{Y}": _calendar_year_return(txs, series, Y) for Y in years}


# ---------------------------------------------------------------------------
# Unit-adjusted holding series (for drawdown / risk ratios)
# ---------------------------------------------------------------------------

def unit_adjusted_series(txs, series) -> list[tuple[date, float]]:
    """Series of (date, units * NAV) at dates where the user held units."""
    txs = _norm_txs(txs)
    if not txs or not series:
        return []
    dates = sorted({t["date"] for t in txs} | {d for d, _ in series})
    pts: list[tuple[date, float]] = []
    for d in dates:
        u = units_held_on(txs, d)
        if u > 0:
            nav = nav_on(series, d)
            if nav is not None and nav > 0:
                pts.append((d, u * nav))
    return pts


def _series_value_at(pts: dict[date, float], d: date) -> float | None:
    best = None
    for dd in sorted(pts):
        if dd <= d:
            best = pts[dd]
        else:
            break
    return best


def portfolio_unit_adjusted_series(txs_by_scheme, series_by_scheme) -> list[tuple[date, float]]:
    """Portfolio-level unit-adjusted series (sum over schemes)."""
    per_scheme_pts: dict[str, dict[date, float]] = {}
    all_dates: set[date] = set()
    for code, lst0 in txs_by_scheme.items():
        lst = _norm_txs(lst0)
        pts = unit_adjusted_series(lst, series_by_scheme.get(code, []))
        per_scheme_pts[code] = dict(pts)
        all_dates.update(d for d, _ in pts)
    out: list[tuple[date, float]] = []
    for d in sorted(all_dates):
        total = 0.0
        for code, pts in per_scheme_pts.items():
            v = _series_value_at(pts, d)
            if v is not None and v > 0:
                total += v
        if total > 0:
            out.append((d, total))
    return out


# ---------------------------------------------------------------------------
# Risk metrics from a unit-adjusted series
# ---------------------------------------------------------------------------

def risk_metrics(series, window_years=None) -> dict:
    """Drawdown / volatility / Sharpe / Sortino for a (date, value) series.

    ``window_years`` optionally restricts the analysis to the last
    ``window_years`` years of the series.

    Conventions: period returns are point-to-point value ratios
    (r_i = v_i / v_{i-1} - 1) over consecutive series points;
    ``annualized_return`` is the mean of those period returns;
    ``annualized_volatility`` = pstdev(period returns) * sqrt(252);
    ``annualized_downside_deviation`` (used for Sortino) =
    pstdev(negative period returns) * sqrt(252) (None when there
    are fewer than 2 negative returns);
    Sharpe = (mean - 6.5%) / annualized_volatility;
    Sortino = (mean - 6.5%) / annualized_downside_deviation;
    max_drawdown comes from the peak-to-trough drawdown over the
    series; current_drawdown = last value / peak value - 1.
    """
    s = list(series or [])
    if window_years is not None and s:
        T = s[-1][0]
        cutoff = add_years(T, -int(window_years))
        s = [(d, v) for d, v in s if d >= cutoff]
    empty = {
        "annualized_return": None,
        "annualized_volatility": None,
        "max_drawdown": None,
        "current_drawdown": None,
        "sharpe": None,
        "sortino": None,
    }
    if len(s) < 2:
        return empty
    rets: list[float] = []
    for i in range(1, len(s)):
        prev, cur = s[i - 1][1], s[i][1]
        if prev > 0 and cur > 0:
            rets.append(cur / prev - 1.0)
    if not rets:
        return empty
    vol = annualized_volatility(rets)
    mean_ret = sum(rets) / len(rets)
    neg = [r for r in rets if r < 0]
    dd_dev = annualized_volatility(neg) if len(neg) >= 2 else None
    mdd = _mf_max_drawdown(s)
    peak = max(v for _, v in s)
    current_dd = (s[-1][1] / peak - 1.0) if peak > 0 else None
    sharpe = None
    if vol is not None and vol > 0:
        sharpe = (mean_ret - RISK_FREE_ANNUAL) / vol
    sortino = None
    if dd_dev is not None and dd_dev > 0:
        sortino = (mean_ret - RISK_FREE_ANNUAL) / dd_dev
    return {
        "annualized_return": mean_ret,
        "annualized_volatility": vol,
        "max_drawdown": mdd,
        "current_drawdown": current_dd,
        "sharpe": sharpe,
        "sortino": sortino,
    }


def normalise_nav_series(series) -> list[tuple[date, float]]:
    """Convert raw NAV records (iso strings or dates) into (date, nav) tuples."""
    out: dict[date, float] = {}
    for d, v in series or []:
        try:
            dd = to_date(d)
        except (ValueError, TypeError):
            continue
        try:
            vv = float(v)
        except (TypeError, ValueError):
            continue
        if vv > 0:
            out[dd] = vv
    return sorted(out.items())


def personal_since_inception_xirr(txs, series) -> float | None:
    """Personal XIRR (%) from first purchase to the latest valuation date."""
    txs = _norm_txs(txs)
    if not txs or not series:
        return None
    f = first_purchase_date(txs)
    if f is None:
        return None
    dates = [d for d, _ in series] + [t["date"] for t in txs]
    if not dates:
        return None
    T = max(dates)
    flows: list[tuple[date, float]] = []
    u0 = units_held_on(txs, f)
    nav0 = nav_on(series, f)
    if u0 > 0 and nav0 is not None:
        flows.append((f, -(u0 * nav0)))
    flows.extend(tx_flows_between(txs, f, T))
    uT = units_held_on(txs, T)
    navT = nav_on(series, T)
    if uT > 0 and navT is not None:
        flows.append((T, uT * navT))
    if len(flows) < 2:
        return None
    xirr = compute_xirr(flows)
    if xirr is None:
        return None
    return annualize_pct(xirr)


def _portfolio_calendar_year_return(txs_by_scheme, series_by_scheme, Y) -> float | None:
    merged_txs: list[dict] = []
    for lst in txs_by_scheme.values():
        merged_txs.extend(_norm_txs(lst))
    merged_txs.sort(key=lambda r: r["date"])
    dset = [t["date"] for t in merged_txs]
    for s in series_by_scheme.values():
        dset.extend(d for d, _ in s)
    if not dset:
        return None
    T = max(dset)
    start = date(Y, 1, 1)
    end = date(Y, 12, 31) if Y < T.year else T
    V_start = _portfolio_value_at(txs_by_scheme, series_by_scheme, start)
    if V_start is None:
        fds = [first_purchase_date(lst) for lst in txs_by_scheme.values() if lst]
        fds = [f for f in fds if f is not None]
        f = min(fds) if fds else None
        if f is None or not (start < f <= end):
            return None
        t0 = f
        V0 = _portfolio_value_at(txs_by_scheme, series_by_scheme, t0)
    else:
        t0 = start
        V0 = V_start
    if V0 is None:
        return None
    flows: list[tuple[date, float]] = [(t0, -V0)]
    flows.extend(tx_flows_between(merged_txs, t0, end))
    V_end = _portfolio_value_at(txs_by_scheme, series_by_scheme, end)
    if V_end is None:
        return None
    flows.append((end, V_end))
    return modified_dietz(flows, t0, end)


def portfolio_calendar_year_returns(txs_by_scheme, series_by_scheme,
                                   years=None) -> dict[str, float | None]:
    """Portfolio-level calendar-year Modified Dietz returns."""
    if years is None:
        dset = [t["date"] for lst in txs_by_scheme.values() for t in lst]
        for s in series_by_scheme.values():
            dset.extend(d for d, _ in s)
        years = sorted({d.year for d in dset}) if dset else []
    return {
        f"{Y}": _portfolio_calendar_year_return(txs_by_scheme, series_by_scheme, Y)
        for Y in years
    }


def _portfolio_value_at(txs_by_scheme, series_by_scheme, d) -> float | None:
    """Aggregate portfolio holding value at date ``d`` (sum over schemes)."""
    total = 0.0
    for code, lst in txs_by_scheme.items():
        u = units_held_on(lst, d)
        nav = nav_on(series_by_scheme.get(code, []), d)
        if u > 0 and nav is not None:
            total += u * nav
    return total if total > 0 else None


# Calendar years shown in the UI (2020 .. 2026 YTD).
CALENDAR_YEARS = tuple(range(2020, 2027))
TRAILING_HORIZONS = (1, 2, 3, 5, 7)


def personal_performance_summary(transactions, nav_series_by_scheme,
                                 codes=None) -> dict:
    """Compute per-scheme and portfolio personal performance stats.

    Returns ``{"schemes": {code: {...}}, "portfolio": {...}}`` where

    scheme entry has ``trailing_xirr`` ({n}y -> pct|None),
    ``since_inception_xirr``, ``calendar_year_returns`` (year ->
    decimal|None) and ``risk`` (risk_metrics dict).
    portfolio entry has ``trailing_xirr`` (portfolio_trailing_xirrs),
    ``calendar_year_returns`` and ``risk`` (from the portfolio
    unit-adjusted series).
    """
    tx_by = txs_by_scheme(transactions)
    series_by = {}
    for code, raw in (nav_series_by_scheme or {}).items():
        series_by[code] = normalise_nav_series(raw)
    all_codes = set(tx_by.keys())
    if codes:
        all_codes.update(str(c) for c in codes)
    all_codes.update(series_by.keys())
    summary: dict = {"schemes": {}, "portfolio": {}}
    for code in sorted(all_codes):
        txs = tx_by.get(code, [])
        series = series_by.get(code, [])
        trx = {f"{n}y": personal_trailing_xirr(txs, series, n) for n in TRAILING_HORIZONS}
        cal = personal_calendar_year_returns(txs, series, years=list(CALENDAR_YEARS))
        risk = risk_metrics(unit_adjusted_series(txs, series))
        summary["schemes"][code] = {
            "trailing_xirr": trx,
            "since_inception_xirr": personal_since_inception_xirr(txs, series),
            "calendar_year_returns": cal,
            "risk": risk,
        }
    ptrx = portfolio_trailing_xirrs(tx_by, series_by, horizons=TRAILING_HORIZONS)
    pcal = portfolio_calendar_year_returns(tx_by, series_by, years=list(CALENDAR_YEARS))
    pser = portfolio_unit_adjusted_series(tx_by, series_by)
    prisk = risk_metrics(pser)
    summary["portfolio"] = {
        "trailing_xirr": ptrx,
        "since_inception_xirr": portfolio_since_inception_xirr(tx_by, series_by),
        "calendar_year_returns": pcal,
        "risk": prisk,
    }
    return summary



def portfolio_since_inception_xirr(txs_by_scheme, series_by_scheme) -> float | None:
    """Portfolio-level personal XIRR from the first purchase to the latest date."""
    merged_txs: list[dict] = []
    for lst in txs_by_scheme.values():
        merged_txs.extend(_norm_txs(lst))
    merged_txs.sort(key=lambda r: r["date"])
    if not merged_txs:
        return None
    f = first_purchase_date(merged_txs)
    if f is None:
        return None
    dates = [t["date"] for t in merged_txs]
    for s in series_by_scheme.values():
        dates.extend(d for d, _ in s)
    if not dates:
        return None
    T = max(dates)
    V0 = _portfolio_value_at(txs_by_scheme, series_by_scheme, f)
    if V0 is None:
        return None
    V_T = _portfolio_value_at(txs_by_scheme, series_by_scheme, T)
    if V_T is None:
        return None
    flows: list[tuple[date, float]] = [(f, -V0)]
    flows.extend(tx_flows_between(merged_txs, f, T))
    flows.append((T, V_T))
    if len(flows) < 2:
        return None
    xirr = compute_xirr(flows)
    if xirr is None:
        return None
    return annualize_pct(xirr)

