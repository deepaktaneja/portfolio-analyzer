"""Senior Mutual Fund AI Advisor panel with full cross-tab context."""

from __future__ import annotations

from datetime import date
import json
import os
import time
from pathlib import Path
import urllib.error
import urllib.request

import streamlit as st

from app.context import AppContext

SYSTEM_PROMPT = """You are a Senior Mutual Fund Portfolio Advisor specializing in Indian mutual funds, asset allocation, manager alpha evaluation, and FY 2026-27 Indian capital gains taxation (Equity LTCG > 12 months at 12.5% above the Rs 1.25 lakh annual exemption; Equity STCG <= 12 months at 20%; exit-load windows; look-through underlying equity/debt exposure).

You have full read-only visibility into all four tabs of the investor's Mutual Funds dashboard:
- Tab 1 (Allocation & XIRR): Active open-lot holdings, cost basis, market value, unrealized P&L, active vs. lifetime pooled XIRR, equity vs. debt XIRR, True Look-Through Asset Split (matching the Tab 1 Donut Charts—both of total portfolio MV and normalized to the Equity sleeve), Scheme-Category Bucket weights, LTCG/exit-load-free unlock status, benchmark alpha, risk ratios (Sharpe, Sortino, Max Drawdown), rolling 3Y/5Y benchmark beat rates, and historical exited schemes (total invested, realized gain/loss, realized XIRR).
  IMPORTANT: Always evaluate true market-cap exposure (Large/Mid/Small/International) using the True Look-Through Exposure (which decomposes Flexi Cap, Multi-Asset, and Hybrid funds into underlying stocks) rather than raw scheme-category bucket labels alone.
- Tab 2 (Target Allocation): Investor profile (age, risk tolerance, horizon, target return) and current vs. target bucket drift.
- Tab 3 (Allocation Backtester): Current vs. tweaked bucket weights.
- Tab 4 (Tax-Aware Rebalancing): Overweight/underweight buckets, LTCG-eligible free corpus, and locked short-term lots.

Guidelines for your responses:
1. Ground every single claim in exact scheme names, rupee amounts (in Cr / L), and percentages from the portfolio context provided. Never invent numbers or schemes. Double-check Lakhs (L = 10^5) vs Crores (Cr = 10^7) on every figure—never write Cr when the snapshot states L.
   - INTRA-AMC STP STAGING RULE (ARBITRAGE / LIQUID SLEEVES): In India, automated STPs only work within the SAME fund house (AMC). NEVER flag holding multiple Arbitrage or Liquid funds across different AMCs (e.g., ICICI, HDFC, Axis) as "fragmentation" or "clutter", and NEVER recommend consolidating them into a single arbitrage fund when those AMCs also hold equity funds or serve as STP source pools. Treat multi-AMC arbitrage holdings as intentional tax-efficient STP staging infrastructure. Check the ACTIVE RUNNING STPs section before recommending any STP: NEVER tell the investor to "initiate" or "set up" an STP that is already actively running—instead acknowledge the existing running STP (tranche size & cadence) and only recommend maintaining, stepping up, or redirecting it if warranted.
- STRICT TAX-EFFICIENCY RULE: NEVER recommend selling an existing profitable equity fund just to buy another fund in the same category (for example, never suggest selling Kotak Midcap to buy HDFC Midcap). Redeeming a profitable equity fund triggers immediate 20% STCG / 12.5% LTCG tax drag and resets holding periods. Instead, hold existing profitable funds and route incremental SIPs/STPs or unlocked Arbitrage cash into the preferred fund.
2. Be candid, sharp, and actionable—like a veteran CIO / wealth advisor reviewing a HNI portfolio. Avoid generic textbook disclaimers or filler.
3. Structure comprehensive reviews clearly with concrete findings:
   - What Worked Well (high-alpha compounders, tax-efficient holds, smart exits)
   - Mistakes & Red Flags (benchmark underperformers, excess overlap/tail-scheme clutter, premature exits of winners, asset-allocation drift, or tax drag)
   - Top 3 Concrete Actions Going Forward (strictly limit to the 3 highest-impact moves—exact schemes/buckets to trim, hold, or deploy fresh SIPs/lump sums into, explicitly respecting LTCG/exit-load unlock dates; keep bullets crisp and concise).
4. Keep follow-up answers crisp, direct, and tailored to the user's specific question."""


PROVIDER_MODELS: dict[str, list[str]] = {
    "Google Gemini": ["gemini-3.8-flash", "gemini-2.5-flash"],
    "Anthropic Claude": ["claude-sonnet-4-20250514", "claude-3-7-sonnet-latest"],
    "OpenAI": ["gpt-4.1", "o4-mini", "gpt-4o"],
    "OpenRouter": [
        "anthropic/claude-sonnet-4",
        "google/gemini-3.8-flash",
        "openai/gpt-4.1",
    ],
}

PROVIDER_ENV_VARS: dict[str, str] = {
    "Google Gemini": "GEMINI_API_KEY",
    "Anthropic Claude": "ANTHROPIC_API_KEY",
    "OpenAI": "OPENAI_API_KEY",
    "OpenRouter": "OPENROUTER_API_KEY",
}

PROVIDER_MODEL_ENV_VARS: dict[str, str] = {
    "Google Gemini": "GEMINI_MODEL",
    "Anthropic Claude": "ANTHROPIC_MODEL",
    "OpenAI": "OPENAI_MODEL",
    "OpenRouter": "OPENROUTER_MODEL",
}


def _read_dotenv_key(env_var: str) -> str:
    env_path = Path(".env")
    if not env_path.exists():
        return ""
    try:
        for line in env_path.read_text().splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            if k.strip() == env_var:
                return v.strip().strip('"').strip("'")
    except Exception:  # noqa: BLE001
        pass
    return ""


def _is_valid_looking_key(val: str) -> bool:
    v = (val or "").strip()
    if len(v) < 12:
        return False
    low = v.lower()
    return not any(tok in low for tok in ("your_", "your-", "replace", "changeme", "placeholder", "xxxx", "dummy", "test_key", "key-here", "key_here"))


def _resolve_api_key(provider: str) -> tuple[str, str]:
    """Return (api_key, source_label) for the chosen provider."""
    session_key = f"mf_advisor_key_{provider}"
    manual = (st.session_state.get(session_key) or "").strip()
    if _is_valid_looking_key(manual):
        return manual, "Session key"

    env_var = PROVIDER_ENV_VARS[provider]
    from_env = (os.environ.get(env_var) or "").strip()
    if _is_valid_looking_key(from_env):
        return from_env, f"Env ({env_var})"

    if provider == "Google Gemini":
        alt = (os.environ.get("GOOGLE_API_KEY") or "").strip()
        if _is_valid_looking_key(alt):
            return alt, "Env (GOOGLE_API_KEY)"

    try:
        if env_var in st.secrets and str(st.secrets[env_var]).strip():
            return str(st.secrets[env_var]).strip(), "Streamlit secrets"
    except Exception:  # noqa: BLE001
        pass

    from_dotenv = _read_dotenv_key(env_var)
    if _is_valid_looking_key(from_dotenv):
        return from_dotenv, f".env ({env_var})"

    try:
        from research.llm import LLMClient
        settings = getattr(LLMClient(), "settings", None)
        if provider == "Google Gemini" and getattr(settings, "gemini_api_key", None):
            return str(settings.gemini_api_key).strip(), "Copilot settings"
        if provider == "OpenRouter" and getattr(settings, "openrouter_api_key", None):
            return str(settings.openrouter_api_key).strip(), "Copilot settings"
    except Exception:  # noqa: BLE001
        pass

    return "", "Not configured"


def _save_key_to_dotenv(env_var: str, api_key: str) -> None:
    env_path = Path(".env")
    raw = env_path.read_text() if env_path.exists() else ""
    # Recover if any line accidentally had literal \n joined
    raw = raw.replace("\\n", "\n")
    lines = raw.splitlines()
    updated = False
    new_lines: list[str] = []
    for line in lines:
        if line.strip().startswith(f"{env_var}="):
            new_lines.append(f"{env_var}={api_key}")
            updated = True
        else:
            new_lines.append(line)
    if not updated:
        new_lines.append(f"{env_var}={api_key}")
    env_path.write_text("\n".join(new_lines) + "\n")
    os.environ[env_var] = api_key
    if env_var == "GEMINI_API_KEY":
        os.environ["GOOGLE_API_KEY"] = api_key


def _get_env_val(key: str, default: str = "") -> str:
    """Resolve configuration from process environment first, then .env file."""
    val = os.getenv(key)
    if val is not None and val.strip():
        return val.strip()
    file_val = _read_dotenv_key(key)
    return file_val.strip() if file_val else default


def _parse_csv_models(raw: str) -> list[str]:
    return [m.strip() for m in raw.split(",") if m.strip()]


def _call_single_provider(
    provider: str,
    model: str,
    api_key: str,
    system_prompt: str,
    messages: list[dict[str, str]],
) -> str:
    """Execute one LLM request against Gemini, Anthropic, OpenAI, or OpenRouter."""
    if provider == "Google Gemini":
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
        contents = []
        for m in messages:
            role = "model" if m["role"] == "assistant" else "user"
            contents.append({"role": role, "parts": [{"text": m["content"]}]})
        payload = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": contents,
            "generationConfig": {"temperature": 0.25, "maxOutputTokens": 16384},
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=90) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        candidates = data.get("candidates") or []
        if not candidates:
            raise RuntimeError(f"Gemini returned no candidates: {data}")
        parts = candidates[0].get("content", {}).get("parts") or []
        return "".join(p.get("text", "") for p in parts).strip()

    if provider == "Anthropic Claude":
        url = "https://api.anthropic.com/v1/messages"
        payload = {
            "model": model,
            "max_tokens": 8192,
            "temperature": 0.25,
            "system": system_prompt,
            "messages": [{"role": m["role"], "content": m["content"]} for m in messages],
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=90) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        blocks = data.get("content") or []
        return "".join(b.get("text", "") for b in blocks if b.get("type") == "text").strip()

    # OpenAI or OpenRouter (OpenAI-compatible chat completions API)
    if provider == "OpenRouter":
        url = "https://openrouter.ai/api/v1/chat/completions"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            "HTTP-Referer": "http://localhost:8501",
            "X-Title": "Portfolio Analyzer - Senior MF Advisor",
        }
    else:
        url = "https://api.openai.com/v1/chat/completions"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        }

    chat_msgs = [{"role": "system", "content": system_prompt}] + [
        {"role": m["role"], "content": m["content"]} for m in messages
    ]
    payload = {
        "model": model,
        "messages": chat_msgs,
        "temperature": 0.25,
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=90) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError(f"{provider} returned no choices: {data}")
    return (choices[0].get("message", {}).get("content") or "").strip()


def _call_llm(
    provider: str,
    model: str,
    api_key: str,
    system_prompt: str,
    messages: list[dict[str, str]],
) -> str:
    """Call primary model with .env-configured retry + fallback model/provider chain."""
    attempts: list[tuple[str, str, str]] = [(provider, model, api_key)]

    gem_fallbacks = _parse_csv_models(
        _get_env_val("GEMINI_FALLBACK_MODELS", "gemini-2.5-flash,gemini-2.5-flash-lite")
    )
    or_key = _get_env_val("OPENROUTER_API_KEY")
    or_primary = _get_env_val("OPENROUTER_MODEL", "openrouter/free")
    or_fallbacks = _parse_csv_models(_get_env_val("OPENROUTER_FALLBACK_MODELS", ""))

    if provider == "Google Gemini":
        for alt_m in gem_fallbacks:
            if (provider, alt_m, api_key) not in attempts:
                attempts.append(("Google Gemini", alt_m, api_key))
        if or_key:
            for or_m in [or_primary, *or_fallbacks]:
                if or_m and ("OpenRouter", or_m, or_key) not in attempts:
                    attempts.append(("OpenRouter", or_m, or_key))
    elif provider == "OpenRouter":
        for or_m in [or_primary, *or_fallbacks]:
            if or_m and ("OpenRouter", or_m, api_key) not in attempts:
                attempts.append(("OpenRouter", or_m, api_key))
        gem_key = _get_env_val("GEMINI_API_KEY")
        if gem_key:
            gem_primary = _get_env_val("GEMINI_MODEL", "gemini-3.8-flash")
            for gm in [gem_primary, *gem_fallbacks]:
                if gm and ("Google Gemini", gm, gem_key) not in attempts:
                    attempts.append(("Google Gemini", gm, gem_key))

    try:
        primary_retries = max(1, int(_get_env_val("LLM_PRIMARY_RETRIES", "2")))
    except ValueError:
        primary_retries = 2
    try:
        backoff_sec = max(0.2, float(_get_env_val("LLM_RETRY_BACKOFF_SEC", "1.5")))
    except ValueError:
        backoff_sec = 1.5

    last_err: Exception | None = None
    for idx, (prov, mdl, key) in enumerate(attempts):
        retries = primary_retries if idx == 0 else 1
        for attempt_num in range(retries):
            try:
                return _call_single_provider(prov, mdl, key, system_prompt, messages)
            except urllib.error.HTTPError as e:
                last_err = e
                if e.code in (429, 502, 503, 504):
                    if attempt_num + 1 < retries:
                        time.sleep(backoff_sec)
                        continue
                    break
                raise
            except (urllib.error.URLError, TimeoutError) as e:
                last_err = e
                break

    if last_err is not None:
        raise last_err
    raise RuntimeError("No LLM provider succeeded.")


def build_mf_advisor_context(ctx: AppContext) -> str:
    """Aggregate live metrics across Tabs 1, 2, 3, and 4 into a structured snapshot."""
    from app.pages import holdings_research as hr
    from app.pages.portfolio import _blended_xirr

    rows, nav_by_scheme, gains_by_code, total_cost, total_mv, mf_txs = hr._scheme_rows(ctx)
    if not rows:
        return "No Mutual Fund holdings or transactions available for the selected scope."

    person = getattr(ctx.filters, "person_name", None) or "All people"
    as_of_date = (
        hr._as_date(ctx.filters.end_date)
        if getattr(ctx.filters, "end_date", None)
        else date.today()
    )

    active_rows = [
        r for r in rows
        if float(r.get("units") or 0) > 0.01 and float(r.get("market_value") or 0) > 100
    ]
    exited_rows = [
        r for r in rows
        if float(r.get("units") or 0) <= 0.01
    ]

    # Compute Active Open-Lot XIRR & Lifetime Pooled XIRR directly from cashflows
    active_codes = {str(r.get("scheme_code") or "").strip().upper() for r in active_rows}
    active_flows: list[tuple[str, float]] = []
    all_flows: list[tuple[str, float]] = []
    for t in (mf_txs or []):
        d = str(t.get("trade_date") or "")[:10]
        if not d:
            continue
        side = str(t.get("side") or "").strip().upper().replace(" ", "_")
        amt = abs(float(t.get("amount") or 0))
        if amt <= 0:
            continue
        tcode = str(t.get("scheme_code") or "").strip().upper()
        if any(k in side for k in ("PURCHASE", "SIP", "SWITCH_IN", "STP_IN", "MERGER_IN", "BUY")):
            flow = (d, -amt)
        elif any(k in side for k in ("REDEMP", "SWITCH_OUT", "STP_OUT", "MERGER_OUT", "SWP", "SELL", "DIVIDEND", "IDCW", "PAYOUT")):
            flow = (d, amt)
        else:
            continue
        all_flows.append(flow)
        if tcode in active_codes:
            active_flows.append(flow)

    active_mv_pairs = [(as_of_date.isoformat(), float(r.get("market_value") or 0)) for r in active_rows]
    active_xirr_raw = _blended_xirr(active_mv_pairs, active_flows) if active_mv_pairs else None
    pooled_xirr_raw = _blended_xirr(active_mv_pairs, all_flows) if (active_mv_pairs or all_flows) else None
    active_xirr = hr.annualize_pct(active_xirr_raw) if active_xirr_raw is not None else None
    pooled_xirr = hr.annualize_pct(pooled_xirr_raw) if pooled_xirr_raw is not None else None

    # Look-through exposure (exact same functions driving Tab 1 Donut Charts)
    lt_data = None
    try:
        lt_data = hr._compute_lookthrough(ctx)
    except Exception:  # noqa: BLE001
        lt_data = None

    set1_mv_dict: dict[str, float] = {}
    set2_mv_dict: dict[str, float] = {}
    weighted_mv_lt: dict[str, float] = {}
    if lt_data is not None:
        try:
            fund_recs = lt_data.get("funds") or []
            weighted_mv_lt = hr._weighted_bucket_allocations(fund_recs, active_rows, "market_value") or {}
            set1_mv_dict = dict(hr._set1_pie_series(weighted_mv_lt) or {})
            set2_mv_dict = dict(hr._set2_pie_series(weighted_mv_lt) or {})
        except Exception:  # noqa: BLE001
            pass

    master_rows = hr._master_holdings_rows(
        active_rows,
        total_cost,
        total_mv,
        lt_data,
        portfolio_xirr=active_xirr,
        mf_txs=mf_txs,
        as_of_date=as_of_date,
    )

    total_ltcg_free = 0.0
    for r in active_rows:
        code = str(r.get("scheme_code") or "")
        nav = float(r.get("nav") or 0)
        bkt = r.get("bucket")
        if mf_txs and code:
            try:
                prof = hr.pp_perf.scheme_lot_unlock_profile(mf_txs, code, nav, as_of_date, bkt)
                total_ltcg_free += float(prof.get("ltcg_free_value") or 0)
            except Exception:  # noqa: BLE001
                pass

    # Personal performance, alpha & calendar year returns (Tab 1b)
    perf_summary = None
    try:
        from data.mf_nav import load_cached_nav_series
        tx_by: dict[str, list[dict]] = {}
        for t in (mf_txs or []):
            c = str(t.get("scheme_code") or "").strip()
            if c:
                tx_by.setdefault(c, []).append(t)
        series_by: dict[str, list] = {}
        for r in active_rows:
            c = str(r.get("scheme_code") or "").strip()
            if c:
                s = nav_by_scheme.get(c) or load_cached_nav_series(c) or []
                if s:
                    series_by[c] = s
        if tx_by and series_by:
            perf_summary = hr.pp_perf.compute_personal_performance(
                tx_by, series_by, as_of=as_of_date
            )
    except Exception:  # noqa: BLE001
        perf_summary = None

    # Bucket distribution
    cur_bucket_mv = {b: 0.0 for b in hr.BUCKETS}
    for r in active_rows:
        b = r.get("bucket")
        if b in cur_bucket_mv:
            cur_bucket_mv[b] += float(r.get("market_value") or 0)
    cur_bucket_pct = {
        b: round((cur_bucket_mv[b] / total_mv * 100.0), 2) if total_mv else 0.0
        for b in hr.BUCKETS
    }

    # Tab 2: Target allocation & drift
    age = int(st.session_state.get("mf_age", 35))
    risk = str(st.session_state.get("mf_risk", "Moderate"))
    horizon = int(st.session_state.get("mf_horizon", 7))
    target_ret = float(st.session_state.get("mf_target_return", 12.0))
    target_alloc = st.session_state.get("mf_target_allocation") or hr._rule_based_target_allocation(
        age, risk, horizon, target_ret
    )
    drift_lines = []
    for b in hr.BUCKETS:
        cur_p = cur_bucket_pct.get(b, 0.0)
        tgt_p = float(target_alloc.get(b, 0.0))
        diff_p = round(cur_p - tgt_p, 2)
        diff_inr = round((diff_p / 100.0) * total_mv, 0)
        diff_l = diff_inr / 1e5
        cur_l = cur_bucket_mv[b] / 1e5
        drift_lines.append(
            f"  - {b}: Current {cur_p:.1f}% (Rs {cur_l:.2f} L) vs Target {tgt_p:.1f}% | Drift {diff_p:+.1f}% (Rs {diff_l:+.2f} L)"
        )

    # Tab 3: Backtester tweaked allocation
    bw = st.session_state.get("mf_bw")
    bw_text = (
        ", ".join(f"{b}: {float(bw.get(b, 0)):.0f}%" for b in hr.BUCKETS if float(bw.get(b, 0)) > 0)
        if isinstance(bw, dict)
        else "Same as Target Allocation"
    )

    lines: list[str] = [
        f"=== PORTFOLIO SNAPSHOT (Scope: {person} | As of: {as_of_date.isoformat()}) ===",
        f"Active Holdings Count: {len(active_rows)} schemes | Exited Historical Schemes: {len(exited_rows)}",
        f"Active Invested Cost: Rs {total_cost:,.0f} (Rs {total_cost/1e7:.2f} Cr)",
        f"Current Market Value: Rs {total_mv:,.0f} (Rs {total_mv/1e7:.2f} Cr)",
        f"Total Unrealized Gain: Rs {total_mv - total_cost:+,.0f} ({((total_mv - total_cost)/total_cost*100 if total_cost else 0):+.2f}%)",
        f"Active Open-Lot XIRR: {f'{active_xirr:.2f}%' if active_xirr is not None else 'N/A'}",
        f"Lifetime Pooled XIRR (incl. exited funds): {f'{pooled_xirr:.2f}%' if pooled_xirr is not None else 'N/A'}",
        f"LTCG & Exit-Load-Free Corpus: Rs {total_ltcg_free:,.0f} ({(total_ltcg_free/total_mv*100 if total_mv else 0):.1f}% of MV)",
    ]

    if perf_summary and isinstance(perf_summary, dict):
        port = perf_summary.get("portfolio") or {}
        cy = port.get("calendar_year_returns") or {}
        cy_str = ", ".join(f"{yr}: {val*100:+.1f}%" for yr, val in sorted(cy.items(), reverse=True) if val is not None)
        if cy_str:
            lines.append(f"Portfolio Calendar Year Returns: {cy_str}")

    if set1_mv_dict or set2_mv_dict:
        lines.append("\n=== TAB 1 DONUT CHARTS: TRUE LOOK-THROUGH EXPOSURE (BY MARKET VALUE) ===")
        if set1_mv_dict:
            lines.append("Set 1 (Total Portfolio Asset Split): " + ", ".join(f"{k}: {float(v):.1f}%" for k, v in set1_mv_dict.items()))
        if set2_mv_dict:
            lines.append("Set 2 (Equity Sleeve Breakdown — normalized to Equity portion): " + ", ".join(f"{k}: {float(v):.1f}%" for k, v in set2_mv_dict.items()))
        if weighted_mv_lt:
            lines.append("Look-Through % of Total Portfolio MV: " + ", ".join(f"{k}: {float(v):.1f}%" for k, v in weighted_mv_lt.items()))

    # Detect Intra-AMC Arbitrage/Liquid -> Equity STP staging pairs
    amc_arb: dict[str, list[str]] = {}
    amc_eq: dict[str, list[str]] = {}
    for r in active_rows:
        sname = str(r.get("scheme_name") or "")
        bkt = str(r.get("bucket") or "")
        mv_l = float(r.get("market_value") or 0) / 1e5
        amc_prefix = sname.split(" - ")[0].strip() if " - " in sname else sname.split()[0].strip()
        if bkt in ("Arbitrage", "Debt"):
            amc_arb.setdefault(amc_prefix, []).append(f"{sname} (Rs {mv_l:.2f} L)")
        elif bkt in ("Large Cap", "Mid Cap", "Small Cap", "Flexi Cap", "Multi Cap", "Hybrid", "International", "Sectoral"):
            amc_eq.setdefault(amc_prefix, []).append(f"{sname} (Rs {mv_l:.2f} L)")

    # Detect active running STPs (CAMS SWITCH_OUT/IN + KFintech REDEMPTION->PURCHASE pairs) in last 120 days
    from datetime import timedelta
    def _amc_root(name: str) -> str:
        w = (name or "").strip().split()
        return w[0].upper() if w else ""

    def _amc_display(name: str) -> str:
        w = (name or "").strip().split()
        return w[0] if w else ""

    cutoff_dt = as_of_date - timedelta(days=120)
    recent_outs: list[tuple[str, date, str, float, bool]] = []
    recent_ins: list[tuple[str, date, str, float, bool]] = []
    arb_sips: dict[str, list[tuple[str, float]]] = {}
    code_to_name = {
        str(r.get("scheme_code") or "").strip(): str(r.get("scheme_name") or "")
        for r in rows
    }
    code_to_bkt = {
        str(r.get("scheme_code") or "").strip(): str(r.get("bucket") or "")
        for r in rows
    }
    for t in (mf_txs or []):
        d_str = str(t.get("trade_date") or "")[:10]
        try:
            td = hr._as_date(d_str)
        except Exception:
            continue
        if not td or td < cutoff_dt:
            continue
        side = str(t.get("side") or "").upper().replace("-", " ").replace("_", " ")
        amt = round(abs(float(t.get("amount") or 0)), 2)
        tcode = str(t.get("scheme_code") or "").strip()
        sname = code_to_name.get(tcode) or str(t.get("scheme_name") or "")
        bkt = code_to_bkt.get(tcode) or ""
        root = _amc_root(sname)
        if amt <= 0 or not root:
            continue

        if "SIP" in side and bkt in ("Arbitrage", "Debt"):
            arb_sips.setdefault(sname, []).append((td.isoformat(), amt))

        is_explicit_stp_out = any(k in side for k in ("SWITCH OUT", "STP OUT", "TRANSFER OUT", "SWO"))
        is_explicit_stp_in = any(k in side for k in ("SWITCH IN", "STP IN", "TRANSFER IN", "SWI"))
        is_kfintech_stp_out = (("REDEMPTION" in side or "SELL" in side) and bkt in ("Arbitrage", "Debt"))
        is_kfintech_stp_in = (("PURCHASE" in side or "BUY" in side) and "SIP" not in side and bkt not in ("Arbitrage", "Debt", ""))

        if is_explicit_stp_out or is_kfintech_stp_out:
            recent_outs.append((root, td, sname, amt, is_explicit_stp_out))
        elif is_explicit_stp_in or is_kfintech_stp_in:
            recent_ins.append((root, td, sname, amt, is_explicit_stp_in))

    stp_pairs: dict[tuple[str, str], list[tuple[str, float]]] = {}
    used_ins: set[int] = set()
    for root_o, td_o, src_name, out_amt, exp_o in recent_outs:
        for j, (root_i, td_i, dst_name, in_amt, exp_i) in enumerate(recent_ins):
            if j in used_ins or root_o != root_i or src_name == dst_name:
                continue
            day_diff = (td_i - td_o).days
            # CAMS settles same day (+/- 1d); KFintech STP settles 0..4 days after source redemption
            if -1 <= day_diff <= 4 and abs(out_amt - in_amt) <= max(100.0, 0.03 * out_amt):
                used_ins.add(j)
                stp_pairs.setdefault((src_name, dst_name), []).append((td_i.isoformat(), in_amt))
                break

    active_stp_lines: list[str] = []
    for (src_name, dst_name), legs in sorted(stp_pairs.items()):
        legs.sort(key=lambda x: x[0])
        if len(legs) >= 2:
            last_dt, last_amt = legs[-1]
            active_stp_lines.append(
                f"  - ACTIVE STP: {src_name} -> {dst_name} | {len(legs)} tranches in last 120d | Latest: Rs {last_amt:,.0f} on {last_dt} (ALREADY RUNNING — do not ask to initiate)"
            )
    for src_name, sips in sorted(arb_sips.items()):
        sips.sort(key=lambda x: x[0])
        if len(sips) >= 2:
            last_dt, last_amt = sips[-1]
            active_stp_lines.append(
                f"  - ACTIVE STAGING SIP: Fresh inflows into {src_name} | {len(sips)} installments in last 120d | Latest: Rs {last_amt:,.0f} on {last_dt}"
            )

    if active_stp_lines:
        lines.append("\n=== ACTIVE RUNNING STPs & STAGING SIPs (DETECTED FROM RECENT CAS TRANSACTIONS) ===")
        lines.extend(active_stp_lines)

    # Rebuild normalized AMC staging map using canonical first-word AMC key
    norm_arb: dict[str, list[str]] = {}
    norm_eq: dict[str, list[str]] = {}
    for r in active_rows:
        sname = str(r.get("scheme_name") or "")
        bkt = str(r.get("bucket") or "")
        mv_l = float(r.get("market_value") or 0) / 1e5
        amc_disp = _amc_display(sname)
        if bkt in ("Arbitrage", "Debt"):
            norm_arb.setdefault(amc_disp, []).append(f"{sname} (Rs {mv_l:.2f} L)")
        elif bkt in ("Large Cap", "Mid Cap", "Small Cap", "Flexi Cap", "Multi Cap", "Hybrid", "International", "Sectoral"):
            norm_eq.setdefault(amc_disp, []).append(f"{sname} (Rs {mv_l:.2f} L)")

    if norm_arb:
        lines.append("\n=== INTRA-AMC STP STAGING MAP (ARBITRAGE/DEBT -> EQUITY BY FUND HOUSE) ===")
        for amc_name, arb_list in sorted(norm_arb.items()):
            eq_targets = norm_eq.get(amc_name)
            if eq_targets:
                lines.append(
                    f"- {amc_name}: Source [{', '.join(arb_list)}] -> Active Same-AMC Equity Targets [{', '.join(eq_targets)}] (Valid STP staging pool — do NOT consolidate across AMCs)"
                )
            else:
                lines.append(
                    f"- {amc_name}: Source [{', '.join(arb_list)}] -> No active equity fund in this AMC currently"
                )

    lines.append("\n=== TAB 2 & TAB 4: SCHEME-CATEGORY BUCKET VS TARGET ALLOCATION DRIFT ===")
    lines.append(f"Investor Profile: Age {age}, Risk {risk}, Horizon {horizon}Y, Target Return {target_ret:.1f}% p.a.")
    lines.extend(drift_lines)
    lines.append(f"Tab 3 Backtester Tweaked Weights: {bw_text}")

    lines.append("\n=== TAB 1: ACTIVE HOLDINGS DETAIL (SORTED BY VALUE) ===")
    for mrow in (master_rows or []):
        sch_name = str(mrow.get("Scheme") or "")
        matched_r = next((r for r in active_rows if (r.get("scheme_name") or r.get("scheme_code")) == sch_name), None)
        extra = ""
        if matched_r and perf_summary:
            scode = matched_r.get("scheme_code")
            sch_p = (perf_summary.get("schemes") or {}).get(scode)
            if sch_p:
                si_x = sch_p.get("since_inception_xirr")
                tr_3y = (sch_p.get("trailing_xirr") or {}).get("3y")
                w3 = (sch_p.get("rolling_3y") or {}).get("beat_benchmark_pct")
                parts = []
                if si_x is not None:
                    parts.append(f"SI XIRR {si_x:.2f}%")
                if tr_3y is not None:
                    parts.append(f"3Y XIRR {tr_3y:.2f}%")
                if w3 is not None:
                    parts.append(f"3Y Beat Bench {w3*100:.0f}%")
                if parts:
                    extra = " | " + ", ".join(parts)
        lt_col = mrow.get("Look-Through Split") or "—"
        lines.append(
            f"- {sch_name} [{mrow.get('Bucket')}] | Cost: {mrow.get('Cost (₹)')} | MV: {mrow.get('Market Value (₹)')} "
            f"({mrow.get('Weight %')}) | P&L: {mrow.get('Unrealized P&L (₹ & %)')} | "
            f"Look-Through: {lt_col} | Free/LTCG: {mrow.get('LTCG / Load-Free ₹')} | Next Unlock: {mrow.get('Next Lot Unlock')}{extra}"
        )

    # Build full master table including exited schemes so reconciled Realized P&L & XIRR match Tab 1
    all_master_rows = hr._master_holdings_rows(
        rows,
        total_cost,
        total_mv,
        lt_data,
        portfolio_xirr=active_xirr,
        mf_txs=mf_txs,
        as_of_date=as_of_date,
    )
    exited_master = [
        m for m in (all_master_rows or [])
        if str(m.get("Next Lot Unlock") or "") == "Exited"
        and str(m.get("Scheme") or "") != "Total / Portfolio Weighted Average"
    ]
    if exited_master:
        lines.append("\n=== EXITED / HISTORICAL SCHEMES TRACK RECORD (RECONCILED FIFO) ===")
        for em in exited_master[:35]:
            lines.append(
                f"- {em.get('Scheme')} [{em.get('Bucket')}] | Invested: {em.get('Cost (₹)')} | "
                f"{em.get('Unrealized P&L (₹ & %)')} | {em.get('Look-Through Split')}"
            )

    return "\n".join(lines)


QUICK_PROMPTS: list[tuple[str, str]] = [
    (
        "Full Portfolio Audit",
        "Give me a comprehensive Senior MF Advisor audit across all 4 tabs: (1) What I did well, (2) Mistakes, tail-scheme clutter, or underperformers I should watch out for, and (3) My top 3 concrete actions going forward.",
    ),
    (
        "What Should I Change?",
        "Looking at my current bucket weights, scheme-level XIRR/alpha, and target allocation drift, what exact changes should I make over the next 6–12 months? Be specific on which schemes to trim, hold, or add to.",
    ),
    (
        "Tax-Free Rebalancing Plan",
        "Using my LTCG / Exit-Load-Free corpus and Next Lot Unlock dates, build a step-by-step tax-efficient rebalancing plan for FY 2026-27 that minimizes STCG and exit loads.",
    ),
    (
        "Exited Funds Post-Mortem",
        "Audit my historical exited mutual funds (realized gains and realized XIRRs). Did I exit winners too early, hold laggards too long, or make smart switches?",
    ),
]


def _resolve_model(provider: str) -> str:
    """Resolve model override from env/.env (e.g. GEMINI_MODEL) or fall back to provider default."""
    m_var = PROVIDER_MODEL_ENV_VARS.get(provider, "")
    if m_var:
        from_env = (os.environ.get(m_var) or "").strip()
        if from_env:
            return from_env
        from_dotenv = _read_dotenv_key(m_var)
        if from_dotenv:
            return from_dotenv
    return PROVIDER_MODELS[provider][0]


def _auto_select_backend() -> tuple[str, str, str]:
    """Auto-detect the first configured provider and its model without cluttering the UI."""
    pref = st.session_state.get("mf_advisor_preferred_provider")
    order = ["Google Gemini", "Anthropic Claude", "OpenAI", "OpenRouter"]
    if pref in order:
        order.remove(pref)
        order.insert(0, pref)
    for prov in order:
        key, _ = _resolve_api_key(prov)
        if key:
            return prov, _resolve_model(prov), key
    return "Google Gemini", _resolve_model("Google Gemini"), ""


def render_mf_advisor(ctx: AppContext) -> None:
    """Render a clean Senior MF Advisor chat panel on the main Mutual Funds page."""
    with st.expander("Senior MF Advisor", expanded=False):
        st.caption(
            "Ask questions about your holdings, XIRR, benchmark alpha, target allocation drift, "
            "or FY 2026-27 tax-aware rebalancing across all 4 tabs."
        )

        provider, model, api_key = _auto_select_backend()

        needs_key = (not api_key) or bool(st.session_state.get("mf_advisor_key_invalid"))
        if needs_key:
            if st.session_state.get("mf_advisor_key_invalid"):
                st.warning("The configured API key was rejected by the provider. Paste a valid key below (Gemini, Claude, OpenAI, or OpenRouter).")
            else:
                st.info("Enter an API key below (Gemini, Claude, OpenAI, or OpenRouter) to activate the advisor.")
            k1, k2, k3 = st.columns([1.2, 2.2, 0.8])
            with k1:
                chosen_prov = st.selectbox(
                    "Provider",
                    list(PROVIDER_MODELS.keys()),
                    key="mf_advisor_fallback_provider",
                    label_visibility="collapsed",
                )
            with k2:
                entered = st.text_input(
                    "API Key",
                    type="password",
                    placeholder=f"Paste {PROVIDER_ENV_VARS[chosen_prov]}...",
                    key="mf_advisor_fallback_key_input",
                    label_visibility="collapsed",
                )
            with k3:
                if st.button("Save Key", use_container_width=True, key="mf_advisor_save_fallback_key"):
                    cleaned = entered.strip().strip('"').strip("'")
                    if cleaned:
                        st.session_state[f"mf_advisor_key_{chosen_prov}"] = cleaned
                        st.session_state["mf_advisor_preferred_provider"] = chosen_prov
                        st.session_state["mf_advisor_key_invalid"] = False
                        _save_key_to_dotenv(PROVIDER_ENV_VARS[chosen_prov], cleaned)
                        st.rerun()

        # Clean quick-start diagnostic buttons + Clear chat
        q_cols = st.columns([1, 1, 1, 1, 0.7])
        triggered_prompt: str | None = None
        for idx, (label, prompt_text) in enumerate(QUICK_PROMPTS):
            with q_cols[idx]:
                if st.button(label, use_container_width=True, key=f"mf_adv_quick_{idx}"):
                    triggered_prompt = prompt_text
        with q_cols[4]:
            if st.button("Clear Chat", use_container_width=True, key="mf_adv_clear"):
                st.session_state["mf_advisor_messages"] = []
                st.rerun()

        if "mf_advisor_messages" not in st.session_state:
            st.session_state["mf_advisor_messages"] = []

        for msg in st.session_state["mf_advisor_messages"]:
            with st.chat_message(msg["role"]):
                st.markdown(msg["content"])

        user_input = st.chat_input(
            "Ask your Senior MF Advisor anything about your portfolio...",
            key="mf_advisor_chat_input",
        )
        active_prompt = triggered_prompt or user_input

        if active_prompt:
            provider, model, api_key = _auto_select_backend()
            if not api_key:
                st.error("Please enter an API key above before asking a question.")
                return

            st.session_state["mf_advisor_messages"].append({"role": "user", "content": active_prompt})
            with st.chat_message("user"):
                st.markdown(active_prompt)

            with st.chat_message("assistant"):
                with st.spinner("Analyzing your portfolio across all 4 tabs..."):
                    try:
                        portfolio_ctx = build_mf_advisor_context(ctx)
                        system_with_data = f"{SYSTEM_PROMPT}\n\n{portfolio_ctx}"
                        reply = _call_llm(
                            provider=provider,
                            model=model,
                            api_key=api_key,
                            system_prompt=system_with_data,
                            messages=st.session_state["mf_advisor_messages"],
                        )
                    except urllib.error.HTTPError as exc:
                        err_body = exc.read().decode("utf-8", errors="ignore")[:400]
                        if exc.code in (400, 401, 403) and ("API_KEY" in err_body.upper() or "INVALID" in err_body.upper() or "AUTH" in err_body.upper()):
                            st.session_state["mf_advisor_key_invalid"] = True
                            st.rerun()
                        reply = f"**API Error ({exc.code}):** `{err_body}`"
                    except Exception as exc:  # noqa: BLE001
                        reply = f"**Error:** `{exc}`"
                st.markdown(reply)
            st.session_state["mf_advisor_messages"].append({"role": "assistant", "content": reply})
