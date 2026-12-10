"""Unit tests for src.portfolio.backtest_analyst.

Covers metric extraction for lump-sum vs Monthly SIP runs and
investment-frequency isolation in multi-run selection.
"""

from __future__ import annotations

from src.portfolio.backtest_analyst import _run_metrics, _select_multi_runs

_REFERENCE = {
    "benchmark_symbol": "NIFTY500TRI",
    "rebalance_frequency": "monthly",
    "investment_frequency": "lump_sum",
    "missing_history_policy": "skip",
}


def _run(**overrides):
    base = dict(_REFERENCE)
    base.update(overrides)
    return base


def test_run_metrics_lump_sum_exposes_cagr_and_alpha():
    run = _run(
        investment_frequency="lump_sum",
        cagr_pct=14.25,
        benchmark_cagr_pct=12.10,
        alpha_pct=2.15,
        xirr_pct=None,
        benchmark_xirr_pct=None,
        xirr_alpha_pct=None,
    )
    m = _run_metrics(run)
    assert m["cagr_pct"] == 14.25
    assert m["benchmark_cagr_pct"] == 12.10
    assert m["alpha_pct"] == 2.15
    assert m["xirr_pct"] is None
    # Effective return falls back to CAGR for lump-sum runs.
    assert m["return_pct"] == 14.25
    assert m["benchmark_return_pct"] == 12.10
    assert m["alpha_vs_benchmark_pct"] == 2.15


def test_run_metrics_sip_exposes_xirr():
    run = _run(
        investment_frequency="monthly_sip",
        cagr_pct=None,
        benchmark_cagr_pct=None,
        alpha_pct=None,
        xirr_pct=15.5,
        benchmark_xirr_pct=13.0,
        xirr_alpha_pct=2.5,
    )
    m = _run_metrics(run)
    assert m["xirr_pct"] == 15.5
    assert m["benchmark_xirr_pct"] == 13.0
    assert m["xirr_alpha_pct"] == 2.5
    assert m["cagr_pct"] is None
    assert m["return_pct"] == 15.5


def test_run_metrics_missing_keys_default_to_none():
    assert _run_metrics(None) == {
        "cagr_pct": None,
        "benchmark_cagr_pct": None,
        "alpha_pct": None,
        "xirr_pct": None,
        "benchmark_xirr_pct": None,
        "xirr_alpha_pct": None,
        "return_pct": None,
        "benchmark_return_pct": None,
        "alpha_vs_benchmark_pct": None,
    }
    assert _run_metrics({})["alpha_pct"] is None


def test_select_multi_runs_keeps_only_matching_horizon_runs():
    runs = [
        _run(horizon="3Y"),
        _run(horizon="5Y", investment_frequency="monthly_sip"),
        _run(horizon="7Y", rebalance_frequency="quarterly"),
        _run(horizon="10Y", benchmark_symbol="NIFTY50TRI"),
        _run(horizon="12Y", missing_history_policy="fail"),
    ]
    selected = _select_multi_runs(runs, _REFERENCE)
    assert [r["horizon"] for r in selected] == ["3Y"]


def test_select_multi_runs_never_mixes_lump_sum_and_sip():
    sip_reference = dict(_REFERENCE, investment_frequency="monthly_sip")
    runs = [
        _run(investment_frequency="lump_sum", horizon="3Y"),
        _run(investment_frequency="monthly_sip", horizon="3Y"),
        _run(investment_frequency="monthly_sip", horizon="5Y"),
    ]
    selected = _select_multi_runs(runs, sip_reference)
    assert [r["horizon"] for r in selected] == ["3Y", "5Y"]


def test_select_multi_runs_empty_inputs():
    assert _select_multi_runs([], _REFERENCE) == []
    assert _select_multi_runs(None, _REFERENCE) == []
    assert _select_multi_runs([_run()], None) == []