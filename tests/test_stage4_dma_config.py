from performance.stage4_backtest import BacktestConfig, backtest_cache_key


def test_stage4_config_defaults_and_cache_key():
    cfg = BacktestConfig()
    assert cfg.use_dma_filter is True
    assert cfg.crash_freeze_enabled is True
    assert cfg.incubation_enabled is True
    k_with_dma = backtest_cache_key(years=7, use_dma_filter=True)
    k_without_dma = backtest_cache_key(years=7, use_dma_filter=False)
    assert k_with_dma != k_without_dma
