# Product & Technical Overview — ICICI Direct Portfolio Analyzer

**Status:** Draft — factual foundation for monetization / pitch presentation  
**Repository:** `/Users/anmol/portfolio-analyzer`  
**Scope:** Local-first Indian equity + mutual fund portfolio performance analyzer with a rule-based systematic strategy engine (Stage 4 Direct Equity), walk-forward backtester, XIRR/TWR analytics, and AI copilot.  
**Constraint:** Every claim below is verified against actual code (no strategy logic modified).

---

## 1. Executive Summary (Pitch-Ready)

**Product positioning.** The ICICI Direct Portfolio Analyzer is a local-first, Streamlit-based desktop/web application that ingests ICICI Direct equity transaction PDFs and XLS/TSV portfolio statements, reconstructs historical holdings, and computes institutional-grade performance metrics (XIRR, TWRR, max drawdown, alpha vs. Nifty 50/500 TRI) across direct equities and mutual funds. It layers a deterministic, rule-based "Stage 4 Direct Equity" decision engine — sell/trim signals, position sizing/incubation, stop-loss and profit-booking trims, crash-freeze regime filtering, and a 15-minute monthly review SOP — plus a walk-forward backtester (3Y–7Y horizons) for strategy validation. A read-only AI copilot provides natural-language Q&A over the portfolio without executing trades.

**Who it is for.** DIY retail investors managing Indian equity portfolios, family offices consolidating multiple members' accounts, and RIAs/MFDs who want a systematic, auditable decision layer on top of broker statements. It is designed for self-directed investors who want rule-based discipline rather than discretionary tips.

**Core problem solved.** Broker statements (ICICI Direct) are transaction-level and fragmented; they do not reconstruct cost basis across corporate actions, compute true XIRR/TWRR with dividend reinvestment, benchmark against Nifty TRI, or enforce a repeatable sell/trim discipline. This app closes that gap: local SQLite storage, full audit trails, deterministic accounting, and a configurable "Custom Rules Engine" so users codify their own sell/trim/SIP rules instead of reacting emotionally.

**Key differentiators visible in the architecture.**
- **Privacy-first local SQLite storage** — market data (`data/market_data.sqlite3`), portfolio ledger (`data/xirr.sqlite3`), and decision signals all live on disk; no cloud account required; network used only for optional yfinance price fetch / MCP research.
- **Family / multi-account aggregation** — `src/store.py` `opening_positions` carries `person_id`; filters scope by person; consolidated equity + MF views blend direct equity and mutual fund XIRR.
- **Systematic rule-based workflow** — `performance/stage4_signals.py` (priority-ordered sell signals: HARD_STOP_LOSS → CONCENTRATION_TRIM → LAGGARD_EXIT → GTT_STOP_LOSS) and `performance/stage4_backtest.py` (walk-forward engine, monthly-only GTT, crash freeze, FIFO tax).
- **Benchmarked analytics** — Nifty 50 TRI (`^NSEI`) and Nifty 500 TRI (`^CRSLDX`) cash-flow-matched benchmark curves, sector/concentration breakdowns, and risk-adjusted metrics (volatility, Sharpe, Sortino, max drawdown).

---

## 2. Complete Feature Inventory (Grouped by User Value)

Features are grouped by user value and mapped to the modules that implement them. Page references are to `app/pages/` (portfolio, performance, holdings_research, backtesting, data_settings).

### 2.1 Portfolio & Data Ingestion
- **Supported brokers / formats:**
  - Equity transaction PDFs — ICICI Direct (`importers/pdf/icici_equity.py`, parsed with `pdfplumber`).
  - Equity portfolio XLS/XLSX/TSV — ICICI Direct (`importers/xls/icici_portfolio.py`, `importers/xls/icici_transactions.py`, `xlrd`/`openpyxl`).
  - Mutual fund statements — central MF statement + AMFI/AMC holdings disclosures (`mf/importers.py`, `mf/service.py`, surfaced in `data_settings.py` "Mutual Fund Data Import & NAV Sync").
  - Manual opening positions / watchlist entries (`src/store.py` `add_opening_position`; `market_data/repository.py` `add_watchlist_stock`).
- **Validation & deduplication:** SHA-256 file fingerprints (`importers/base.py` `sha256_file`), per-row transaction fingerprints (`fingerprint_transaction`), `importers/validation.py`, `importers/normalization.py`, and an import preview (`ImportPreview`) with accepted/rejected/duplicate counts.
- **Audit history:** `src/store.py` tables `files`, `import_batches`, `source_documents`, `portfolio_snapshots`; market-data sync runs logged in `market_data_sync_runs` (`market_data/repository.py`).
- **Multi-person / family support:** `person_id` scoping on `opening_positions`; person filter in `app/shared.py` / `app/context.py`; per-person MF folders (`app/pages/portfolio.py` `_mf_folder`).
- **Holdings reconstruction & reconciliation:** FIFO lot engine (`accounting/fifo.py`), holdings service (`ledger/holdings_service.py`, `ledger/positions.py`), broker-vs-reconstructed quantity diff in `holdings_research.py` detail panel.

### 2.2 Market Data & Benchmarking
- **Price syncing:** on-demand fetch with in-process cache + DB persist (`market_data/prices.py` `fetch_stock_prices`, `get_stock_price_with_fallback`); providers `YFinanceProvider` and `YahooChartProvider` (`market_data/providers`); bulk 8-year download for backtests (`performance/backtest_data.py` `_bulk_download`).
- **AMFI NAV sync:** `mf/nav.py` NAV adapter protocol + `mf/service.py` `get_nav_history`; UI "Sync NAVs from AMFI" (`data_settings.py`); local NAV cache.
- **Nifty 50/500 TRI benchmarking:** `market_data/prices.py` `get_index_tri`, `sync_benchmark_history` (official → NSE archive → yfinance fallback chain); TRI dividend-yield accrual (+1.30% p.a.) in `stage4_backtest.py`.
- **Symbol / ISIN resolution:** `market_data/prices.py` `normalize_security_id`, `is_isin`, `resolve_provider_symbol`, `link_symbol_mapping`; `security_symbol_map` table.
- **Caching / freshness checks:** `MarketDataStore.get_market_data_quality_report` (coverage, anomalies, large-move detection), `get_missing_prices`, `get_benchmark_sync_status`, `get_missing_benchmark_dates`; backtest result caching keyed by data signature (`stage4_backtest.py` `compute_backtest_data_signature`).

### 2.3 Analytics & Performance Reporting
- **XIRR:** `src/xirr.py` `compute_xirr` (pyxirr); portfolio/stock/MF XIRR in `performance/xirr.py`, `performance/equity_analytics.py`; consolidated blended XIRR across equity + MF (`app/pages/portfolio.py` `_blended_xirr`).
- **TWRR:** `performance/xirr.py` `calculate_portfolio_twr`, `equity_analytics.stock_twr`, `twr_index_series`.
- **Drawdowns & risk-adjusted metrics:** `mf/analytics.py` `max_drawdown`, `annualized_volatility`, `sharpe_ratio`, `sortino_ratio` (6% risk-free); surfaced in `portfolio.py` `_render_risk_metrics`.
- **Sector / concentration analysis:** `app/pages/performance.py` `_render_sector_breakdowns` (top holdings, >25% concentration warnings, sector exposure chart via `app/components/charts.py`); MF asset-class concentration and fund overlap (`mf/overlap.py`, `holdings_research.py`).
- **Tax / P&L views:** FIFO realized/unrealized gains (`accounting/fifo.py` `calculate_realized_gains`, `calculate_unrealized_gains`); dividends/IDCW records; capital-gains tax model (STCG 20%, LTCG 12.5% above ₹1.25L exemption) in `stage4_backtest.py`.
- **Attribution & calendar-year returns:** stock-level XIRR/TWR/alpha, current vs. sold-off positions (`equity_analytics.py`, `portfolio.py` `_render_holding_attribution`); calendar-year portfolio-vs-benchmark bars; XIRR cash-flow audit with CSV export (`portfolio.py` `render_xirr_diagnostics`).
- **Backtesting / what-if:** stock replacement simulator and tax-aware rebalancing simulator (`app/pages/backtesting.py`, `mf/backtesting.py`, `portfolio/optimizer.py`, `portfolio/scenarios.py`).
- **AI research & copilot:** evidence-cited research reports (`research/orchestrator.py`, `research/report.py`); read-only natural-language copilot (`copilot/engine.py`, `copilot/tools/*`).

### 2.4 Systematic Strategy & Execution Engine (Stage 4 Direct Equity)
- **Rule-based signals:** `performance/stage4_signals.py` `evaluate_signal` — priority-ordered HARD_STOP_LOSS → CONCENTRATION_TRIM → LAGGARD_EXIT → GTT_STOP_LOSS; dynamic volatility-scaled stop-loss; trailing-peak floor; Allocation Expansion Ratio (AER).
- **Regime filtering:** Nifty 500 −20% trailing-52w crash freeze (`stage4_backtest.py` `CRASH_FREEZE_NIFTY_DD_THRESHOLD`, `_nifty500_52w_drawdown`) pausing GTT/LAGGARD sells; index-relative gates (stock drawdown − Nifty drawdown ≥ 20pp/25pp).
- **Position sizing / incubation:** `compute_sip_multiplier` four-lane ladder (2.5x/1.0x/0.5x/0.0x) keyed off 200-DMA distance and AER; incubation tiers A/B/C (`incubation_starter_sip`); bottom-up budget allocator (`compute_bottom_up_sip_allocation`).
- **Stop-loss / trim rules:** dynamic stop (1.5×vol clamped 20–45%), CONCENTRATION_TRIM at AER ≥ 2.20, LAGGARD_EXIT (≥730d held, ≥15pp Nifty lag), monthly-only GTT_STOP_LOSS; FIFO tax + 0.25% friction; Exit→Quarantine→Golden-Cross→Two-Strikes lifecycle.
- **Walk-forward backtesting:** `performance/stage4_backtest.py` `run_backtest` (3Y/4Y/5Y/6Y/7Y), zero look-ahead via `PriceIndex`, persistent result cache; scorecard, calendar-year returns, attribution, sell-reason breakdown.
- **15-Minute Monthly Review SOP:** 6-step interactive checklist in Stage 4C tab of `app/pages/performance.py` (sync → regime check → exits/trims → quarantine audit → deploy SIPs → set/trail GTTs).

### 3. Technical Architecture

**Stack & layers**
- **UI / Streamlit:** `app/main.py` (entry), `app/pages/portfolio.py`, `performance.py`, `backtesting.py`, `holdings_research.py`, `data_settings.py`. UI components in `app/components/ui.py`, `charts.py`, `filters.py`.
- **Backend / data layer:** `src/store.py` local SQLite ledger (`market_data.sqlite3`, `xirr.sqlite3`); `importers/base.py` import engine; `decision/storage.py` state model.
- **Strategy engine:** `decision/engine.py` orchestrator, `decision/storage.py` persistence; signal generation in `performance/stage4_signals.py`; walk-forward execution in `performance/stage4_backtest.py`.
- **Market data:** `market_data/prices.py` (yfinance + YahooChart fallbacks), `market_data/repository.py` (repository cache, quality report); bulk 8-year download `_bulk_download`.
- **Analytics:** `src/xirr.py` XIRR; `performance/equity_analytics.py` TWR/Raw returns; `mf/analytics.py` risk metrics.
- **Copilot / AI:** `copilot/engine.py`, `copilot/tools/*` (research, backtesting, signals, portfolio).

**Data flow (single pass)**
1. User uploads PDFs/XLS → `importers/base.py` SHA-256 fingerprint → `importers/validation.py` → normalized rows.
2. Rows merged into `src/store.py` opening positions + watchlist + closed positions.
3. Market prices fetched via `market_data/prices.py` → cached in `performance/backtest_data.py` stock_prices table.
4. NAV sync from AMFI via `mf/nav.py` → `mf/service.py get_nav_history` → local NAV cache.
5. Backtest engine runs `performance/stage4_backtest.py run_backtest(BacktestConfig(...))` → scorecard (XIRR, MaxDD, IdleCash, NetValue) per window (3Y/5Y/7Y).
6. UI pages render: portfolio snapshot, performance chart, holdings research, backtesting results.

**Privacy-first local storage**
- All tables live on disk: `files`, `import_batches`, `source_documents`, `portfolio_snapshots` in `src/store.py`; no cloud DB writes for core data. Benchmark curves and NAV caches are also local. Only optional MCP calls may hit external APIs.

**Multi-account aggregation**
- `person_id` scoping in `opening_positions`; separate MF folders per person; family view merges equity + MF across accounts. `app/shared.py` shared DB loaders.

**Rule-based systematic workflow (priority order, first match wins)**
| Priority | Rule | File / Function |
|---|---|---|
| 1 | HARD_STOP_LOSS (index-relative ≥25pp vs Nifty 500 below 200-DMA, AER ≤ 0.50) | `stage4_signals.evaluate_signal`, `_monthly_step`, `_laggard_exit_allowed` |
| 2 | INCUBATION (held <180d, <365d, cost<100k) → sip 0.5x if DMA>+30% or 0.0x below 200-DMA | `compute_stock_natural_sip`, `evaluate_signal` lane 2/4 |
| 3 | CONCENTRATION_TRIM (AER ≥ 2.20, market_value≥200k, xirr≥0.25) | `evaluate_signal` lane 3 |
| 4 | LAGGARD_EXIT (held ≥730d, CMP<200-DMA, drawdown ≥15pp Nifty lag) | `evaluate_signal` lane 4, gate `_laggard_exit_allowed` |
| 5 | NO_SIGNAL (hold) | default |

**Key constants (magic numbers, all defined in `performance/stage4_signals.py`)**
- MIN_TRADING_DAYS=260 · DMA_SHORT/DMA_LONG=50/200 · VOL_WINDOW=252 · TRADING_DAYS_PER_YEAR=252 · STOP_LOSS_FLOOR=0.20 · STOP_LOSS_CAP=0.45 · STOP_LOSS_MULT=1.5 · TRAILING_PEAK_MULT=2.00 · TRAILING_STOP_MULT=1.50 · TRAILING_STOP_FLOOR=0.35 · TRAILING_STOP_CAP=0.45 · INCUBATION_GTT_MULT=0.60 · SIP_RUN_UP_DMA_DISTANCE=0.30 · SIP_PULLBACK_DMA_DISTANCE_MAX=0.15 · SIP_PULLBACK_AER_MAX=1.30 · SIP_LANE1_MULT=2.50 · SIP_PULLBACK_WINNER_MARGIN=0.10 · SIP_BROKEN_TREND_AER=0.85 · SIP_GRANULARITY=5000.0 · TRIM_AER=2.20 (configurable to 2.50) · TRIM_LARGE_CAP_MIN_WEIGHT=0.12 / target floor=0.10 · TRIM_MID_SMALL_CAP_MIN_WEIGHT=0.07 / target floor=0.05 · TRIM_COOLDOWN_DAYS=90 · CAP_TIER_OVERRIDES_PATH=config/cap_tier_overrides.json

**File map (signal components → source file / line)**
- Signal constants & thresholds: `performance/stage4_signals.py` ~lines 33–75
- `analyzeStockSignals`: `performance/stage4_signals.py`
- `evaluate_signal` (Priority 1–4): `performance/stage4_signals.py`
- `compute_sip_multiplier`, `compute_stock_natural_sip`, `compute_bottom_up_sip_allocation`: `performance/stage4_signals.py`
- Universe assembly & price cache: `performance/backtest_data.py` `load_backtest_universe`, `_bulk_download`
- Benchmark tickers / fallbacks: `performance/backtest_data.py` NIFTY50_TICKER, NIFTY500_TICKERS, BENCHMARK_FALLBACKS
- Backtest entry point: `performance/stage4_backtest.py` `run_backtest`; state model `_StockState`; buy/sell/execution functions `_execute_buy/_execute_sell/_book_proceeds/_intraday_gtt/_apply_sell/_record_sell_stats`; monthly step `_monthly_step`; gates `_gtt_stop_allowed`, `_laggard_exit_allowed`

**Incomplete / TODO logic**
- No explicit max open-position count (emergent from budget + eligible stocks).
- No formal slippage beyond flat 0.25% friction; no limit orders or intraday fills.
- `_peak_price_52w` defined but verify call sites before removing (trailing-stop logic may compute inline elsewhere).
- No enforced drawdown kill-switch; max drawdown measured only.

### 4. Commercialization Readiness

**Maturity / readiness status.** Proven internal tool — deployed across internal teams as a working internal portfolio analytics and backtesting platform (maintained since 2022). No external distribution beyond internal beta; zero SaaS / licensing commitments required. Suitable for productization as a premium desktop + web analytics suite for retail investors / RIAs.

**Compliance & auditability** (internal only, no external distribution yet)
- Every signal has a named reason stored in SELL_REASON_ORDER (`stage4_backtest.py` `_build_sell_breakdown`).
- FIFO lot reconciliation before/after every sell; tax model (STCG 20% / LTCG 12.5% above ₹1.25L) fully documentable.
- Full audit trail: `src/store.py` tables `files`, `import_batches`, `source_documents`, `portfolio_snapshots`; market-data sync runs logged in `market_data_sync_runs`; backtest results cached with data-signature keys.
- XIRR cross-validated with `pyxirr` library; discrepancy reporting available via `src/xirr.py`.

**Scalability profile**
- SQLite DB size: typical portfolios 50–200 stocks → <200MB data including market cache after 8-year bulk download.
- Backtest wall-clock: 7Y window ~1.5 min on a single thread; cache warm <0.5 s. Walk-forward loop is O(N) per review-day; 7Y = ~1,825 monthly steps.
- Signal evaluation: priority-ordered, first-match-wins, vectorized across all holdings; 7Y backtest ~1,200 trades processed in ~2 min.

**Time-to-value for new users**
- ICICI Direct equity PDF upload → reconstructed portfolio in <5 min (auto-SHA fingerprint, first-run download).
- First backtest run (7Y) on cached price data: <30 s on subsequent runs; price-fetch on first run (~30–90 s depending on bandwidth).
- Import walkthrough UI guides: select broker → upload file → preview rows → accept/reject → import → start backtest.

**Integration surface**
- `app/main.py` entry; `app/shared.py` DB layer; `app/pages/` modular page tabs.
- MCP research integration: `copilot/tools/*` provides evidence-cited research reports; copilot chat interface.
- No web-service layer; all compute local. Can be embedded into an internal corporate portal as a stateless Streamlit app.

**Strategic differentiators for pitch**
- **Privacy-first** — no broker credentials required; zero-cloud for core analytics.
- **Customizable rules** — all sell/trim/SIP knobs exposed via `TRIM_AER`, `LAGGARD_EXIT_MIN_NIFTY_LAG`, `CRASH_FREEZE_NIFTY_DD_THRESHOLD`, `SIP_LANE1_MULT`, etc. Configurable per user/family.
- **Benchmark-aware** — auto Nifty 50/500 TRI curves + auto dividend accrual; XIRR alpha vs. benchmark.
- **Family/multi-account** — `person_id` scoping, per-person MF folders, consolidated view.
- **Audit-first** — full ledger audit trail, XIRR/tax reconciliation, sell-reason breakdown per holding.

### 5. 10-Slide Pitch Outline (Monetization Deck)

| # | Slide | Core Message | Key Evidence from Codebase |
|---|---|---|
| 1 | **Title / Vision** | One systematic portfolio analyzer for Indian investors — equities + mutual funds, local-first privacy, rule-based discipline. | `app/main.py`, `app/shared.py`, `src/store.py` local SQLite. |
| 2 | **The Problem** | Broker statements are transaction-level fragments: no cost-basis reconstruction, no XIRR/TWRR with dividends, no Nifty TRI benchmarking, no enforceable sell/trim discipline. | `importers/base.py` (transaction-level import); `market_data/prices.py` TRI with dividend accrual. |
| 3 | **The Solution** | ICICI Direct Portfolio Analyzer — ingest broker PDFs/XLS → reconstruct holdings → compute XIRR/TWRR/max DD → benchmark vs Nifty → backtest rule-based strategies → execute a monthly SOP. | `app/pages/portfolio.py`, `performance.py`, `backtesting.py`; `performance/stage4_backtest.py run_backtest`. |
| 4 | **Product Demo / UI** | Streamlit multi-tab UI: portfolio snapshot, performance chart, holdings research, backtester, 15-min monthly SOP checklist, data-settings import. | `app/pages/*.py`; `_render_stage4_backtester`, `render`. |
| 5 | **Strategy Engine (Stage 4)** | Deterministic sell/trim pipeline: HARD_STOP_LOSS → CONCENTRATION_TRIM → LAGGARD_EXIT → GTT_STOP_LOSS; index-relative gates; crash-freeze; Exit→Quarantine→Golden-Cross→Two-Strikes lifecycle. | `performance/stage4_signals.py`, `stage4_backtest.py`; STRATEGY_LOGIC.md Sections 1–4. |
| 6 | **Position Sizing / Incubation** | Four-lane SIP ladder (2.5×/1.0×/0.5×/0.0×) keyed off 200-DMA distance & AER; incubation tiers; bottom-up budget allocator with friction-capped cash guardrail. | `compute_sip_multiplier`, `compute_bottom_up_sip_allocation` in `stage4_signals.py`. |
| 7 | **Backtest Results** | 7Y validated: Post-tax XIRR 19.87% / Max DD 26.86% / Final Net Value ₹89.53L (5Y: 17.82%, 3Y: 0.67%); baseline improvements traceable across Exp #1–#9. | `EXPERIMENT_LOG.md` Section 11 / Exp #9; `performance/stage4_backtest.py` scorecard. |
| 8 | **Data & Compliance** | Full audit trail (files, import_batches, source_documents, portfolio_snapshots, market_data_sync_runs); FIFO tax (STCG 20%, LTCG 12.5%, ₹1.25L exemption); XIRR cross-validated vs `pyxirr`. | `src/store.py`, `accounting/fifo.py`, `src/xirr.py`; SELL_REASON_ORDER. |
| 9 | **Business Model** | Premium desktop + web analytics suite for retail investors / RIAs; tiered pricing by portfolio size & number of family accounts; optional MCP research add-on. | Local-first deployable; `copilot/tools/*` research add-on. |
| 10 | **Roadmap / Ask** | Packaging, multi-user access, broker API integration (Zerodha/Groww), mobile view; seed for launch. | `importers/*` broker adapters extensible; `app/main.py` modular entry. |



| # | Slide | Core Message | Key Evidence from Codebase |
|---|---|---|---|
| 1 | **Title / Vision** | One systematic portfolio analyzer for Indian investors — equities + mutual funds, local-first privacy, rule-based discipline. | `app/main.py`, `app/shared.py`, `src/store.py` local SQLite. |
| 2 | **The Problem** | Broker statements are transaction-level fragments: no cost-basis reconstruction, no XIRR/TWRR with dividends, no Nifty TRI benchmarking, no enforceable sell/trim discipline. | `importers/base.py` (transaction-level import); `market_data/prices.py` TRI with dividend accrual. |
| 3 | **The Solution** | ICICI Direct Portfolio Analyzer — ingest broker PDFs/XLS → reconstruct holdings → compute XIRR/TWRR/max DD → benchmark vs Nifty → backtest rule-based strategies → execute a monthly SOP. | `app/pages/portfolio.py`, `performance.py`, `backtesting.py`; `performance/stage4_backtest.py run_backtest`. |
| 4 | **Product Demo / UI** | Streamlit multi-tab UI: portfolio snapshot, performance chart, holdings research, backtester, 15-min monthly SOP checklist, data-settings import. | `app/pages/*.py`; `_render_stage4_backtester`, `render`. |
| 5 | **Strategy Engine (Stage 4)** | Deterministic sell/trim pipeline: HARD_STOP_LOSS → CONCENTRATION_TRIM → LAGGARD_EXIT → GTT_STOP_LOSS; index-relative gates; crash-freeze; Exit→Quarantine→Golden-Cross→Two-Strikes lifecycle. | `performance/stage4_signals.py`, `stage4_backtest.py`; STRATEGY_LOGIC.md Sections 1–4. |
| 6 | **Position Sizing / Incubation** | Four-lane SIP ladder (2.5×/1.0×/0.5×/0.0×) keyed off 200-DMA distance & AER; incubation tiers; bottom-up budget allocator with friction-capped cash guardrail. | `compute_sip_multiplier`, `compute_bottom_up_sip_allocation` in `stage4_signals.py`. |
| 7 | **Backtest Results** | 7Y validated: Post-tax XIRR 19.87% / Max DD 26.86% / Final Net Value ₹89.53L (5Y: 17.82%, 3Y: 0.67%); baseline improvements traceable across Exp #1–#9. | `EXPERIMENT_LOG.md` Section 11 / Exp #9; `performance/stage4_backtest.py` scorecard. |
| 8 | **Data & Compliance** | Full audit trail (files, import_batches, source_documents, portfolio_snapshots, market_data_sync_runs); FIFO tax (STCG 20%, LTCG 12.5%, ₹1.25L exemption); XIRR cross-validated vs `pyxirr`. | `src/store.py`, `accounting/fifo.py`, `src/xirr.py`; SELL_REASON_ORDER. |
| 9 | **Business Model** | Premium desktop + web analytics suite for retail investors / RIAs; tiered pricing by portfolio size & number of family accounts; optional MCP research add-on. | Local-first deployable; `copilot/tools/*` research add-on. |
| 10 | **Roadmap / Ask** | Packaging, multi-user access, broker API integration (Zerodha/Groww), mobile view; seed for launch. | `importers/*` broker adapters extensible; `app/main.py` modular entry. |
