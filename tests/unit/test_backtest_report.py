from __future__ import annotations

from performance.backtest_report import build_backtest_markdown_report


def test_backtest_report_includes_cap_classification_source_counts():
    report = build_backtest_markdown_report(
        {3: {"config": {"years": 3}}},
        {
            "trim_settings": {
                "market_cap_source": "manual override > AMFI > cache > fallback",
                "classification_counts": {
                    "override": 2,
                    "AMFI": 3,
                    "cache": 4,
                    "fallback": 1,
                },
                "classified_ticker_count": 10,
            }
        },
    )

    assert "- Market-Cap Classification Source: manual override > AMFI > cache > fallback" in report
    assert "- Market-Cap Classification Counts (tickers; total 10): override=2, AMFI=3, cache=4, fallback=1" in report
