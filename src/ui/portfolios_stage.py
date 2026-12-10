"""Portfolio backtest Stage UI: metric callouts and run/session hygiene.

Renders return/alpha callouts for backtest runs (showing CAGR when XIRR is
``None`` for lump-sum runs) and provides "Run backtest" / "Regenerate"
controls that clear stale ``bt_analyst_context::*`` and
``bt_analyst_report::*`` browser session state before a new run.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import streamlit as st

from app.components.ui import metric_row
from src.portfolio.backtest_analyst import _run_metrics

#: Session-state key holding the default review store path. Popped on
#: "Regenerate" so a new run never reuses a stale store location.
DEFAULT_REVIEW_STORE_PATH = "DEFAULT_REVIEW_STORE_PATH"

_CONTEXT_PREFIX = "bt_analyst_context::"
_REPORT_PREFIX = "bt_analyst_report::"


def _clear_analyst_session_state(*, clear_store_path: bool = False) -> None:
    """Remove stale analyst context/report keys from the browser session."""
    for key in list(st.session_state.keys()):
        if key.startswith((_CONTEXT_PREFIX, _REPORT_PREFIX)):
            del st.session_state[key]
    if clear_store_path:
        st.session_state.pop(DEFAULT_REVIEW_STORE_PATH, None)


def _fmt(value: Any) -> str:
    if value is None:
        return "N/A"
    try:
        return f"{float(value):.2f}%"
    except (TypeError, ValueError):
        return str(value)


def render_analyst_metrics(run: dict[str, Any] | None) -> None:
    """Render return / benchmark / alpha callouts.

    CAGR is shown when ``xirr_pct`` is ``None`` (lump-sum runs); XIRR is
    shown for Monthly SIP runs.
    """
    metrics = _run_metrics(run or {})
    if metrics.get("xirr_pct") is not None:
        items = [
            ("XIRR %", _fmt(metrics.get("xirr_pct"))),
            ("Benchmark XIRR %", _fmt(metrics.get("benchmark_xirr_pct"))),
            ("Alpha %", _fmt(metrics.get("xirr_alpha_pct"))),
        ]
    else:
        items = [
            ("CAGR %", _fmt(metrics.get("cagr_pct"))),
            ("Benchmark CAGR %", _fmt(metrics.get("benchmark_cagr_pct"))),
            ("Alpha %", _fmt(metrics.get("alpha_pct"))),
        ]
    metric_row(items, columns=3)


def render_analyst_controls(
    *,
    on_run_backtest: Callable[[], None] | None = None,
    on_regenerate: Callable[[], None] | None = None,
    run_disabled: bool = False,
) -> None:
    """Render "Run backtest" and "Regenerate" buttons.

    Clicking either clears ``bt_analyst_context::*`` and
    ``bt_analyst_report::*`` session state; "Regenerate" additionally clears
    ``DEFAULT_REVIEW_STORE_PATH``. Optional callbacks are invoked afterwards.
    """
    c1, c2 = st.columns(2)
    if c1.button("Run backtest", key="bt_analyst_run_backtest", disabled=run_disabled):
        _clear_analyst_session_state()
        if on_run_backtest is not None:
            on_run_backtest()
    if c2.button("Regenerate", key="bt_analyst_regenerate", disabled=run_disabled):
        _clear_analyst_session_state(clear_store_path=True)
        if on_regenerate is not None:
            on_regenerate()