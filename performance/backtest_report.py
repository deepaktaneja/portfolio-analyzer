from __future__ import annotations

import datetime as _dt
from typing import Any


def _backtest_report_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return bool(value)

def _backtest_report_date(value: Any) -> str:
    if not value:
        return "--"
    if isinstance(value, _dt.date):
        return value.isoformat()
    if isinstance(value, _dt.datetime):
        return value.astimezone().date().isoformat()
    s = str(value).strip()
    if not s:
        return "--"
    # Try to parse as ISO date (YYYY-MM-DD); if it looks like a file path,
    # return it as-is instead of truncating to a meaningless prefix.
    try:
        _dt.date.fromisoformat(s[:10])
        return s[:10]
    except (ValueError, TypeError):
        return s

def _backtest_report_inr(value: Any) -> str:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return "--"
    if f == int(f):
        return f"{int(f):,}"
    return f"{f:,.2f}"

def _backtest_report_pct(value: Any) -> str:
    if value is None:
        return "--"
    try:
        f = float(value)
    except (TypeError, ValueError):
        return "--"
    return f"{f:.2f}%"

def _backtest_report_ratio(value: Any) -> str:
    if value is None:
        return "--"
    try:
        f = float(value)
    except (TypeError, ValueError):
        return "--"
    if f == int(f):
        return f"{int(f):.0f}"
    return f"{f:.4f}"


def _backtest_report_markdown_table(headers: list[str], rows: list[list[str]]) -> str:
    """Render a compact Markdown table, or an explicit empty-state note."""
    if not rows:
        return "_No data available._"
    lines = [
        "| " + " | ".join(headers) + " |",
        "|" + "|".join(["---"] * len(headers)) + "|",
    ]
    for row in rows:
        lines.append("| " + " | ".join(str(cell) for cell in row) + " |")
    return "\\n".join(lines)


def build_backtest_markdown_report(
    results_by_horizon: dict[int, Any], metadata: dict
) -> str:
    """Build a concise, LLM-ready Markdown report from backtest results."""
    results = results_by_horizon or {}
    meta = metadata or {}

    generated_at = str(
        meta.get("generated_at") or _dt.datetime.now().astimezone().isoformat()
    )
    person_id = meta.get("person_id")
    profile = str(meta.get("profile") or person_id or "All profiles")
    trim_settings = meta.get("trim_settings") or {}
    compare_watchlist = _backtest_report_bool(meta.get("compare_watchlist"))
    include_closed = _backtest_report_bool(meta.get("include_closed"), True)
    price_cache_date = _backtest_report_date(meta.get("price_cache_date"))

    lines: list[str] = [
        "# Stage 4 Backtest AI Report",
        "",
        "## Backtest Overview",
        "",
        f"- Generated: {generated_at}",
        f"- Profile: {profile}",
        f"- Profile person_id: {person_id if person_id is not None else 'all'}",
        f"- Compare With Planned Watchlist Additions: {'Yes' if compare_watchlist else 'No'}",
        f"- Include Closed Positions: {'Yes' if include_closed else 'No'}",
        f"- Price-Cache Date: {price_cache_date}",
        "",
    ]

    horizons: list[int] = []
    for horizon in results:
        try:
            horizons.append(int(horizon))
        except (TypeError, ValueError):
            continue
    horizons = sorted(set(horizons))

    if not horizons:
        lines.extend(
            [
                "## Results",
                "",
                "_No backtest results were available for the requested horizons._",
                "",
            ]
        )
        return "\\n".join(lines)

    longest_horizon = horizons[-1]
    longest_result = results.get(longest_horizon) or results.get(str(longest_horizon)) or {}
    longest_config = longest_result.get("config") or {}
    strategy_years = longest_config.get("years") or longest_horizon
    large_min_weight = longest_config.get(
        "large_cap_min_trim_weight",
        trim_settings.get("large_cap_min_trim_weight", 0.12),
    )
    large_floor_weight = longest_config.get(
        "large_cap_trim_target_floor_weight",
        trim_settings.get("large_cap_trim_target_floor_weight", 0.10),
    )
    mid_small_min_weight = longest_config.get(
        "mid_small_cap_min_trim_weight",
        trim_settings.get("mid_small_cap_min_trim_weight", 0.07),
    )
    mid_small_floor_weight = longest_config.get(
        "mid_small_cap_trim_target_floor_weight",
        trim_settings.get("mid_small_cap_trim_target_floor_weight", 0.05),
    )
    trim_cooldown_days = longest_config.get(
        "trim_cooldown_days", trim_settings.get("trim_cooldown_days", 90)
    )
    cap_source = trim_settings.get(
        "market_cap_source",
        "manual override > local AMFI/disclosed-holdings cache > Mid/Small fallback",
    )
    classification_counts = trim_settings.get("classification_counts") or {}
    classified_ticker_count = trim_settings.get("classified_ticker_count")
    classification_summary = ", ".join(
        f"{source}={int(classification_counts.get(source, 0) or 0)}"
        for source in ("override", "AMFI", "cache", "fallback")
    )
    if classified_ticker_count is None:
        classified_ticker_count = sum(
            int(classification_counts.get(source, 0) or 0)
            for source in ("override", "AMFI", "cache", "fallback")
        )

    lines.extend(
        [
            "## Strategy Parameters",
            "",
            f"- Backtest Horizon: {strategy_years} years",
            f"- Compare With Planned Watchlist Additions: {'Yes' if compare_watchlist else 'No'}",
            f"- Include Closed Positions: {'Yes' if include_closed else 'No'}",
            f"- Base Unit SIP: {_backtest_report_inr(longest_config.get('base_unit_sip'))}",
            f"- Max Monthly Ceiling: {_backtest_report_inr(longest_config.get('max_monthly_ceiling'))}",
            "### Strategy Rule Permutations",
            f"- Use 200-DMA / 50-DMA Filter: {'Yes' if _backtest_report_bool(longest_config.get('use_dma_filter', meta.get('use_dma_filter')), True) else 'No'}",
            f"- Use DMA Filter (Entry / SIP Sizing): {'Yes' if _backtest_report_bool(longest_config.get('use_dma_entry_filter', meta.get('use_dma_entry_filter', longest_config.get('use_dma_filter', True))), True) else 'No'}",
            f"- Use DMA Filter (Exit / Re-Entry): {'Yes' if _backtest_report_bool(longest_config.get('use_dma_exit_filter', meta.get('use_dma_exit_filter', longest_config.get('use_dma_filter', True))), True) else 'No'}",
            f"- Crash Freeze (Nifty 500 <= -20%): {'Yes' if _backtest_report_bool(longest_config.get('crash_freeze_enabled', meta.get('crash_freeze_enabled')), True) else 'No'}",
            f"- Incubation Pacing (< ₹1L): {'Yes' if _backtest_report_bool(longest_config.get('incubation_enabled', meta.get('incubation_enabled')), True) else 'No'}",
            f"- Monthly SIP Sizing: {longest_config.get('sip_sizing_mode') or meta.get('sip_sizing_mode') or 'stage4'}",
            f"- Base / Equal SIP (INR): {_backtest_report_inr(longest_config.get('base_unit_sip', meta.get('base_unit_sip')))}",
            f"- Winner Tier SIP (INR): {_backtest_report_inr(longest_config.get('winner_tier_sip', meta.get('winner_tier_sip')))}",
            f"- Winner P&L Threshold (%): {longest_config.get('winner_pnl_pct', meta.get('winner_pnl_pct', '15.00'))}",
            f"- Loser Cutoff vs Cost (%): {longest_config.get('loser_cutoff_pct', meta.get('loser_cutoff_pct', '-10.00'))}",
            f"- 50% Free-Roll at +100% Gain: {'Yes' if _backtest_report_bool(longest_config.get('free_roll_enabled', meta.get('free_roll_enabled')), False) else 'No'}",
            f"- Concentration Trim (AER): {'Yes' if _backtest_report_bool(longest_config.get('concentration_trim_enabled', meta.get('concentration_trim_enabled')), True) else 'No'}",
            f"- Trim AER Threshold: {longest_config.get('trim_aer', meta.get('trim_aer', '2.20'))}",
            f"- Large-Cap Min Weight (%): {float(large_min_weight) * 100:.2f}",
            f"- Large-Cap Target Floor (%): {float(large_floor_weight) * 100:.2f}",
            f"- Mid/Small Min Weight (%): {float(mid_small_min_weight) * 100:.2f}",
            f"- Mid/Small Target Floor (%): {float(mid_small_floor_weight) * 100:.2f}",
            f"- Trim Cooldown Days: {int(trim_cooldown_days)}",
            f"- Market-Cap Classification Source: {cap_source}",
            f"- Market-Cap Classification Counts (tickers; total {classified_ticker_count}): {classification_summary}",
            f"- 2Y Laggard Exit: {'Yes' if _backtest_report_bool(longest_config.get('laggard_exit_enabled', meta.get('laggard_exit_enabled')), True) else 'No'}",
            f"- Stop-Loss Enabled: {'Yes' if _backtest_report_bool(longest_config.get('stop_loss_enabled', meta.get('stop_loss_enabled')), True) else 'No'}",
            f"- Stop-Loss Mode: {longest_config.get('stop_loss_mode') or meta.get('stop_loss_mode') or 'index_gtt'}",
            f"- Disable All Sells (Zero Sells): {'Yes' if _backtest_report_bool(longest_config.get('disable_all_sells', meta.get('disable_all_sells')), False) else 'No'}",
            f"- Quarantine + Golden-Cross Re-Entry: {'Yes' if _backtest_report_bool(longest_config.get('enable_quarantine_reentry', meta.get('enable_quarantine_reentry')), False) else 'No'}",
            "",
            "## Cross-Horizon Comparison Scorecard",
            "",
        ]
    )

    def _make_scorecard_row(horizon: int, horizon_result: dict) -> list[str]:
        if not isinstance(horizon_result, dict):
            return [
                f"{horizon}Y",
                "N/A",
                "N/A",
                "N/A",
                "N/A",
                "N/A",
                "N/A",
                "N/A",
                "N/A",
                "N/A",
                "N/A",
                "N/A",
                "N/A",
            ]
        sc = horizon_result.get("scorecard", {}) if isinstance(horizon_result, dict) else {}
        bench = horizon_result.get("benchmarks", {}) if isinstance(horizon_result, dict) else {}
        n50 = bench.get("nifty50", {})
        n500 = bench.get("nifty500", {})
        ew = bench.get("equal_weight", {})
        return [
            f"{horizon}Y",
            _backtest_report_inr(sc.get("invested")),
            _backtest_report_inr(sc.get("realized_sells")),
            _backtest_report_inr(sc.get("final_net_value")),
            _backtest_report_pct(sc.get("post_tax_xirr_pct")),
            _backtest_report_pct(ew.get("post_tax_xirr_pct")),
            _backtest_report_pct(n50.get("post_tax_xirr_pct")),
            _backtest_report_pct(n500.get("post_tax_xirr_pct")),
            _backtest_report_pct(sc.get("max_drawdown_pct")),
            _backtest_report_ratio(sc.get("return_drawdown_ratio")),
            _backtest_report_inr(sc.get("friction_paid")),
            str(sc.get("trade_count", 0)),
        ]

    scorecard_rows: list[list[str]] = []
    for horizon in horizons:
        res = results.get(horizon) or results.get(str(horizon)) or {}
        scorecard_rows.append(_make_scorecard_row(horizon, res))

    lines.append(
        _backtest_report_markdown_table(
            [
                "Horizon",
                "Invested (₹)",
                "Realized Sells (₹)",
                "Final Net Value (₹)",
                "Strategy XIRR (%)",
                "Equal-Weight XIRR (%)",
                "Nifty 50 XIRR (%)",
                "Nifty 500 XIRR (%)",
                "Max DD (%)",
                "Return/DD",
                "Friction (₹)",
                "Trades",
            ],
            scorecard_rows,
        )
    )
    lines.extend(
        [
            "",
            "_Raw daily time-series arrays are omitted to keep this report compact and token-efficient._",
            "",
        ]
    )

    return "\\n".join(lines)
