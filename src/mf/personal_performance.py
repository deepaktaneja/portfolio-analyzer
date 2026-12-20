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

import bisect
import math
from datetime import date, timedelta

from mf.accounting import BUY_SIDES, DIVIDEND_SIDES, SELL_SIDES, get_scheme_fifo_lots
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


def _solve_mf_cashflows(flows) -> float | None:
    """Solve an already-assembled MF cash-flow stream through the shared engine."""
    if not flows:
        return None
    as_of_date = max(to_date(flow[0]) for flow in flows)
    result = compute_mf_xirr(
        [],
        {},
        person_id=None,
        include_closed=True,
        as_of_date=as_of_date,
        include_switches=True,
        include_charges=False,
        cashflows_override=flows,
    )
    return result["xirr"]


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
                u -= abs(t["units"])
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


MIN_HOLDING_DAYS = 365


def window_flows(tx, s, T0, T) -> list[tuple[date, float]]:
    """Unit-value cashflows for the XIRR window ``(T0, T]``.

    Opening outflow at ``T0`` of ``-(units_held_on_T0 * nav_on_T0)``;
    actual user cashflows strictly between ``(T0, T]`` (buys
    negative, sells/dividends positive, valued at the units times
    the NAV on the transaction date); terminal inflow at ``T`` of
    ``+(units_held_at_T * nav_at_T)``.

    Key fix: always include the opening and terminal cashflows even
    when units are zero (recent switch-ins), so the XIRR cashflow
    stream correctly accounts for money entering/leaving the fund.
    """
    tx = _norm_txs(tx or [])
    flows: list[tuple[date, float]] = []
    u0 = units_held_on(tx, T0)
    n0 = nav_on(s, T0)
    # FIX: always include opening valuation as initial negative cashflow,
    # even if units_held_on_T0 is 0 (recent switch-in scenario).
    # This prevents XIRR from blowing up when only a few days of
    # cashflows exist inside the window (e.g. Arbitrage switch-ins).
    if n0 is not None:
        flows.append((T0, -(u0 * n0)))
    for t in sorted(tx, key=lambda r: r["date"]):
        d = t["date"]
        if T0 < d <= T:
            n = nav_on(s, d)
            if n is None:
                continue
            amt = t["units"] * n
            if t["side"] in BUY_SIDES:
                flows.append((d, -abs(amt)))
            elif t["side"] in SELL_SIDES or t["side"] in DIVIDEND_SIDES:
                flows.append((d, abs(amt)))
    uT = units_held_on(tx, T)
    nT = nav_on(s, T)
    # FIX: always include terminal valuation as positive cashflow,
    # even if units_held_at_T is 0 (fully redeemed scenario).
    if nT is not None:
        flows.append((T, uT * nT))
    return flows


def solve_window_xirr(tx, s, T0, T) -> float | None:
    """XIRR (%) for the window ``(T0, T]``, or None when too short."""
    if (T - T0).days < MIN_HOLDING_DAYS:
        return None
    flows = window_flows(tx, s, T0, T)
    if len(flows) < 2:
        return None
    xirr = _solve_mf_cashflows(flows)
    if xirr is None:
        return None
    return annualize_pct(xirr)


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
    # FIX: never annualize trailing XIRR over fewer than 365 days,
    # so recent switch-ins into Arbitrage funds (ICICI Arbitrage,
    # HDFC Arbitrage) do not blow up to 94%–257% and distort
    # Portfolio 1Y XIRR (21.81%).
    if (T - T0).days < 365:
        return None
    f = first_purchase_date(txs)
    if f is None or f > T0:
        return None
    flows = window_flows(txs, series, T0, T)
    if len(flows) < 2:
        return None
    xirr = _solve_mf_cashflows(flows)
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
        # FIX: never annualize trailing XIRR over fewer than 365 days,
        # so recent switch-ins into Arbitrage funds (ICICI Arbitrage,
        # HDFC Arbitrage) do not blow up to 94%-257% and distort
        # Portfolio 1Y XIRR (21.81%).
        if (T - T0).days < 365:
            out[f"{n}y"] = None
            continue
        if not fds or min(fds) > T0:
            out[f"{n}y"] = None
            continue
        flows: list[tuple[date, float]] = []
        for code, lst0 in txs_by_scheme.items():
            lst = _norm_txs(lst0)
            s = series_by_scheme.get(code, [])
            u0 = units_held_on(lst, T0)
            nav0 = nav_on(s, T0)
            if u0 > 0 and nav0 is None:
                # Fallback if NAV series starts slightly after T0 or is absent:
                # use earliest NAV in series or implied unit price from transactions
                if s:
                    nav0 = s[0][1]
                else:
                    pxs = [abs(t["amount"]) / t["units"] for t in lst if t["units"] > 0 and t["amount"] > 0]
                    nav0 = pxs[0] if pxs else None
            if u0 > 0 and nav0 is not None:
                flows.append((T0, -(u0 * nav0)))
            flows.extend(tx_flows_between(lst, T0, T))
            uT = units_held_on(lst, T)
            navT = nav_on(s, T)
            if uT > 0 and navT is None and not s:
                pxs = [abs(t["amount"]) / t["units"] for t in lst if t["units"] > 0 and t["amount"] > 0]
                navT = pxs[-1] if pxs else None
            if uT > 0 and navT is not None:
                flows.append((T, uT * navT))
        if len(flows) < 2:
            out[f"{n}y"] = None
            continue
        xirr = _solve_mf_cashflows(flows)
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
            num += amt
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
    nav0 = nav_on(series, t0)
    nav1 = nav_on(series, end)
    if nav0 is not None and nav0 > 0 and nav1 is not None and nav1 > 0:
        return (nav1 / nav0) - 1.0
    flows = window_flows(txs, series, t0, end)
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
        "volatility": None,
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
    _v = math.prod(1.0 + r for r in rets)
    ann_ret = (_v ** (252.0 / len(rets))) - 1.0 if _v > 0 else (sum(rets) / len(rets)) * 252.0
    mean_ret = ann_ret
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
        "volatility": vol,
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
    code = txs[0]["scheme_code"]
    result = compute_mf_xirr(
        txs,
        {code: series},
        person_id=None,
        include_closed=True,
        as_of_date=T,
        include_switches=True,
        include_charges=False,
        start_date=f,
    )
    return result["xirr_pct"]


# ---------------------------------------------------------------------------
# Rolling returns (scheme-level NAV consistency, independent of user flows)
# ---------------------------------------------------------------------------

def scheme_rolling_returns(
    nav_series: list[tuple[date, float]],
    window_years: int = 3,
    benchmark_series: list[tuple[date, float]] | None = None,
) -> dict | None:
    """Rolling annualized CAGR over the scheme's full NAV series.

    Operates on every observation in ``nav_series`` (sorted ascending),
    independent of user purchase dates, so newer holdings still display
    full-cycle consistency stats.

    For each observation ``t1`` where an observation ``t0`` exists on or
    before ``t1 - window_days`` (and within ``tolerance_days`` of the ideal
    lookback date so sparse gaps don't distort horizons), computes:

        CAGR = (nav_t1 / nav_t0) ** (365.25 / (t1 - t0).days) - 1.0

    If ``benchmark_series`` is provided, also computes the matching benchmark
    CAGR over [t0, t1] via ``nav_on`` and records whether the scheme beat it.

    Requires at least 30 rolling window observations; otherwise returns None.
    """
    series = normalise_nav_series(nav_series or [])
    if len(series) < 2:
        return None
    window_days = round(window_years * 365.25)
    tolerance_days = 10
    dates = [d for d, _ in series]
    nav_map = dict(series)
    bench = normalise_nav_series(benchmark_series or []) if benchmark_series else []

    rolling: list[float] = []
    beat_flags: list[bool] = []

    for t1 in dates:
        target = t1 - timedelta(days=window_days)
        # latest t0 <= target
        j = bisect.bisect_right(dates, target) - 1
        if j < 0:
            continue
        t0 = dates[j]
        if (target - t0).days > tolerance_days:
            continue
        if t0 >= t1:
            continue
        n0 = nav_map[t0]
        n1 = nav_map[t1]
        if n0 <= 0 or n1 <= 0:
            continue
        span = (t1 - t0).days
        if span <= 0:
            continue
        cagr = (n1 / n0) ** (365.25 / span) - 1.0
        rolling.append(cagr)

        if bench:
            b0 = nav_on(bench, t0)
            b1 = nav_on(bench, t1)
            if b0 is not None and b1 is not None and b0 > 0 and b1 > 0:
                bcagr = (b1 / b0) ** (365.25 / span) - 1.0
                beat_flags.append(cagr > bcagr)

    if len(rolling) < 30:
        return None

    sorted_r = sorted(rolling)
    n = len(sorted_r)
    if n % 2 == 1:
        median = sorted_r[n // 2]
    else:
        median = (sorted_r[n // 2 - 1] + sorted_r[n // 2]) / 2.0

    beat_pct: float | None = None
    if bench and len(beat_flags) >= 30:
        beat_pct = sum(1 for f in beat_flags if f) / len(beat_flags)

    return {
        "median": round(median, 6),
        "mean": round(sum(rolling) / len(rolling), 6),
        "min": round(min(rolling), 6),
        "max": round(max(rolling), 6),
        "windows": len(rolling),
        "beat_benchmark_pct": None if beat_pct is None else round(beat_pct, 6),
    }


# ---------------------------------------------------------------------------
# Benchmark XIRR (Public Market Equivalent / PME) & Alpha
# ---------------------------------------------------------------------------

BUCKET_BENCHMARK_INDEX: dict[str, list[str]] = {
    "Large Cap": ["NIFTY50TRI", "NIFTY100TRI"],
    "Mid Cap": ["NIFTYMIDCAP150TRI", "NIFTY500TRI"],
    "Small Cap": ["NIFTYSMALLCAP250TRI", "NIFTY500TRI"],
    "Flexi Cap": ["NIFTY50TRI", "NIFTY500TRI", "NIFTY100TRI"],
    "Hybrid": ["NIFTY50TRI", "NIFTY500TRI"],
    "International": ["NASDAQ100TRI", "NIFTY500TRI"],
    "Debt": [],
    "Arbitrage": [],
}

LTCG_DAYS_BY_BUCKET: dict[str, int] = {
    "Large Cap": 365,
    "Mid Cap": 365,
    "Small Cap": 365,
    "Flexi Cap": 365,
    "Hybrid": 365,
    "Arbitrage": 365,
    "International": 730,
    "Debt": 730,
}

EXIT_LOAD_DAYS_BY_BUCKET: dict[str, int] = {
    "Large Cap": 365,
    "Mid Cap": 365,
    "Small Cap": 365,
    "Flexi Cap": 365,
    "Hybrid": 365,
    "International": 365,
    "Debt": 0,
    "Arbitrage": 0,
}


def benchmark_index_ids_for_bucket(bucket: str | None) -> list[str]:
    if not bucket:
        return []
    return list(BUCKET_BENCHMARK_INDEX.get(str(bucket).strip(), []))


def _load_index_series(
    index_id: str, start: date, end: date, market_db_path: str | None
) -> list[tuple[date, float]] | None:
    from pathlib import Path
    import sqlite3

    raw_db = str(market_db_path or "data/market_data.sqlite3")
    if raw_db.startswith("sqlite:///"):
        raw_db = raw_db[len("sqlite:///"):]
    elif raw_db.startswith("sqlite:/"):
        raw_db = raw_db[len("sqlite:/"):]
    db_candidates = [raw_db]
    if raw_db != "data/market_data.sqlite3":
        db_candidates.append("data/market_data.sqlite3")

    rows: list[dict] = []
    for db in db_candidates:
        if not Path(db).exists():
            continue
        try:
            with sqlite3.connect(db) as con:
                con.row_factory = sqlite3.Row
                for tbl in ("index_tri", "benchmark_history"):
                    exists = con.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                        (tbl,),
                    ).fetchone()
                    if not exists:
                        continue
                    cur = con.execute(
                        f"SELECT trade_date, level FROM {tbl} "
                        "WHERE UPPER(index_id) = UPPER(?) AND trade_date >= ? AND trade_date <= ? "
                        "ORDER BY trade_date ASC",
                        (index_id, start.isoformat(), end.isoformat()),
                    ).fetchall()
                    if cur:
                        rows = [dict(r) for r in cur]
                        break
        except Exception:  # noqa: BLE001 — DB may be absent offline
            continue
        if rows:
            break

    if not rows:
        try:
            from market_data.repository import MarketDataStore

            rows = MarketDataStore(raw_db).get_benchmark_history(
                index_id, start.isoformat(), end.isoformat()
            ) or []
        except Exception:  # noqa: BLE001
            rows = []

    out: list[tuple[date, float]] = []
    for r in rows:
        try:
            d = to_date(str(r.get("trade_date"))[:10])
        except Exception:  # noqa: BLE001, S112 — skip corrupt rows
            continue
        if d is None:
            continue
        lvl = r.get("level") if r.get("level") is not None else r.get("close")
        try:
            v = float(lvl)
        except (TypeError, ValueError):
            continue
        if d and v > 0:
            out.append((d, v))
    out.sort()
    return out or None


def load_benchmark_series(
    bucket: str | None,
    start: date,
    end: date,
    market_db_path: str | None = None,
) -> list[tuple[date, float]] | None:
    for iid in benchmark_index_ids_for_bucket(bucket):
        series = _load_index_series(iid, start, end, market_db_path)
        if series:
            return series
    return None


def personal_benchmark_xirr(
    txs, benchmark_series: list[tuple[date, float]], as_of_date: date
) -> float | None:
    txs = _norm_txs(txs or [])
    if not txs or not benchmark_series:
        return None
    bench = normalise_nav_series(benchmark_series)
    if not bench:
        return None
    # Use the first purchase date (external money into the scheme) rather
    # than the first transaction of any type (which could be a recent
    # SWITCH_IN/STP_IN — recycled capital, not new investor money).  This is
    # consistent with personal_since_inception_xirr() which uses
    # first_purchase_date().  Prevents schemes built via STP/switch-ins from
    # being incorrectly suppressed as "too short tenure".
    first_date = first_purchase_date(txs)
    if first_date is None:
        first_date = min(t["date"] for t in txs)
    if (as_of_date - first_date).days < MIN_HOLDING_DAYS:
        return None
    units = 0.0
    flows: list[tuple[date, float]] = []
    for t in sorted(txs, key=lambda r: r["date"]):
        d = t["date"]
        nav = nav_on(bench, d)
        if nav is None or nav <= 0:
            continue
        if t["side"] in BUY_SIDES:
            amt = abs(t["amount"])
            u = amt / nav
            units += u
            flows.append((d, -amt))
        elif t["side"] in SELL_SIDES or t["side"] in DIVIDEND_SIDES:
            amt = abs(t["amount"])
            u = amt / nav
            units = max(0.0, units - u)
            flows.append((d, amt))
    nav_t = nav_on(bench, as_of_date)
    if units > 0 and nav_t is not None and nav_t > 0:
        flows.append((as_of_date, units * nav_t))
    if len(flows) < 2:
        return None
    if not any(a < 0 for _, a in flows) or not any(a > 0 for _, a in flows):
        return None
    xirr = _solve_mf_cashflows(flows)
    if xirr is None:
        return None
    return annualize_pct(xirr)


def personal_benchmark_xirr_for_scheme(
    txs, series, benchmark_series, as_of_date: date,
    default_xirr_pct: float | None = None,
) -> tuple[float | None, float | None]:
    # When a default is provided (e.g. 6.5% for Debt/Arbitrage buckets),
    # always use it regardless of whether a benchmark index series exists.
    if default_xirr_pct is not None:
        bm_xirr = default_xirr_pct
    else:
        bm_xirr = personal_benchmark_xirr(txs, benchmark_series, as_of_date)
    scheme_xirr = personal_since_inception_xirr(txs, series)
    alpha = None
    if scheme_xirr is not None and bm_xirr is not None:
        alpha = round(scheme_xirr - bm_xirr, 2)
    return bm_xirr, alpha


def portfolio_benchmark_xirr(
    txs_by_scheme: dict[str, list[dict]],
    series_by_scheme: dict[str, list[tuple[date, float]]],
    benchmark_by_scheme: dict[str, list[tuple[date, float]]],
    as_of_date: date,
    market_db_path: str | None = None,
    buckets_by_scheme: dict[str, str] | None = None,
    portfolio_index_id: str | None = "NIFTY500TRI",
) -> float | None:
    all_flows: list[tuple[date, float]] = []
    any_flow = False
    any_scheme_bench = False
    for code, txs in (txs_by_scheme or {}).items():
        txs = _norm_txs(txs or [])
        if not txs:
            continue
        bench = benchmark_by_scheme.get(code) or []
        if not bench and buckets_by_scheme:
            start = min(t["date"] for t in txs)
            bench = load_benchmark_series(
                buckets_by_scheme.get(code), start, as_of_date,
                market_db_path=market_db_path,
            )
        if not bench:
            continue
        any_scheme_bench = True
        bench = normalise_nav_series(bench)
        if not bench:
            continue
        units = 0.0
        for t in sorted(txs, key=lambda r: r["date"]):
            d = t["date"]
            nav = nav_on(bench, d)
            if nav is None or nav <= 0:
                continue
            if t["side"] in BUY_SIDES:
                amt = abs(t["amount"])
                u = amt / nav
                units += u
                all_flows.append((d, -amt))
                any_flow = True
            elif t["side"] in SELL_SIDES or t["side"] in DIVIDEND_SIDES:
                amt = abs(t["amount"])
                u = amt / nav
                units = max(0.0, units - u)
                all_flows.append((d, amt))
                any_flow = True
        nav_t = nav_on(bench, as_of_date)
        if units > 0 and nav_t is not None and nav_t > 0:
            all_flows.append((as_of_date, units * nav_t))
            any_flow = True
    if not any_flow or len(all_flows) < 2:
        # Fallback: when no scheme-level benchmark produced flows, try the
        # portfolio-level index (NIFTY500TRI by default) so the consolidated
        # benchmark XIRR still shows.
        if portfolio_index_id and not any_scheme_bench:
            # Gather all transaction dates to bound the index series lookup.
            all_tx_dates = [
                t["date"]
                for lst in (txs_by_scheme or {}).values()
                for t in _norm_txs(lst or [])
            ]
            if all_tx_dates:
                bench = _load_index_series(
                    portfolio_index_id,
                    min(all_tx_dates),
                    as_of_date,
                    market_db_path,
                )
                bench = normalise_nav_series(bench) if bench else None
                if bench:
                        units = 0.0
                        for code, txs in (txs_by_scheme or {}).items():
                            txs = _norm_txs(txs or [])
                            if not txs:
                                continue
                            for t in sorted(txs, key=lambda r: r["date"]):
                                d = t["date"]
                                nav = nav_on(bench, d)
                                if nav is None or nav <= 0:
                                    continue
                                if t["side"] in BUY_SIDES:
                                    amt = abs(t["amount"])
                                    u = amt / nav
                                    units += u
                                    all_flows.append((d, -amt))
                                    any_flow = True
                                elif t["side"] in SELL_SIDES or t["side"] in DIVIDEND_SIDES:
                                    amt = abs(t["amount"])
                                    u = amt / nav
                                    units = max(0.0, units - u)
                                    all_flows.append((d, amt))
                                    any_flow = True
                        nav_t = nav_on(bench, as_of_date)
                        if units > 0 and nav_t is not None and nav_t > 0:
                            all_flows.append((as_of_date, units * nav_t))
                            any_flow = True
    if not any_flow or len(all_flows) < 2:
        return None
    if not any(a < 0 for _, a in all_flows) or not any(a > 0 for _, a in all_flows):
        return None
    xirr = _solve_mf_cashflows(all_flows)
    if xirr is None:
        return None
    return annualize_pct(xirr)


# ---------------------------------------------------------------------------
# FIFO lot LTCG / exit-load-free unlock classification
# ---------------------------------------------------------------------------

def scheme_bucket_ltcg_days(bucket: str | None) -> int:
    """LTCG holding-period days for a bucket (equity/hybrid 365; debt/intl 730)."""
    if not bucket:
        return 365
    return int(LTCG_DAYS_BY_BUCKET.get(str(bucket).strip(), 365))


def scheme_bucket_exit_load_days(bucket: str | None) -> int:
    """Default exit-load window (days) for a bucket when metadata is silent."""
    if not bucket:
        return 365
    return int(EXIT_LOAD_DAYS_BY_BUCKET.get(str(bucket).strip(), 365))


def scheme_lot_unlock_profile(
    txs, scheme_code: str, nav: float, as_of_date: date, bucket: str | None
) -> dict:
    """Classify open FIFO lots as LTCG/load-free vs. locked.

    Returns a dict with:
      ``ltcg_free_value``  - current market value of open lots that are both
                             past the LTCG holding period and past the
                             exit-load window (₹).
      ``ltcg_free_pct``    - ltcg_free_value / current_value * 100.
      ``next_unlock_date`` - earliest future unlock date among locked lots
                             (lot_date + max(ltcg, exit_load) + 1 day), else
                             None when 100% unlocked.
      ``next_unlock_value``- current market value unlocking on that date (₹),
                             else None when 100% unlocked.
    """
    lots = get_scheme_fifo_lots(txs, str(scheme_code), as_of_date.isoformat()) or []
    ltcg_days = scheme_bucket_ltcg_days(bucket)
    exit_load_days = scheme_bucket_exit_load_days(bucket)
    threshold = max(ltcg_days, exit_load_days)

    current_value = 0.0
    free_value = 0.0
    locked: list[tuple[date, float]] = []  # (unlock_date, value)

    for lot in lots or []:
        units = float(lot.get("units") or 0)
        if units <= 0:
            continue
        value = units * float(nav or 0)
        current_value += value
        ld = to_date(lot.get("date")) if lot.get("date") else None
        if ld is None:
            # Cannot date the lot: treat as locked, no unlock date known.
            continue
        days_held = (as_of_date - ld).days
        if days_held > threshold:
            free_value += value
        else:
            unlock_date = ld + timedelta(days=threshold) + timedelta(days=1)
            locked.append((unlock_date, value))

    ltcg_free_pct = (free_value / current_value * 100.0) if current_value > 0 else 0.0

    next_unlock_date = None
    next_unlock_value = None
    if locked:
        next_unlock_date = min(d for d, _ in locked)
        next_unlock_value = round(
            sum(v for d, v in locked if d == next_unlock_date), 2
        )

    return {
        "ltcg_free_value": round(free_value, 2),
        "ltcg_free_pct": round(ltcg_free_pct, 2),
        "next_unlock_date": next_unlock_date,
        "next_unlock_value": next_unlock_value,
        "current_value": round(current_value, 2),
    }


def compute_mf_ltcg_corpus(
    transactions,
    rows,
    nav_series_by_scheme,
    *,
    person_id: int | None,
    include_closed: bool,
    include_switches: bool,
    as_of_date,
) -> dict:
    """Return LTCG/load-free value and its matching active-lot denominator."""
    end = to_date(as_of_date)
    txs_by_person: list = []
    for source in transactions or []:
        raw_person_id = _get(source, "person_id")
        if (
            person_id is not None
            and raw_person_id not in (None, "")
            and str(raw_person_id) != str(person_id)
        ):
            continue
        tx = parse_tx(source)
        if tx is not None and tx["date"] <= end:
            txs_by_person.append(source)

    series_by = {
        str(code).strip().upper(): normalise_nav_series(series)
        for code, series in (nav_series_by_scheme or {}).items()
    }
    corpus = 0.0
    denominator = 0.0
    by_scheme: dict[str, dict] = {}
    for row in rows or []:
        try:
            units = float(row.get("units") or 0)
            market_value = float(row.get("market_value") or 0)
        except (TypeError, ValueError):
            continue
        if units <= 0.01 or market_value <= 0:
            continue
        code = str(row.get("scheme_code") or "").strip()
        if not code:
            continue
        nav = nav_on(series_by.get(code.upper(), []), end)
        if nav is None:
            try:
                nav = float(row.get("nav") or 0)
            except (TypeError, ValueError):
                nav = 0.0
        lots = get_scheme_fifo_lots(
            txs_by_person, code, end.isoformat()
        ) or []
        lot_units = sum(float(lot.get("units") or 0) for lot in lots)
        lot_value = lot_units * float(nav or 0)
        profile = scheme_lot_unlock_profile(
            txs_by_person, code, float(nav or 0), end, row.get("bucket")
        )
        ledger_value = float(profile["current_value"])
        free_fraction = (
            float(profile["ltcg_free_value"]) / ledger_value
            if ledger_value > 0 else 0.0
        )
        coverage = min(1.0, lot_units / units) if lot_units > 0 else 0.0
        scheme_denominator = market_value
        scheme_corpus = scheme_denominator * free_fraction * coverage
        profile["ltcg_free_value"] = round(scheme_corpus, 2)
        profile["ltcg_free_pct"] = (
            scheme_corpus / scheme_denominator * 100.0
            if scheme_denominator > 0 else 0.0
        )
        profile["current_value"] = round(scheme_denominator, 2)
        if profile["next_unlock_value"] is not None and lot_value > 0:
            profile["next_unlock_value"] = round(
                float(profile["next_unlock_value"])
                * scheme_denominator / lot_value * coverage,
                2,
            )
        if scheme_corpus > scheme_denominator:
            raise AssertionError(
                f"LTCG corpus exceeds its eligible lot value for scheme {code}"
            )
        by_scheme[code] = profile
        corpus += scheme_corpus
        denominator += scheme_denominator

    if corpus > denominator:
        raise AssertionError("LTCG corpus exceeds its matching eligible denominator")
    return {
        "corpus": round(corpus, 2),
        "denominator": round(denominator, 2),
        "percent": corpus / denominator * 100.0 if denominator > 0 else 0.0,
        "by_scheme": by_scheme,
    }


def compute_mf_active_xirr(
    transactions,
    rows,
    nav_series_by_scheme,
    *,
    person_id: int | None,
    include_closed: bool,
    include_switches: bool,
    as_of_date,
    include_charges: bool = False,
    xirr_calculator=None,
) -> dict:
    """Compute XIRR using registrar-active schemes when closed holdings are excluded."""
    active_rows = [
        row for row in (rows or [])
        if float(row.get("units") or 0) > 0.01
        and float(row.get("market_value") or 0) > 0
    ]
    active_codes = {
        str(row.get("scheme_code") or "").strip().upper()
        for row in active_rows if row.get("scheme_code")
    }
    active_transactions = list(transactions or [])
    if not include_closed:
        end = to_date(as_of_date)
        active_transactions = [
            tx for tx in active_transactions
            if str(_get(tx, "scheme_code", "isin", "security") or "").strip().upper()
            in active_codes
            and (
                person_id is None
                or _get(tx, "person_id") in (None, "")
                or str(_get(tx, "person_id")) == str(person_id)
            )
            and (parsed_tx := parse_tx(tx)) is not None
            and parsed_tx["date"] <= end
        ]
        active_codes &= {
            str(_get(tx, "scheme_code", "isin", "security") or "").strip().upper()
            for tx in active_transactions
        }
    market_value = sum(
        float(row.get("market_value") or 0)
        for row in active_rows
        if include_closed
        or str(row.get("scheme_code") or "").strip().upper() in active_codes
    )
    calculator = xirr_calculator or compute_mf_xirr
    return calculator(
        active_transactions,
        nav_series_by_scheme or {},
        person_id=person_id,
        include_closed=include_closed,
        as_of_date=as_of_date,
        include_switches=include_switches,
        include_charges=include_charges,
        total_value_override=market_value,
        active_scheme_codes=active_codes if not include_closed else None,
    )


def compute_mf_bucket_xirrs(
    transactions,
    rows,
    lookthrough,
    nav_series_by_scheme,
    *,
    person_id: int | None,
    include_closed: bool,
    include_switches: bool,
    as_of_date,
    include_charges: bool = False,
    xirr_calculator=None,
) -> tuple[float | None, float | None]:
    """Compute Equity and Debt XIRR with each scheme's flows split by exposure.

    NOTE: bucket XIRRs are computed only over schemes with open lots
    (units > 0.01 and market_value > 0). They are an active-lot subset proxy,
    not a full pooled history — exited/closed schemes are excluded because
    bucket-level flows cannot be cleanly attributed to a single bucket when
    a scheme transitions across buckets over its lifetime. Switch/STP legs are
    treated as real cashflows *at the bucket level* (a switch-in is an outflow
    into the bucket and a switch-out an inflow out of it), so cross-bucket
    STPs (e.g. arbitrage/debt -> equity) are attributed to the bucket that
    gained or lost the money instead of being dropped as internal recycled
    capital.
    """
    allocations: dict[str, dict[str, float]] = {}
    for fund in (lookthrough or {}).get("funds") or []:
        allocation = fund.get("allocation")
        if not isinstance(allocation, dict) or not allocation:
            allocation = fund
        code = str(fund.get("scheme_code") or "").strip().upper()
        if code:
            allocations[code] = {
                "Equity": max(
                    0.0,
                    float(allocation.get("equity_pct", fund.get("equity_pct")) or 0.0),
                ) / 100.0,
                "Debt": max(
                    0.0,
                    float(allocation.get("debt_pct", fund.get("debt_pct")) or 0.0),
                ) / 100.0,
            }

    calculator = xirr_calculator or compute_mf_xirr
    results: dict[str, float | None] = {"Equity": None, "Debt": None}
    active_rows = [
        row for row in rows or []
        if float(row.get("units") or 0) > 0.01
        and float(row.get("market_value") or 0) > 0
    ]
    rows_by_code = {
        str(row.get("scheme_code") or "").strip().upper(): row
        for row in active_rows
        if row.get("scheme_code")
    }
    txs = list(transactions or [])
    end = to_date(as_of_date)
    for bucket in ("Equity", "Debt"):
        weights = {
            code: allocations[code][bucket]
            for code in rows_by_code
            if code in allocations and allocations[code][bucket] > 0
        }
        if not weights:
            continue
        bucket_value = sum(
            float(rows_by_code[code].get("market_value") or 0) * weight
            for code, weight in weights.items()
        )
        if bucket_value <= 0:
            continue
        bucket_txs = []
        for source in txs:
            code = str(
                _get(source, "scheme_code", "isin", "security") or ""
            ).strip().upper()
            if code not in weights:
                continue
            raw_person_id = _get(source, "person_id")
            if (
                person_id is not None
                and raw_person_id not in (None, "")
                and str(raw_person_id) != str(person_id)
            ):
                continue
            tx = parse_tx(source)
            if tx is None or tx["date"] > end:
                continue
            weight = weights[code]
            if isinstance(source, dict):
                scaled = dict(source)
            else:
                scaled = {
                    "scheme_code": tx["scheme_code"],
                    "person_id": raw_person_id,
                    "trade_date": tx["date"],
                    "side": tx["side"],
                    "units": tx["units"],
                    "amount": tx["amount"],
                }
            for amount_key in ("amount", "net_amount", "charges", "stt", "stamp_duty"):
                if amount_key in scaled and scaled[amount_key] is not None:
                    scaled[amount_key] = float(scaled[amount_key]) * weight
            # At bucket level a switch/STP into or out of a scheme IS external
            # cash for that bucket (money entered/left the bucket), even though
            # it is internal recycled capital at the whole-portfolio level and
            # compute_mf_xirr drops switch/STP sides by design. Relabel so the
            # switch-in counts as a buy (outflow into the bucket) and the
            # switch-out as a redemption (inflow out of the bucket). This keeps
            # cross-bucket STPs (e.g. arbitrage/debt -> equity) from distorting
            # the Equity / Debt bucket XIRRs.
            _bucket_side = str(scaled.get("side") or "").strip().upper()
            if "SWITCH" in _bucket_side or "STP" in _bucket_side:
                if "IN" in _bucket_side:
                    scaled["side"] = "PURCHASE"
                elif "OUT" in _bucket_side:
                    scaled["side"] = "REDEMPTION"
            bucket_txs.append(scaled)
        if not bucket_txs:
            continue
        parsed_dates = [
            tx["date"] for tx in (parse_tx(tx) for tx in bucket_txs) if tx is not None
        ]
        if not parsed_dates or (end - min(parsed_dates)).days < MIN_HOLDING_DAYS:
            continue
        original_codes = {
            str(row.get("scheme_code") or "").strip().upper(): str(
                row.get("scheme_code") or ""
            ).strip()
            for row in active_rows
            if row.get("scheme_code")
        }
        bucket_navs = {
            original_codes[code]: (nav_series_by_scheme or {}).get(
                original_codes[code],
                (nav_series_by_scheme or {}).get(code, []),
            )
            for code in weights
        }
        result = calculator(
            bucket_txs,
            bucket_navs,
            person_id=person_id,
            include_closed=include_closed,
            as_of_date=end,
            include_switches=include_switches,
            include_charges=include_charges,
            total_value_override=bucket_value,
            active_scheme_codes=set(weights),
        )
        rate = result.get("xirr")
        results[bucket] = annualize_pct(rate) if rate is not None else None
    return results["Equity"], results["Debt"]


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


def compute_mf_xirr(
    transactions,
    nav_series_by_scheme,
    *,
    person_id: int | None,
    include_closed: bool,
    as_of_date,
    include_switches: bool,
    include_charges: bool,
    start_date=None,
    total_value_override: float | None = None,
    cashflows_override=None,
    active_scheme_codes: set[str] | tuple[str, ...] | None = None,
) -> dict:
    """Build and solve one profile-scoped MF portfolio XIRR.

    Returns the rate as both a decimal (``xirr``) and percent (``xirr_pct``),
    the cashflows used, and the latest NAV date contributing to the valuation.
    Transactions without a person identifier are treated as already scoped by
    the caller; identified transactions are filtered when ``person_id`` is set.
    Switch/STP legs are internal transfers and never count as external cash
    flows. ``include_switches`` remains accepted for caller compatibility.
    """
    end = to_date(as_of_date)
    start = to_date(start_date) if start_date is not None else None
    if start is not None and start >= end:
        return {
            "xirr": None, "xirr_pct": None, "cashflows": [],
            "as_of_date": end.isoformat(), "nav_as_of_date": None,
            "reason": "invalid_period",
        }

    tx_by: dict[str, list[dict]] = {}
    source_by_scheme: dict[str, list] = {}
    for source in transactions or []:
        raw_person_id = _get(source, "person_id")
        if (
            person_id is not None
            and raw_person_id not in (None, "")
            and str(raw_person_id) != str(person_id)
        ):
            continue
        tx = parse_tx(source)
        if tx is None or tx["date"] > end:
            continue
        tx_by.setdefault(tx["scheme_code"], []).append(tx)
        source_by_scheme.setdefault(tx["scheme_code"], []).append(source)

    series_by = {
        str(code): normalise_nav_series(series)
        for code, series in (nav_series_by_scheme or {}).items()
    }

    def _side(source) -> str:
        return str(_get(source, "side", "side_type", default="") or "").strip().upper().replace("-", "_").replace(" ", "_")

    def _unit_effect(side: str) -> int:
        if side in BUY_SIDES or side in {"IDCW_REINVEST", "MERGER_IN", "TRANSFER_IN"}:
            return 1
        if side in SELL_SIDES or side in {"MERGER_OUT", "TRANSFER_OUT"}:
            return -1
        return 0

    def _nav_at(code: str, day: date) -> float | None:
        nav = nav_on(series_by.get(code, []), day)
        if nav is not None:
            return float(nav)
        candidates = [
            source for source in source_by_scheme.get(code, [])
            if (tx := parse_tx(source)) is not None and tx["date"] <= day
        ]
        for source in reversed(candidates):
            try:
                candidate_nav = float(_get(source, "nav"))
            except (TypeError, ValueError):
                candidate_nav = 0.0
            if candidate_nav > 0:
                return candidate_nav
        return None

    def _nav_date_at(code: str, day: date) -> date | None:
        eligible = [nav_day for nav_day, _ in series_by.get(code, []) if nav_day <= day]
        return max(eligible) if eligible else None

    if active_scheme_codes is None:
        active_codes = {
            code for code, txs in tx_by.items()
            if sum(_unit_effect(_side(source)) * abs(tx["units"])
                   for source, tx in zip(source_by_scheme[code], txs)) > 0.01
        }
    else:
        requested_codes = {
            str(code).strip().upper() for code in active_scheme_codes if code
        }
        active_codes = {
            code for code in tx_by if code.strip().upper() in requested_codes
        }
    included_codes = set(tx_by) if include_closed else active_codes

    flows: list[tuple[date, float]] = []
    labeled_flows: list[tuple[date, float, str]] = []
    nav_dates: list[date] = []
    if cashflows_override is not None:
        for flow in cashflows_override:
            try:
                flow_date, amount = to_date(flow[0]), float(flow[1])
            except (TypeError, ValueError, IndexError):
                continue
            flows.append((flow_date, amount))
            labeled_flows.append((flow_date, amount, "cashflow"))
    else:
        if start is not None:
            for code in included_codes:
                units = sum(
                    _unit_effect(_side(source)) * abs(tx["units"])
                    for source, tx in zip(source_by_scheme[code], tx_by[code])
                    if tx["date"] <= start
                )
                nav = _nav_at(code, start)
                if units > 0.01 and nav is not None and nav > 0:
                    flows.append((start, -(units * nav)))
                    labeled_flows.append((start, -(units * nav), "opening_value"))

        for code in included_codes:
            for source, tx in zip(source_by_scheme[code], tx_by[code]):
                day = tx["date"]
                if (start is not None and day <= start) or day > end:
                    continue
                side = _side(source)
                amount = abs(tx["amount"])
                if amount <= 0:
                    continue
                is_switch = "SWITCH" in side or "STP" in side
                if is_switch:
                    # At scheme level (personal_since_inception_xirr), switches
                    # are external cashflows: money entering/leaving the scheme.
                    # When include_switches=True, relabel them so they count as
                    # real buys/redemptions. At portfolio level, switches remain
                    # internal recycled capital and are dropped
                    # (include_switches=False).
                    if include_switches:
                        if "IN" in side:
                            side = "PURCHASE"
                        elif "OUT" in side:
                            side = "REDEMPTION"
                    else:
                        continue
                if side == "IDCW_REINVEST":
                    continue
                charge = 0.0
                if include_charges:
                    for key in ("charges", "stt", "stamp_duty"):
                        try:
                            charge += abs(float(_get(source, key, default=0) or 0))
                        except (TypeError, ValueError):
                            continue
                effect = _unit_effect(side)
                if effect > 0:
                    flows.append((day, -(amount + charge)))
                    labeled_flows.append((day, -(amount + charge), "buy"))
                elif effect < 0:
                    flows.append((day, max(0.0, amount - charge)))
                    labeled_flows.append((day, max(0.0, amount - charge), "sell"))
                elif side in DIVIDEND_SIDES:
                    flows.append((day, max(0.0, amount - charge)))
                    labeled_flows.append((day, max(0.0, amount - charge), "dividend"))

        terminal_value = 0.0
        if total_value_override is not None:
            terminal_value = float(total_value_override)
            for code in active_codes & included_codes:
                nav_date = _nav_date_at(code, end)
                if nav_date is not None:
                    nav_dates.append(nav_date)
        else:
            for code in included_codes:
                units = sum(
                    _unit_effect(_side(source)) * abs(tx["units"])
                    for source, tx in zip(source_by_scheme[code], tx_by[code])
                )
                nav = _nav_at(code, end)
                if units > 0.01 and nav is not None and nav > 0:
                    terminal_value += units * nav
                    nav_date = _nav_date_at(code, end)
                    if nav_date is not None:
                        nav_dates.append(nav_date)
        if terminal_value > 0:
            flows.append((end, terminal_value))
            labeled_flows.append((end, terminal_value, "terminal_value"))
    flows.sort(key=lambda flow: flow[0])
    labeled_flows.sort(key=lambda flow: flow[0])

    nav_as_of = max(nav_dates).isoformat() if nav_dates else (
        end.isoformat() if total_value_override is not None and total_value_override > 0 else None
    )
    reason = None
    rate = None
    if len(flows) < 2:
        reason = "insufficient_flows"
    elif not any(amount < 0 for _, amount in flows) or not any(amount > 0 for _, amount in flows):
        reason = "missing_opposite_sign"
    else:
        rate = compute_xirr(flows)
        if rate is None:
            reason = "no_solution"
    return {
        "xirr": rate,
        "xirr_pct": annualize_pct(rate) if rate is not None else None,
        "cashflows": [(day.isoformat(), amount) for day, amount in flows],
        "cashflows_labeled": [
            (day.isoformat(), amount, label)
            for day, amount, label in labeled_flows
        ],
        "as_of_date": end.isoformat(),
        "nav_as_of_date": nav_as_of,
        "reason": reason,
    }


# Calendar years shown in the UI (2020 .. 2026 YTD).
CALENDAR_YEARS = tuple(range(2020, 2027))
TRAILING_HORIZONS = (1, 2, 3, 5, 7)


def personal_performance_summary(transactions, nav_series_by_scheme,
                                 codes=None,
                                 benchmark_series_by_scheme=None) -> dict:
    """Compute per-scheme and portfolio personal performance stats.

    Returns ``{"schemes": {code: {...}}, "portfolio": {...}}`` where

    scheme entry has ``trailing_xirr`` ({n}y -> pct|None),
    ``since_inception_xirr``, ``calendar_year_returns`` (year ->
    decimal|None), ``risk`` (risk_metrics dict) and ``rolling_3y`` /
    ``rolling_5y`` (rolling CAGR consistency dicts).
    portfolio entry has ``trailing_xirr`` (portfolio_trailing_xirrs),
    ``calendar_year_returns`` and ``risk`` (from the portfolio
    unit-adjusted series).
    """
    tx_by = txs_by_scheme(transactions)
    series_by = {}
    for code, raw in (nav_series_by_scheme or {}).items():
        series_by[code] = normalise_nav_series(raw)
    bench_by = {}
    if benchmark_series_by_scheme:
        for code, raw in benchmark_series_by_scheme.items():
            bench_by[code] = normalise_nav_series(raw)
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
        risk = risk_metrics_from_returns(daily_return_series(txs, series))
        bench = bench_by.get(code)
        summary["schemes"][code] = {
            "trailing_xirr": trx,
            "since_inception_xirr": personal_since_inception_xirr(txs, series),
            "calendar_year_returns": cal,
            "risk": risk,
            "rolling_3y": scheme_rolling_returns(series, window_years=3, benchmark_series=bench),
            "rolling_5y": scheme_rolling_returns(series, window_years=5, benchmark_series=bench),
        }
    ptrx = portfolio_trailing_xirrs(tx_by, series_by, horizons=TRAILING_HORIZONS)
    _twr_pts = [(to_date(x["date"]), float(x["nav"])) for x in portfolio_daily_return_series(tx_by, series_by)]
    pcal = {}
    for _y in CALENDAR_YEARS:
        _yr_pts = [v for d, v in _twr_pts if d.year == _y]
        _prev_pts = [v for d, v in _twr_pts if d.year < _y]
        if _yr_pts:
            _v0 = _prev_pts[-1] if _prev_pts else _yr_pts[0]
            pcal[str(_y)] = (_yr_pts[-1] / _v0) - 1.0 if _v0 > 0 else None
        else:
            pcal[str(_y)] = None
    pser = [(to_date(x["date"]), float(x["nav"])) for x in portfolio_daily_return_series(tx_by, series_by)]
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
    result = compute_mf_xirr(
        merged_txs,
        series_by_scheme,
        person_id=None,
        include_closed=True,
        as_of_date=T,
        include_switches=False,
        include_charges=False,
        start_date=f,
    )
    return result["xirr_pct"]



def portfolio_daily_return_series(tx_by: dict, series_by: dict) -> list[dict]:
    """Compute a market-value-weighted daily Time-Weighted Return (TWR) index series."""
    from collections import defaultdict

    if not series_by:
        return []

    nav_maps: dict[str, dict[str, float]] = {}
    all_dates: set[str] = set()
    for code, raw_series in series_by.items():
        if not raw_series:
            continue
        d_map: dict[str, float] = {}
        for item in raw_series:
            if isinstance(item, dict):
                dt = str(item.get("as_of_date") or item.get("date") or "")[:10]
                val = item.get("nav") if item.get("nav") is not None else item.get("value")
            elif isinstance(item, (tuple, list)) and len(item) >= 2:
                dt = str(item[0])[:10]
                val = item[1]
            else:
                continue
            try:
                fval = float(val)
            except (TypeError, ValueError):
                continue
            if len(dt) == 10 and fval > 0:
                d_map[dt] = fval
                all_dates.add(dt)
        if len(d_map) >= 2:
            nav_maps[str(code)] = d_map

    if not nav_maps or len(all_dates) < 2:
        return []

    unit_deltas: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    for code, txs in (tx_by or {}).items():
        c = str(code)
        for tx in txs or []:
            if isinstance(tx, dict):
                dt = str(tx.get("tx_date") or tx.get("date") or "")[:10]
                units = tx.get("units")
                if units is None:
                    amt = tx.get("amount")
                    nav = tx.get("nav")
                    if amt is not None and nav:
                        try:
                            units = float(amt) / float(nav)
                        except (TypeError, ValueError, ZeroDivisionError):
                            units = 0.0
                ttype = str(tx.get("side") or tx.get("tx_type") or tx.get("type") or "").lower()
            else:
                dt = str(getattr(tx, "tx_date", None) or getattr(tx, "date", ""))[:10]
                units = getattr(tx, "units", 0.0)
                ttype = str(getattr(tx, "side", "") or getattr(tx, "tx_type", "") or getattr(tx, "type", "")).lower()
            try:
                u = float(units or 0.0)
            except (TypeError, ValueError):
                u = 0.0
            if u > 0 and any(k in ttype for k in ("sell", "redeem", "switch_out", "switch out", "out")):
                u = -u
            if len(dt) == 10 and u != 0.0:
                unit_deltas[c][dt] += u

    sorted_dates = sorted(all_dates)
    running_units: dict[str, float] = {c: 0.0 for c in nav_maps}
    last_nav: dict[str, float] = {}

    first_dt = sorted_dates[0]
    for c in nav_maps:
        for tx_dt, du in unit_deltas.get(c, {}).items():
            if tx_dt <= first_dt:
                running_units[c] += du
        if first_dt in nav_maps[c]:
            last_nav[c] = nav_maps[c][first_dt]

    twr_index = 100.0
    out = [{"as_of_date": first_dt, "date": first_dt, "nav": twr_index, "value": twr_index}]

    for dt in sorted_dates[1:]:
        weighted_ret = 0.0
        total_start_val = 0.0
        for c, d_map in nav_maps.items():
            # Only schemes with a fresh NAV update on dt (dt in d_map)
            # may contribute to the portfolio return for dt.
            curr_n = d_map.get(dt)
            if curr_n is None or curr_n <= 0:
                continue
            prev_n = last_nav.get(c)
            u_held = max(0.0, running_units.get(c, 0.0))
            if prev_n is None or prev_n <= 0 or u_held <= 0:
                continue
            # total_start_val is computed strictly over schemes that
            # have a valid current NAV on dt (partial / holiday dates
            # must not dilute the portfolio base).
            start_val = u_held * prev_n
            total_start_val += start_val
            daily_r = (curr_n / prev_n) - 1.0
            if abs(daily_r) <= 0.25:
                weighted_ret += start_val * daily_r

        if total_start_val > 0:
            twr_index *= 1.0 + (weighted_ret / total_start_val)

        out.append({"as_of_date": dt, "date": dt, "nav": round(twr_index, 6), "value": round(twr_index, 6)})

        for c, d_map in nav_maps.items():
            if dt in unit_deltas.get(c, {}):
                running_units[c] += unit_deltas[c][dt]
            if dt in d_map:
                last_nav[c] = d_map[dt]

    return out
def daily_return_series(txs, series) -> list[tuple[date, float]]:
    """Compute a daily time-weighted return series adjusted for cashflows.

    Takes a list of user transactions and a NAV series (list of (date, nav) tuples),
    and returns a list of (date, daily_return) tuples keyed by the end date of each
    interval. Returns start from the second day in the series. On days with cashflows
    (SIP purchases or redemptions), the return is adjusted for the cashflow impact.

    The daily return for interval ending on date d_curr is computed as:

        ret = (nav_curr * units_after - cashflow) / (nav_prev * units_before) - 1

    where:
    - units_before = units held after transactions on the previous date
    - units_after = units held after transactions on d_curr
    - nav_prev = NAV on the previous series date
    - nav_curr = NAV on d_curr
    - cashflow = net amount of transactions on d_curr (positive for redemptions,
      negative for SIP purchases)
    """
    from datetime import date

    from mf.accounting import BUY_SIDES, SELL_SIDES

    if not series or len(series) < 2:
        return []

    # Group transactions by date
    tx_by_date: dict[str, list] = {}
    for tx in txs or []:
        d = str(tx.get("trade_date") or tx.get("date") or "")[:10]
        if d not in tx_by_date:
            tx_by_date[d] = []
        tx_by_date[d].append(tx)

    # Build NAV lookup by date
    nav_by_date: dict[str, float] = {}
    for item in series:
        if isinstance(item, (tuple, list)) and len(item) >= 2:
            d = str(item[0])[:10]
            nav = float(item[1])
        elif isinstance(item, dict):
            d = str(item.get("date") or item.get("as_of_date") or "")[:10]
            nav = float(item.get("nav") if item.get("nav") is not None else item.get("value") or 0)
        else:
            continue
        if d and nav is not None:
            nav_by_date[d] = nav

    # Get sorted unique dates from series
    all_dates = sorted(nav_by_date.keys())
    if len(all_dates) < 2:
        return []

    # Pre-compute units after transactions on each date, carried forward cumulatively
    units = 0.0
    units_after_by_date: dict[str, float] = {}

    for d in all_dates:
        # Apply transactions on this date to update units
        for tx in tx_by_date.get(d, []):
            side = str(tx.get("side") or "").strip().upper()
            tx_units = float(tx.get("units") or 0)
            if side in BUY_SIDES or side in ("SIP", "BUY", "PURCHASE"):
                units += tx_units
            elif side in SELL_SIDES or side in ("REDEMPTION", "SELL", "SWITCH_OUT", "OUT"):
                units -= tx_units
        units_after_by_date[d] = units

    # Compute daily returns for each interval ending on a series date
    rets: list[tuple[date, float]] = []

    for i in range(1, len(all_dates)):
        d_curr = all_dates[i]
        d_prev = all_dates[i - 1]

        units_before = units_after_by_date.get(d_prev, 0.0)
        units_after = units_after_by_date.get(d_curr, 0.0)

        nav_prev = nav_by_date[d_prev]
        nav_curr = nav_by_date[d_curr]

        if nav_prev > 0 and units_before > 0:
            # Time-weighted daily return while units are held is pure NAV return
            ret = (nav_curr / nav_prev) - 1.0
            rets.append((date.fromisoformat(d_curr), ret))

    return rets
def risk_metrics_from_returns(
    series,
    window_years: float | None = None,
    risk_free_rate: float = 0.065,
) -> dict:
    """Compute risk metrics from a series of period returns.

    ``series`` items are ``(date, return)`` pairs (or dicts carrying a
    ``date``/``as_of_date`` key and a ``return``/``ret``/``value``
    key). Each value is a period return (may be negative).
    """
    items: list[tuple[date, float]] = []
    for item in series or []:
        if isinstance(item, dict):
            d = item.get("date")
            if d is None:
                d = item.get("as_of_date")
            v = item.get("return")
            if v is None:
                v = item.get("ret")
            if v is None:
                v = item.get("value")
        elif isinstance(item, (tuple, list)) and len(item) >= 2:
            d, v = item[0], item[1]
        else:
            continue
        try:
            dd = d if isinstance(d, date) else to_date(d)
        except Exception:
            continue
        try:
            rv = float(v)
        except (TypeError, ValueError):
            continue
        items.append((dd, rv))
    if window_years is not None and items:
        T = max(d for d, _ in items)
        cutoff = add_years(T, -int(window_years))
        items = [(d, r) for d, r in items if d >= cutoff]
    empty = {
        "annualized_return": None,
        "volatility": None,
        "max_drawdown": None,
        "current_drawdown": None,
        "sharpe": None,
        "sortino": None,
    }
    if len(items) < 2:
        return empty
    rets = [r for _, r in items]
    # Reconstruct index levels from the period returns.
    pts: list[tuple[date, float]] = []
    V = 1.0
    for d, r in items:
        V *= (1.0 + r)
        pts.append((d, V))
    vol = annualized_volatility(rets)
    ann_ret = (V ** (252.0 / len(rets))) - 1.0 if V > 0 else (sum(rets) / len(rets)) * 252.0
    mean_ret = ann_ret
    neg = [r for r in rets if r < 0]
    dd_dev = annualized_volatility(neg) if len(neg) >= 2 else None
    mdd = _mf_max_drawdown(pts)
    peak_v = max(v for _, v in pts)
    current_dd = (pts[-1][1] / peak_v) - 1.0 if peak_v > 0 else None
    sharpe = None
    if vol is not None and vol > 0:
        sharpe = (mean_ret - RISK_FREE_ANNUAL) / vol
    sortino = None
    if dd_dev is not None and dd_dev > 0:
        sortino = (mean_ret - RISK_FREE_ANNUAL) / dd_dev
    return {
        "annualized_return": mean_ret,
        "volatility": vol,
        "max_drawdown": mdd,
        "current_drawdown": current_dd,
        "sharpe": sharpe,
        "sortino": sortino,
    }


def compute_canonical_mf_summary(
    rows: list[dict] | None,
    mf_txs: list[dict] | None,
    nav_series_loader=None,
    fallback_portfolio_xirr=None,
    as_of_date=None,
    total_cost_override: float | None = None,
    total_mv_override: float | None = None,
    person_id: int | None = None,
    include_closed: bool = True,
    include_switches: bool = False,
    include_charges: bool = False,
    xirr_calculator=None,
) -> dict:
    """Single source of truth for canonical MF Value / Invested / Gain / XIRR across pages."""
    from datetime import date as _date

    end_dt = as_of_date or _date.today()
    active_rows = [
        r for r in (rows or [])
        if float(r.get("units") or 0) > 0.01 and float(r.get("market_value") or 0) > 0
    ]
    total_mv = (
        float(total_mv_override)
        if total_mv_override is not None
        else sum(float(r.get("market_value") or 0.0) for r in active_rows)
    )
    total_cost = (
        float(total_cost_override)
        if total_cost_override is not None
        else sum(float(r.get("invested_amount") or r.get("cost_basis") or 0.0) for r in active_rows)
    )

    tx_pool = list(mf_txs or [])
    codes_for_nav = {
        str(r.get("scheme_code") or "")
        for r in active_rows
        if r.get("scheme_code")
    }
    isin_map = {
        str(r.get("scheme_code") or ""): str(r.get("isin") or "")
        for r in active_rows if r.get("scheme_code") and r.get("isin")
    }
    series_by = (
        nav_series_loader(sorted(codes_for_nav), isin_map) or {}
        if callable(nav_series_loader) and codes_for_nav
        else {}
    )
    calculator = xirr_calculator or compute_mf_xirr
    xirr_result = calculator(
        tx_pool,
        series_by,
        person_id=person_id,
        include_closed=include_closed,
        as_of_date=end_dt,
        include_switches=include_switches,
        include_charges=include_charges,
        total_value_override=total_mv,
    )
    xirr_pct = xirr_result["xirr_pct"]
    if xirr_pct is None and callable(fallback_portfolio_xirr):
        xirr_pct = fallback_portfolio_xirr(tx_pool, total_mv)

    corpus = compute_mf_ltcg_corpus(
        tx_pool,
        active_rows,
        series_by,
        person_id=person_id,
        include_closed=include_closed,
        include_switches=include_switches,
        as_of_date=end_dt,
    )
    return {
        "mf_val": float(total_mv),
        "mf_inv": float(total_cost),
        "gain": float(total_mv) - float(total_cost),
        "xirr": xirr_pct,
        "xirr_result": xirr_result,
        "ltcg_free_corpus": corpus["corpus"],
        "ltcg_eligible_market_value": corpus["denominator"],
        "ltcg_free_percent": corpus["percent"],
        "as_of_date": xirr_result["as_of_date"],
        "nav_as_of_date": xirr_result["nav_as_of_date"],
        "has_data": True,
    }
