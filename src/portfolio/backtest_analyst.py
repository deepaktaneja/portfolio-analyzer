"""Backtest analyst helpers.

Normalizes backtest run results into a comparable metrics dictionary and
selects mutually compatible runs for multi-horizon reviews.

Lump-sum backtest runs carry annualized return in ``cagr_pct`` /
``benchmark_cagr_pct`` / ``alpha_pct`` (leaving ``xirr_pct`` as ``None``),
whereas Monthly SIP runs populate ``xirr_pct`` / ``benchmark_xirr_pct`` /
``xirr_alpha_pct``. :func:`_run_metrics` always exposes all six keys so
callers (and UI metric callouts) never key-miss, and derives an effective
return/alpha that prefers the XIRR pair when available and falls back to the
CAGR pair otherwise.
"""

from __future__ import annotations

from typing import Any

#: Run attributes that must agree across horizons for a multi-horizon review.
#: Matching on these keeps Lump-Sum and Monthly SIP runs from being blended.
MULTI_RUN_MATCH_KEYS: tuple[str, ...] = (
    "benchmark_symbol",
    "rebalance_frequency",
    "investment_frequency",
    "missing_history_policy",
)


def _run_metrics(run: dict[str, Any] | None) -> dict[str, Any]:
    """Flatten a backtest run into a metrics dict.

    Always returns ``cagr_pct``, ``benchmark_cagr_pct``, ``alpha_pct``,
    ``xirr_pct``, ``benchmark_xirr_pct`` and ``xirr_alpha_pct`` (missing
    values are ``None``). In addition ``return_pct`` /
    ``benchmark_return_pct`` / ``alpha_vs_benchmark_pct`` expose the
    effective figures: XIRR-based for Monthly SIP runs, CAGR-based for
    lump-sum runs.
    """
    run = run or {}
    metrics: dict[str, Any] = {
        "cagr_pct": run.get("cagr_pct"),
        "benchmark_cagr_pct": run.get("benchmark_cagr_pct"),
        "alpha_pct": run.get("alpha_pct"),
        "xirr_pct": run.get("xirr_pct"),
        "benchmark_xirr_pct": run.get("benchmark_xirr_pct"),
        "xirr_alpha_pct": run.get("xirr_alpha_pct"),
    }

    if metrics["xirr_pct"] is not None:
        metrics["return_pct"] = metrics["xirr_pct"]
        metrics["benchmark_return_pct"] = metrics["benchmark_xirr_pct"]
        metrics["alpha_vs_benchmark_pct"] = metrics["xirr_alpha_pct"]
    else:
        metrics["return_pct"] = metrics["cagr_pct"]
        metrics["benchmark_return_pct"] = metrics["benchmark_cagr_pct"]
        metrics["alpha_vs_benchmark_pct"] = metrics["alpha_pct"]
    return metrics


def _select_multi_runs(
    runs: list[dict[str, Any]] | None,
    reference: dict[str, Any] | None,
    *,
    match_keys: tuple[str, ...] = MULTI_RUN_MATCH_KEYS,
) -> list[dict[str, Any]]:
    """Return runs compatible with ``reference`` for a multi-horizon review.

    A run is kept only when every key in ``match_keys`` (default:
    ``benchmark_symbol``, ``rebalance_frequency``,
    ``investment_frequency``, ``missing_history_policy``) equals the
    reference run's value, so Lump-Sum and Monthly SIP runs are never mixed
    across horizons.
    """
    reference = reference or {}
    reference_values = {key: reference.get(key) for key in match_keys}
    selected: list[dict[str, Any]] = []
    for run in (runs or []):
        if all(run.get(key) == reference_values[key] for key in match_keys):
            selected.append(run)
    return selected