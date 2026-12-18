def test_backtest_cache_round_trip_and_stale_check(tmp_path):
    from performance.stage4_backtest import (
        backtest_cache_key,
        load_backtest_result,
        save_backtest_result,
    )

    result = {"scorecard": {"final_net_value": 123.0}, "daily_curve": []}
    signature = "price-signature-v1"

    path = save_backtest_result(
        result,
        cache_dir=tmp_path,
        person_id=42,
        years=5,
        compare_watchlist=True,
        include_closed=False,
        data_signature=signature,
        saved_at="2026-11-22T12:15:00+05:30",
    )
    expected_key = backtest_cache_key(
        person_id=42, years=5, compare_watchlist=True, include_closed=False
    )
    assert path == tmp_path / f"backtest_{expected_key}.json"

    loaded = load_backtest_result(
        tmp_path,
        person_id=42,
        years=5,
        compare_watchlist=True,
        include_closed=False,
        data_signature=signature,
    )
    assert loaded == result

    stale = load_backtest_result(
        tmp_path,
        person_id=42,
        years=5,
        compare_watchlist=True,
        include_closed=False,
        data_signature="price-signature-v2",
    )
    assert stale is None


def test_backtest_cache_corrupt_file_falls_back(tmp_path):
    from performance.stage4_backtest import load_backtest_result, save_backtest_result

    result = {"scorecard": {"final_net_value": 456.0}}
    save_backtest_result(
        result,
        cache_dir=tmp_path,
        person_id=7,
        years=3,
        compare_watchlist=False,
        include_closed=True,
        data_signature="price-signature-v3",
    )
    cache_file = next(tmp_path.glob("backtest_*.json"))
    cache_file.write_text("{not valid json", encoding="utf-8")

    loaded = load_backtest_result(
        tmp_path,
        person_id=7,
        years=3,
        compare_watchlist=False,
        include_closed=True,
        data_signature="price-signature-v3",
    )
    assert loaded is None


def test_backtest_cache_key_differs_when_quarantine_reentry_enabled(tmp_path):
    from performance.stage4_backtest import (
        backtest_cache_key,
        load_backtest_result,
        save_backtest_result,
    )

    key_off = backtest_cache_key(person_id=42, years=5, enable_quarantine_reentry=False)
    key_on = backtest_cache_key(person_id=42, years=5, enable_quarantine_reentry=True)
    assert key_on != key_off

    result = {"scorecard": {"final_net_value": 321.0}}
    saved = save_backtest_result(
        result,
        cache_dir=tmp_path,
        person_id=42,
        years=5,
        enable_quarantine_reentry=True,
        data_signature="price-signature-v4",
    )
    assert saved == tmp_path / f"backtest_{key_on}.json"

    assert load_backtest_result(
        tmp_path,
        person_id=42,
        years=5,
        enable_quarantine_reentry=True,
        data_signature="price-signature-v4",
    ) == result


def test_backtest_cache_key_includes_market_cap_slab_controls_and_overrides():
    from performance.stage4_backtest import backtest_cache_key

    baseline = backtest_cache_key(years=5)
    changed_large_slab = backtest_cache_key(
        years=5, large_cap_min_trim_weight=0.13
    )
    changed_small_slab = backtest_cache_key(
        years=5, mid_small_cap_trim_target_floor_weight=0.06
    )
    changed_cooldown = backtest_cache_key(years=5, trim_cooldown_days=60)
    disabled_trim = backtest_cache_key(years=5, trim_enabled=False)
    changed_override = backtest_cache_key(
        years=5, market_cap_overrides={"INE000000001": "Large Cap"}
    )
    assert len({
        baseline, changed_large_slab, changed_small_slab,
        changed_cooldown, disabled_trim, changed_override,
    }) == 6
