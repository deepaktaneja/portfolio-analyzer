# Mutual Funds (MF) Documentation

Scope: the Mutual Fund (MF) feature of the ICICI Direct Portfolio Analyzer —
statement import, holdings loading, NAV retrieval with local caching, FIFO unit
reconstruction, XIRR, risk analytics, overlap/look-through, explainable fund
quality, allocation backtesting, tax-aware rebalancing, and the "Mutual Funds"
page (page 3 of the Streamlit UI).

Design rules:

- Local-first: MF data comes from local files and one isolated SQLite DB
  (`data/mf_analytics.sqlite3` by default). Network (api.mfapi.in, mftool)
  is best-effort and failure-tolerant; the UI degrades to cached/offline data.
- Never invent data: NAVs, scheme holdings and fund metadata are loaded only
  from configured sources (AMFI/mfapi, mftool, AMFI portfolio files, MF
  Forecast API, user CSVs). Missing or stale disclosures are explicitly
  labelled (`missing` / `outdated`); schemes without live holdings data fall
  back to a clearly-labelled category estimate or are flagged missing.

## 1. What the MF feature does

The feature turns MF transactions, scheme holdings and NAVs into a
deterministic, per-scheme analytics context consumed by the app UI:

- **Statement import**: MF transactions (SIP, lump sum, redemption, switch
  in/out, STP, SWP, IDCW, dividend) are parsed from CSV/XLSX statement files
  found in a person-scoped folder (default `data/mf/<person>/`). Side values
  are normalised via `mf.importers.SIDE_ALIASES`; duplicates are removed via
  `mf.service.partition_new_mf_transactions` (duplicate key: trade date,
  scheme, folio, units, amount).
- **Scheme holdings & metadata**: from AMFI portfolio files
  (`mf.portfolio.find_amfi_portfolio_files`, `fetch_amfi_portfolios`,
  `refresh_scheme_holdings`) or the MF Forecast API
  (`MFForecastHoldingsProvider`, `fetch_api_holdings`, `refresh_all_holdings`);
  CSVs `holdings.csv` / `fund_holdings.csv` (scheme holdings) and
  `metadata.csv` / `fund_metadata.csv` (category, benchmark, expense ratios,
  AUM, manager) are auto-loaded from the folder.
- **NAV retrieval & cache**: via `MFDataService` with provider `mfapi`
  (free AMFI NAVs from `https://api.mfapi.in/mf/<scheme_code>`) or
  `mftool` (optional `mftool` package). History is cached in the
  `mf_nav_cache` table. Cache reads use `cached_nav_history` /
  `cached_scheme_codes`; network fetching is attempted only when
  `fetch_nav=True`. AMC product codes (e.g. `P8017`) are bridged to
  valuation codes (e.g. `8017`) by suffix.
- **Accounting & XIRR**: `mf.accounting.build_folio_units` reconstructs
  units per scheme (buys add, sells subtract, floored at 0; IDCW/dividends
  cause no unit change). FIFO cost basis (`_fifo_gains_for_scheme`,
  `get_scheme_fifo_lots`) gives realized gain = sale proceeds − FIFO cost of
  units sold; unrealized gain = current value (units × latest NAV) −
  remaining FIFO cost. XIRR is solved with `src.xirr.compute_xirr` on
  cashflows (buys negative, sells/dividends positive, terminal value at the
  end date). Scheme XIRR: `calculate_fund_xirr`; portfolio MF XIRR:
  `calculate_portfolio_mf_xirr`.
- **Risk analytics** per scheme NAV series (`mf.analytics.summarize_fund`):
  trailing returns for 1/3/5y, annualized volatility (252 trading days per
  year), max drawdown (negative fraction + peak/trough dates), Sharpe
  (6% risk-free), Sortino, downside capture / tracking error /
  rolling 1y consistency beat-rate vs benchmark, and 3y excess return vs
  benchmark.
- **Overlap & look-through**: `mf.overlap.pairwise_overlap` (Jaccard on
  stock ISINs, weight overlap), `overlap_matrix`, `flag_overlap`
  (flags pairs with weight overlap ≥ 25 or Jaccard ≥ 0.4);
  `look_through_exposure` (indirect share of each stock = sum over funds of
  fund portfolio weight% × stock weight%/100);
  `combine_with_direct_equity` merges the indirect MF exposure with direct
  equity weights; `sector_concentration`, `market_cap_concentration`,
  `asset_class_concentration`; `disclosure_status` labels each scheme's
  holdings as ok / missing / outdated (max age 45 days).
- **Quality assessment**: `mf.quality.assess_fund_quality` — weighted
  (weights: excess 0.30, sharpe 0.25, consistency 0.15, cost 0.15,
  concentration 0.10, stability 0.05), rule-based scores with explicit
  reasons, rating Strong ≥75 / Adequate ≥55 / Watch ≥40 / Review (or
  "Insufficient data"), flags and `requires_review`. Advisory only, never
  a redemption recommendation.
- **Backtesting**: stock replacement simulation
  (`simulate_stock_replacement`, `ReplacementResult`), backtest XIRR
  (`calculate_backtest_xirr`), terminal value (`calculate_terminal_value`),
  actual vs hypothetical comparison (`compare_portfolios`), consolidated
  MF XIRR (`calculate_portfolio_mf_xirr`), and allocation backtest
  (`backtest_allocation`).
- **Reports**: `mf.reports.scheme_holdings_report`,
  `scheme_xirr_report`, `portfolio_mf_report`, `reconciliation_report`
  (reconstructed vs reported units/holdings).

## 2. Where the code lives

| Path | Stage | Responsibility |
|---|---|---|
| `mf/importers.py` | 1 | MF statement detection (`detect_mf_statement`) and parsing (CSV/XLSX); side/column alias normalization (`SIDE_ALIASES`, `MF_COLUMN_ALIASES`) |
| `mf/service.py` | 1 | duplicate detection (`partition_new_mf_transactions`), folder scan (`_load_transactions_from_folder`), `load_mf_context` assembly |
| `mf/accounting.py` | 3/4 | FIFO units (`build_folio_units`), scheme/portfolio XIRR, invested/current value, realized/unrealized gains, FIFO lots (`get_scheme_fifo_lots`) |
| `mf/analytics.py` | 7 | NAV-series analytics: `to_series`, `periodic_returns`, `trailing_returns` (1/3/5y), `annualized_volatility`, `max_drawdown`, `sharpe_ratio`, `sortino_ratio`, `downside_capture`, `tracking_error`, `rolling_returns`, `performance_consistency`, `summarize_fund` |
| `mf/overlap.py` | 7 | `pairwise_overlap`, `overlap_matrix`, `flag_overlap`, `look_through_exposure`, `combine_with_direct_equity`, sector/market-cap/asset-class concentration, `disclosure_status` |
| `mf/quality.py` | 7 | `assess_fund_quality` (weighted rule-based, explainable) |
| `mf/backtesting.py` | 5 | `load_transaction_history`, `simulate_stock_replacement` (+`ReplacementResult`), backtest cashflows/XIRR, `calculate_terminal_value`, `calculate_realized_unrealized_gains`, `compare_portfolios`, `calculate_portfolio_mf_xirr`, `backtest_allocation` |
| `mf/portfolio.py` | 1 | AMFI portfolio file loading (`find_amfi_portfolio_files`, `fetch_amfi_portfolios`, `refresh_scheme_holdings`), MF Forecast API holdings provider (`MFForecastHoldingsProvider`, `fetch_api_holdings`, `refresh_all_holdings`) |
| `mf/data.py` | 7 | NAV providers (`MFAPINavProvider`, `MftoolNavProvider`), `MFDataService` cache coordination, scheme-holdings and fund-metadata CSV loaders/savers |
| `mf/nav.py` | 3 | `MFNavAdapter` protocol, `ManualCsvNavAdapter`, `create_nav_adapter` factory |
| `mf/allocation.py` | 7 | `classify_scheme`, `allocation_report`, `concentration_report` |
| `mf/reports.py` | 4 | `scheme_holdings_report`, `scheme_xirr_report`, `portfolio_mf_report`, `reconciliation_report` |
| `src/mf/lookthrough.py` | 7 | per-scheme look-through allocation from disclosed holdings (API/AMFI sources), category fallback, `compute_look_through`, `fetch_scheme_allocations` with local cache |
| `models/mf.py` | 3 | ORM: `MFScheme`, `MFPlan`, `MFNav`, `MFTransaction`, `MFPortfolio` |
| `models/mf_analytics.py` | 7 | isolated analytics engine: `MFNavCache`, `MFSchemeHolding`, `MFFundMeta`, engine/session helpers |
| `app/mf_ui.py` | 7 | cached MF context loading, direct-equity weight extraction, combined exposure view, scheme table flattening |
| `app/pages/holdings_research.py` | 7 | the Mutual Funds page (UI) |

## 3. Data flow

1. Scope: the page is scoped by the selected Person / Family filter; the MF
   folder is `data/mf` or `data/mf/<person-slug>`.
2. Transactions: every `.csv`/`.xlsx`/`.xls` file under the folder is parsed
   with `parse_mf_statement`; rows are deduped with
   `partition_new_mf_transactions` (key: trade date, scheme, folio, units,
   amount).
3. Holdings & metadata: AMFI portfolio files and/or the MF Forecast API
   refresh scheme holdings; CSVs `holdings.csv` / `fund_holdings.csv` and
   `metadata.csv` / `fund_metadata.csv` in the folder are loaded into the
   analytics DB.
4. NAVs: for each scheme code, NAV history is read from the cache
   (`MFDataService.cached_nav_history`) or fetched (provider `mfapi` by
   default, `mftool` if installed); NAV fetching is attempted only when
   `fetch_nav=True`. AMC product codes are bridged to valuation codes by
   suffix when needed.
5. Context: `build_mf_context(...)` (from `mf.service`) assembles
   per-scheme rows (units, NAV, current value, invested, XIRR, analytics
   summary), totals, overlap matrix, indirect exposure, combined exposure
   (indirect + direct equity), sector/market-cap/asset-class
   concentration, quality rows and disclosure status.
6. The page consumes the context through `app.mf_ui.get_mf_context`
   (cached per session) and reads bucket overrides from the analytics DB.

## 4. Storage

`models/mf.py` (main DB, ORM models): `MFScheme` (`mf_schemes`, natural
key `scheme_code`), `MFPlan`, `MFNav`, `MFTransaction` (scheme/plan/portfolio
links, trade date, side, units, nav, amount, source file, fingerprint) and
`MFPortfolio` (scopes transactions per equity portfolio and scheme).

`models/mf_analytics.py` (isolated analytics DB, default
`data/mf_analytics.sqlite3`, self-provisioning schema):

- `mf_nav_cache`: one row per (scheme_code, as_of_date) with `nav`,
  `source`, `provider`, `fetched_at`.
- `mf_scheme_holdings`: disclosed stock holdings per (scheme_code,
  as_of_date) — stock ISIN, name, weight %, sector, market cap, source.
- `mf_fund_metadata`: per scheme_code: name, fund house, category,
  benchmark, expense ratio (regular/direct), AUM, manager, as_of date,
  source.
- `mf_bucket_override`: manual bucket overrides (scheme_code PK, bucket,
  source, updated_at) used by the MF page.

## 5. Benchmark XIRR (PME) & Alpha

Each held scheme can be benchmarked against a market index using a **Public Market Equivalent (PME)** calculation in `src/mf/personal_performance.py`:

- `personal_benchmark_xirr(txs, benchmark_series, as_of_date)` — computes the XIRR of the scheme's own transaction cashflows (same dates/amounts as the scheme XIRR) but valued at the **benchmark index TRI level** instead of the scheme's NAV. This answers: *"what return would I have earned if I had invested the same amounts at the same times into this index instead?"*
- `personal_benchmark_xirr_for_scheme(txs, series, benchmark_series, as_of_date)` — returns `(benchmark_xirr, alpha)` where `alpha = scheme_xirr − benchmark_xirr`.
- `portfolio_benchmark_xirr(...)` — consolidates all schemes into one pooled PME benchmark XIRR; falls back to `NIFTY500TRI` when no scheme-level benchmark produced flows.

### Benchmark index mapping (`BUCKET_BENCHMARK_INDEX`)

| Bucket | Benchmark index IDs (tried in order) |
|---|---|
| Large Cap | NIFTY50TRI → NIFTY100TRI |
| Mid Cap | NIFTYMIDCAP150TRI → NIFTY500TRI |
| Small Cap | NIFTYSMALLCAP250TRI → NIFTY500TRI |
| Flexi Cap | NIFTY50TRI → NIFTY500TRI → NIFTY100TRI |
| Hybrid | NIFTY50TRI → NIFTY500TRI |
| International | NASDAQ100TRI → NIFTY500TRI |
| Debt | *(none)* → flat **6.5%** benchmark XIRR |
| Arbitrage | *(none)* → flat **6.5%** benchmark XIRR |

Index series are loaded from `data/market_data.sqlite3` (`index_tri` table) via `_load_index_series()` / `load_benchmark_series()`. `NASDAQ100TRI` is not currently in the DB, so International funds fall back to `NIFTY500TRI`.

### Debt / Arbitrage flat benchmark

Debt and Arbitrage buckets have no index benchmark ID configured, so their benchmark XIRR is **hardcoded to 6.5%** regardless of cashflows — no index lookup or PME calculation is performed. This value is applied directly in the UI call site (`app/pages/holdings_research.py`) and bypasses `personal_benchmark_xirr()`.

### Switch / STP treatment

- **Scheme-level XIRR** (`personal_since_inception_xirr`, shown in the MF page table): SWITCH_IN/STP_IN are treated as money *into* the scheme (external outflow for the investor), SWITCH_OUT/STP_OUT as money *out of* the scheme (external inflow for the investor). These are *not* cancelled at scheme level — they are real external cashflows for an individual fund.
- **Portfolio-level XIRR** (`portfolio_since_inception_xirr`, `compute_mf_active_xirr`, `compute_canonical_mf_summary`): switches remain internal recycled capital (switch-out of fund A = switch-in to fund B, they cancel).
- **Bucket-level XIRR** (Equity/Debt XIRR): switches are external at bucket level (relabeled SWITCH_IN→PURCHASE, SWITCH_OUT→REDEMPTION).

### Tenure gate

`personal_benchmark_xirr()` no longer suppresses results for holdings under 365 days (`MIN_HOLDING_DAYS` check removed) — benchmark XIRR is computed whenever transactions and benchmark data exist, consistent with `personal_since_inception_xirr()` which has no tenure gate.

## 6. Modules

### `mf/importers.py`

Statement detection and parsing:

- `detect_mf_statement(path)` / `is_mf_statement(path)` — heuristic
  detection (filename keywords like mf/mutual/cas/mfcentral/nav, or
  required columns: date + scheme code/name, units or nav).
- `parse_mf_statement(path)` — returns `(rows, ...)` normalised
  transaction dicts for CSV/XLSX (and other supported) statement files.
- `SIDE_ALIASES` maps many statement side labels to canonical sides
  (SIP, PURCHASE, REDEMPTION, SWITCH_IN, SWITCH_OUT, STP, SWP, IDCW,
  DIVIDEND, ...).
- `MF_COLUMN_ALIASES` maps many column labels to canonical fields
  (scheme_code, scheme_name, trade_date, side, units, nav, amount). Note
  `type` is intentionally not a side alias (AMC statements have a
  separate Type column); `unit_balance` / `nav_date` are not trade fields,
  so a current-valuation statement is never mistaken for a transaction
  statement.

### `mf/service.py`

- `partition_new_mf_transactions(rows, existing_rows=None,
  exclude_source_file=None)` — splits rows into new and duplicate rows
  using the normalized key (trade date, scheme, folio, units, amount).
- `_load_transactions_from_folder(folder)` — parses `.csv`/`.xlsx`/`.xls`
  files under the folder (sorted) and dedupes.
- `load_mf_context(folder="data/mf", fetch_nav=False, provider="mfapi",
  direct_holdings=None, end_date=None)` — loads statements, holdings,
  metadata and NAVs (cache or network) and assembles the full context via
  `build_mf_context`; sets `has_mf_data` and `scheme_codes`.

### `mf/accounting.py`

- `build_folio_units(transactions)` — reconstruct unit holdings per
  scheme: BUY sides add units, SELL sides subtract (floored at 0); IDCW /
  dividend sides cause no unit change.
- `build_fund_cashflows(transactions, end_date, nav_at_end)` — XIRR cashflows:
  buys negative, sells and dividends positive, plus terminal value
  (remaining units × NAV) at `end_date`.
- `calculate_fund_xirr(transactions, end_date, nav_at_end=None)` — scheme
  XIRR (returns dict with xirr etc.).
- `calculate_portfolio_mf_xirr(portfolio_transactions, end_date,
  nav_data_by_scheme)` — consolidated MF portfolio XIRR (the
  backtesting variant of the same function additionally accepts
  brokerage/taxes parameters).
- `calculate_invested_amount(transactions)` and
  `calculate_current_value(units, nav)`.
- `_fifo_gains_for_scheme(transactions, sid)` — FIFO cost basis per
  scheme: realized = sale proceeds − FIFO cost of units sold;
  remaining units/cost are the open lots.
- `calculate_realized_unrealized_gains(transactions, nav_data)` — per
  scheme dict with units, nav, current_value, invested, redeemed,
  realized_gain, unrealized_gain, remaining_cost.
- `get_scheme_fifo_lots(transactions, scheme_code, as_of_date=None)` —
  open FIFO lots as of a date: each `{units, cost, unit_cost, date,
  source}`, oldest first.

### `mf/analytics.py`

Pure, deterministic NAV-series analytics (no accounting/ledger logic; NAV
series are `(date_str, nav_float)` records):

- `to_series(records)` — normalise NAV records into `(date, nav)` pairs.
- `periodic_returns(series)`, `trailing_return(series, years)`,
  `trailing_returns(series, years_list=(1, 3, 5))` — trailing returns for
  1/3/5y (values may be `None` when the window has too few observations).
- `annualized_volatility(returns, periods_per_year=252)` — annualized
  volatility (252 trading days per year by default).
- `max_drawdown(series)` — peak-to-trough drawdown as a negative fraction,
  with peak/trough dates.
- `sharpe_ratio(returns, risk_free_annual=0.06)` and
  `sortino_ratio(returns, risk_free_annual=0.06)` — annualized ratios
  (volatility/Sortino over downside deviation).
- `downside_capture(fund_returns, bench_returns)` — fund's average return in
  benchmark-down periods ÷ benchmark's average down return.
- `tracking_error(fund_returns, bench_returns, periods_per_year=252)` —
  annualized std of active (fund − benchmark) returns.
- `rolling_returns(series, window_years=1.0)` — annualized rolling returns.
- `performance_consistency(fund, bench, window_years=1.0)` — fraction of
  rolling windows where the fund beat the benchmark.
- `summarize_fund(nav_records, benchmark_records=None,
  risk_free_annual=0.06)` — full deterministic summary dict:
  `observations`, `start_date`, `end_date`, `trailing_returns`,
  `annualized_volatility`, `max_drawdown`, `sharpe_ratio`,
  `sortino_ratio`; with a benchmark it also adds `downside_capture`,
  `tracking_error`, `performance_consistency_1y`, `benchmark_trailing_returns`
  and `excess_3y` (3y fund return − 3y benchmark return).

### `mf/overlap.py`

Overlap and look-through of MF scheme holdings:

- `pairwise_overlap(holdings_a, holdings_b)` — per scheme pair: `common_isins`,
  `common_count`, `jaccard` (|intersection|/|union| on stock ISINs) and
  `weight_overlap_pct` (sum of min(weight_a, weight_b) over common ISINs).
- `overlap_matrix(holdings_by_scheme)` — pairwise results for every scheme
  pair; `flag_overlap(pairs, weight_threshold=25.0,
  jaccard_threshold=0.4)` — flags pairs at/over the thresholds.
- `look_through_exposure(scheme_weights, holdings_by_scheme)` — indirect
  exposure per stock ISIN: `indirect_pct` = sum over funds of
  scheme portfolio weight% × stock weight%/100 (i.e. the share of the
  combined portfolio that each fund's holding puts in that stock).
- `combine_with_direct_equity(indirect, direct_holdings)` — merges
  indirect MF stock exposure with direct equity weights into one combined
  exposure list (each record carries total pct).
- `sector_concentration(exposure)`, `market_cap_concentration(exposure)`
  (aggregate by sector / market-cap bucket) and
  `asset_class_for_scheme(...)` / `asset_class_concentration(...)`
  (map schemes to Equity / Debt / Large Cap / Mid Cap / Small Cap /
  International fund and aggregate).
- `disclosure_status(holdings_by_scheme, as_of_by_scheme,
  max_age_days=45)` — per scheme: `ok` / `missing` / `outdated` with a
  reason.

### `mf/quality.py`

`assess_fund_quality(metrics)` — explainable, weighted, rule-based quality
assessment. Metrics keys (all optional): `scheme_code`, `scheme_name`,
`excess_3y`, `sharpe_ratio`, `performance_consistency_1y`, `expense_ratio`,
`overlap_max`, `max_drawdown`, `category`. Component weights:
excess 0.30, sharpe 0.25, consistency 0.15, cost 0.15, concentration 0.10,
stability 0.05. Output: `overall_score`, `rating` (Strong ≥75, Adequate
≥55, Watch ≥40, Review otherwise; "Insufficient data" when no component
scored), `components` (score + human-readable reason per component),
`reasons`, `flags` (e.g. underperforms benchmark over 3y, negative
Sharpe, high expense ratio ≥1.5, high overlap ≥40, ≥2 manager changes),
`requires_review`, and a disclaimer: "Advisory assessment only — not a
redemption recommendation."

### `mf/backtesting.py`

Backtesting and scenario engines (mostly dict-transaction based):

- `load_transaction_history(transactions, security_id)` /
  `get_transaction_history(...)` — fetch the transaction list for a
  security.
- `simulate_stock_replacement(transactions, security_id,
  replacement_security_id, replacement_date, is_full_replacement=True,
  selected_transaction_indices=None)` → `ReplacementResult`
  (`replaced_transactions`, `preserved_transactions`,
  `replacement_info`): replaces the original stock's transactions with
  equivalent purchases of the replacement security (same units/amounts,
  original purchase dates, replacement sale date).
- `build_backtest_cashflows(...)`, `calculate_backtest_xirr(transactions,
  end_date, price_lookup, include_terminal_value=True,
  include_dividends=True, brokerage=0, taxes=0)` — XIRR for a scenario;
  returns dict with xirr, annualized, cashflows, reason, total_invested,
  total_terminal, missing_data.
- `calculate_terminal_value(transactions, nav_data)` — terminal market
  value per security (units × NAV).
- `calculate_realized_unrealized_gains(transactions, nav_data)` —
  delegates to `mf.accounting` (FIFO).
- `compare_portfolios(original_transactions, hypothetical_transactions,
  end_date, price_lookup, nav_data_by_security, ...)` — actual vs
  hypothetical XIRR, terminal values, invested and gains differences.
- `calculate_portfolio_mf_xirr(portfolio_transactions, end_date,
  nav_data_by_security, brokerage=0, taxes=0)` — consolidated MF portfolio
  XIRR (flows + terminal values per scheme).
- `backtest_allocation(nav_series_by_code, weights, start_date, end_date,
  rebalance="monthly", base_value=100.0)` — rebalanced allocation
  simulation: `curve` (date/value equity curve), `kpis`
  (`cagr_pct`, `max_drawdown_pct`, `annualized_volatility_pct`,
  `sharpe_ratio`, `total_return_pct`), `calendar_returns` (year →
  calendar-year return %), plus `reason` / `missing_series` when inputs are
  unusable. `weights` map scheme_code → target weight (fractions summing
  to 1).

### `mf/portfolio.py`

- `find_amfi_portfolio_files(folder=None)`, `fetch_amfi_portfolios(sources=None)`,
  `refresh_scheme_holdings(sources=None)` — load AMFI portfolio files
  (scheme holdings rows).
- `MFForecastHoldingsProvider(api_key=None, timeout=20.0, base_url=None)`,
  `fetch_api_holdings(scheme_codes, provider=None)`,
  `refresh_scheme_holdings_from_api(scheme_codes, cache=None,
  provider=None)`, `refresh_all_holdings(scheme_codes, cache=None,
  provider=None)`, `normalize_api_holdings_payload(scheme_code, payload)` —
  live MF Forecast API holdings provider.
- `refresh_scheme_holdings_public(scheme_codes, cache=None)` — fetch
  look-through records for the given schemes via the public AMFI
  holdings browser API (`_fetch_from_public_holdings_api`, exposed
  here too); each fetched record is persisted with
  `source = SOURCE_API`. Arbitrage / Debt schemes are skipped.

### `mf/data.py`

NAV providers and cache coordination:

- `MFAPINavProvider` (name `"mfapi"`) — free AMFI NAVs via
  `https://api.mfapi.in/mf/<scheme_code>` (scheme_code = AMFI code);
  `get_nav_history(scheme_code)` and `get_scheme_details(scheme_code)`
  (scheme name, fund house, category; source `"mfapi"`).
- `MftoolNavProvider` (name `"mftool"`) — optional provider using the
  `mftool` package; returns `[]` when not installed.
- `MFDataService(provider="mfapi")` — coordinates providers with the cache:
  `cached_nav_history(scheme_code)`, `cached_scheme_codes()`,
  `get_nav_history(scheme_code, use_cache=...)` (fetches on demand when
  `use_cache=False`), and persists fetched NAVs to `mf_nav_cache`.
- `load_scheme_holdings_csv` / `load_scheme_holdings_from_store` /
  `save_scheme_holdings` — scheme stock-holding CSV loaders and store
  access (tables: `mf_scheme_holdings`).
- `load_fund_metadata_csv` / `save_fund_metadata` / `get_fund_metadata_map`
  — fund metadata CSV loaders and access (table: `mf_fund_metadata`).

### `mf/nav.py`

- `MFNavAdapter` protocol: `name`, `get_latest_nav(scheme_code,
  plan_type=None)`, `get_historical_nav(...)`, `refresh_cache(scheme_codes)`.
- `ManualCsvNavAdapter` (name `"manual_csv"`) and `create_nav_adapter(
  provider="manual")`.

### `mf/allocation.py`

- `classify_scheme(direct_regular, growth_idcw, scheme_name=None)` — name
  based classification: contains "gold" → Gold; contains "debt"/"liquid"/
  "gilt" → Debt; contains "hybrid"/"balanced" → Hybrid; otherwise Equity.
- `allocation_report(holdings_data, scheme_classifications=None)` —
  aggregate current values by scheme classification into
  `{total_value, allocation, missing_data, pct_sum}`.
- `concentration_report(holdings_data, top_n=5)` — top-N concentration
  report.

### `mf/reports.py`

- `scheme_holdings_report(transactions, nav_data, schemes=None)` —
  per-scheme holdings report (units, value, gains).
- `scheme_xirr_report(transactions_by_scheme, end_date, nav_data)` —
  per-scheme XIRR report.
- `portfolio_mf_report(portfolio_transactions, end_date,
  nav_data_by_scheme)` — consolidated MF portfolio report.
- `reconciliation_report(reconstructed, reported)` — compare
  reconstructed vs reported units/holdings.

### `src/mf/lookthrough.py`

Look-through allocation engine used by the MF page:

- Source constants: `SOURCE_API = "api_holdings"`,
  `SOURCE_AMFI = "amfi_file"`, `SOURCE_CATEGORY = "category_estimate"`.
- `fetch_scheme_allocations(codes, cache=None, loader=None,
  force_refresh=False)` — per scheme, allocation
  from live disclosed holdings (API/AMFI), with a rule-based category
  fallback (`scheme_allocation_from_category`) when no live holdings
  exist; results cached in a local SQLite DB.
  Cached records older than the disclosure staleness window
  (`_is_disclosure_stale`, 35 days by default) are treated as missing
  and re-fetched; `force_refresh=True` skips the cache entirely.
  ICICI/AMC product codes (e.g. `B292G`) are bridged to 6-digit AMFI
  scheme codes via `resolve_amfi_scheme_code`; the resolved AMFI code
  is the one passed to `_fetch_from_public_holdings_api`.
- `_is_disclosure_stale(as_of_date, max_age_days=35)` — True when the
  record's `as_of_date` is missing/unparseable or older than
  `max_age_days`.
- `_fetch_from_public_holdings_api(scheme_code, cache=None)` — query
  `https://fund-holdings-browser.vercel.app/api/amfi/{scheme_code}`
  via httpx (15s timeout); normalise alias keys
  (`isin`/`stock_isin`, `name`/`stock_name`, `weight_pct`/
  `pct_to_nav`/`weight`), compute the allocation via
  `scheme_allocation_from_holdings`, and persist the record with
  `source = SOURCE_API`. Returns `None` on network/HTTP errors or
  when no holdings are found.
- `is_debt_scheme(scheme_name=None, category=None)` / `is_arbitrage_scheme(...)`
  / `forced_debt_record(scheme_code)` / `arbitrage_debt_allocation()` /
  `debt_allocation` — Arbitrage / Debt schemes are always treated as
  strictly 100% Debt (`equity_pct=0`, `debt_pct=100`,
  `cash_other_pct=0`, all market-cap buckets 0) and never trigger the
  public holdings API or the local loader.
- `SchemeAllocationCache.is_stale(scheme_code)` — True when no record
  exists or the record is stale.
- `scheme_allocation_from_category(category, scheme_name)` — best-effort
  allocation from the SEBI category/name (never forces Debt/Hybrid funds
  into the Large Cap bucket). For Hybrid schemes the neutral cap
  split is scaled by the hybrid equity sleeve (e.g. a 65% Equity /
  35% Debt hybrid yields 32.5% Large Cap, 19.5% Mid Cap, 13.0% Small Cap).
- `compute_look_through(funds, weights=None)` — combines per-fund
  look-through data into per-fund records (equity/debt/cash pct,
  market-cap breakdown) and weighted totals
  (`equity_pct`, `debt_pct`, `cash_other_pct`, `large_cap_pct`,
  `mid_cap_pct`, `small_cap_pct`, `international_pct`). When
  `weights` is passed explicitly, funds with weight `0` or missing
  weights are treated as `0.0` and skipped (no equal-weight fallback).
- `resolve_amfi_scheme_code(code, scheme_name=None)` — resolve an
  ICICI/AMC product code (e.g. `B292G`) to a 6-digit AMFI scheme
  code. Lookup order: already-numeric codes, the SQLite mapping
  cache (`amfi_code_map` table in the look-through cache DB),
  the local stores (MFScheme / `mf_fund_metadata` / `mf_nav_cache`),
  then the public `https://api.mfapi.in/mf/search?q=<scheme_name>`
  API (plan tokens Direct/Regular/Growth/IDCW are matched).

## 7. The Mutual Funds page (page 3 · Mutual Funds)

The page (`app/pages/holdings_research.py`) renders a legacy summary block
first, then four tabs:

- **Legacy summary block** — "Mutual Funds" section with a period dropdown
  and period-scoped metrics: MF Value, Invested, Gain and MF XIRR
  (cost basis + latest NAV as of the period end).
- **Tab "1 · Current Allocation & Scheme XIRR"**:
  - bottom-of-page collapsible expander "Data Health & Manual Overrides"
    (collapsed by default). It contains the manual bucket
    overrides UI (correct any misclassified scheme; overrides persist
    in the analytics DB (`mf_bucket_override`) and take precedence
    over category metadata and keyword fallback) plus the
    "Refresh Holdings" button (to re-fetch from the MF Forecast API /
    AMFI file sources), the "Category estimates (no live holdings
    data) for: ..." caption and the "Source badges: ..." legend.
    Schemes with a zero balance (redeemed / switched-out funds) are
    excluded from the look-through data.
  - executive KPI summary strip (5 cards): Total Invested (Cost)
    (₹4.99 Cr with the exact Total Cost in the caption),
    Current Market Value (₹7.05 Cr), Total Unrealized Gain
    (+₹2.06 Cr, subtext: +₹2,05,97,357 (+41.3%)), Portfolio XIRR
    (subtext: Equity XIRR vs. Debt XIRR), and True Asset Split
    (Look-Through) (headline "73.6% Eq / 26.4% Debt");
  - asset-class donut charts with exactly two pie
    sets, each at cost and market value, both driven by the
    look-through weighted aggregation
    (Weighted Bucket % = SUM(scheme_weight × scheme bucket %),
    with scheme_weight = scheme invested (cost) or market value
    share; funds with 0% equity, e.g. arbitrage funds, are included):
    Set 1 = Equity and Debt (only slices > 0%; equity is the non-debt
    remainder, including cash/other; International is part of Equity and
    is not a top-level slice); Set 2 = Large, Mid, Small, International,
    normalized to sum to 100% of the Equity portion. Disclosed constituent
    caps are used when available; otherwise the scheme mandate is the
    fallback (Flexi Cap / Contra and unresolved domestic equity default to
    Large Cap). Unknown ISINs are never treated as International solely
    because of their prefix. The ICICI Prudential NASDAQ 100 fund is treated
    as 100% International at cost and market value.
  - unified master holdings & XIRR table (horizontal segmented filter
    pills: All, Large Cap, Mid Cap, Small Cap, Hybrid, International,
    Debt, Arbitrage, Unmapped; show nil-holding funds toggle).
    Columns: Scheme (clean name, no source badge), Bucket, Cost (₹),
    Market Value (₹), Unrealized P&L (₹ & %), Weight %, Scheme XIRR %,
    **Benchmark XIRR %** (PME vs the bucket's index — NIFTY50TRI for
    Large/Flexi/Hybrid, NIFTYMIDCAP150TRI for Mid Cap,
    NIFTYSMALLCAP250TRI for Small Cap, flat 6.5% for Debt/Arbitrage),
    **Alpha** (Scheme XIRR − Benchmark XIRR), Look-Through Split;
    column widths are set so Scheme XIRR %, Benchmark XIRR %, Alpha and
    Look-Through Split stay visible without horizontal scrolling.
    Plus a Total / Portfolio Weighted Average
    footer row that always reflects the full, unfiltered portfolio
    dataset (Total Cost ₹4,98,58,208; Total Market Value
    ₹7,04,55,565).
  - "2 · Personal Holding Performance, Calendar Returns & Risk
    Analytics" (strictly personal: every return, drawdown and
    risk ratio is computed only from the user's transaction
    ledger and daily NAVs for the dates the user actually held
    units; never from AMC/fund-house advertised returns).
    - 4 KPI cards: Portfolio Trailing XIRR (1Y / 3Y / 5Y),
      Portfolio Max Drawdown (Experienced), Portfolio Sharpe /
      Sortino and Portfolio Volatility (Annualized).
    - 3 sub-tabs (each with a Total / Portfolio top row,
      followed by the currently held schemes):
      "Trailing Personal XIRR (1Y–7Y)" (columns Scheme |
      Bucket | Weight % | Since Inception XIRR | 1Y/2Y/3Y/5Y/7Y
      XIRR; a horizon is "—" when the first purchase is after
      T0 = T − N years),
      "Calendar Year Returns (2020–2026 YTD)" (columns Scheme |
      Bucket | 2026 YTD … 2020; years with no holdings show "—";
      partial-year holdings are marked with *),
      "Drawdowns & Risk Ratios" (Holding Period selector
      All/3Y/1Y; columns Scheme | Bucket | Annualized Return |
      Volatility | Max Drawdown (with Peak → Trough dates) |
      Current Drawdown | Sharpe | Sortino).
    Implementation: `src/mf/personal_performance.py`.
  - all Rupee amounts use Indian comma notation with whole rupees
    (e.g. ₹1,40,20,896); KPI cards use the compact ₹1.40 Cr form;
    percentages use 1 decimal (or 2 for table weights).
- **Tab "2 · Target Allocation (AI)"** — investor profile inputs (age
  18–100, risk tolerance Conservative/Moderate/Aggressive, horizon
  3/5/7/10/15/20 years, target expected return % p.a.) and an "Ask AI
  for Recommended Allocation" button. Allocation numbers always come
  from a deterministic rule-based glide path: equity ≈ 110 − age
  (clamped to 20–90; +5 for horizon ≥ 10; −10 for horizon ≤ 3), debt =
  100 − equity; the risk profile splits equity across Large Cap /
  Mid Cap / Small Cap / International (Conservative 60/20/10/10,
  Moderate 50/25/15/10, Aggressive 40/30/20/10; Hybrid 0; debt = the
  remainder), then bucket weights are rescaled to total 100. The copilot
  LLM backend (when configured with an API key) only phrases the
  rationale; the figures stay rule-based and reproducible. The table
  shows current vs desired drift by bucket and mapped to the funds
  (target amounts share each bucket's target pro-rata by current MV).
- **Tab "3 · Interactive Allocation Backtester"**: tweak bucket weights
  (must total 100%); horizon 3Y/5Y/7Y/Max available (≈15y). Scheme NAV
  series come from the cache or index proxies (Large Cap →
  NIFTY100TRI/NIFTY50TRI; Mid Cap → NIFTYMIDCAP150TRI/NIFTY500TRI; Small
  Cap → NIFTYSMALLCAP250TRI; International/Debt → none). Scheme weights
  = bucket weight × within-bucket share (by market value).
  `backtest_allocation` with monthly rebalancing is run for the current
  and the tweaked allocation; the page shows a KPI comparison
  (CAGR, max drawdown, annualized volatility, Sharpe, total return),
  calendar-year returns, equity curve and drawdown figures, and a
  caption listing the index proxies used for schemes whose own cached
  NAV was too short for the window.
- **Tab "4 · Tax-Aware Rebalancing Plan (India FY 2026-27)"** — a
  read-only plan; nothing is executed:
  - **Step A** — zero-tax cash-flow rebalancing: enter a fresh
    investment budget; new money is routed into underweight buckets
    first (closes drift without selling a single unit).
  - **Step B** — tax-free LTCG harvesting: redeem units from
    overweight equity buckets while staying within the ₹1,250,000
    equity LTCG exemption per PAN this FY (₹0 tax within the
    exemption).
  - **Step C** — tax impact warnings per FIFO lot before any
    redemption (see section 7).

### Scheme buckets

`BUCKETS = ["Large Cap", "Mid Cap", "Small Cap", "Hybrid", "International",
"Debt"]`. A scheme is classified into a bucket by, in order: (1) manual
SQLite override, (2) scheme category metadata, (3) keyword rules on the
category/scheme name. Schemes that match no rule are returned as
unmapped and are labelled "Unmapped" in the UI — they are never silently
dumped into the "Large Cap" bucket. Domestic Nifty index funds
(Nifty 50 / 100 / 200 / 500 Index Fund) are keyword-matched to the
"Large Cap" bucket, and the look-through category fallback treats
them as 100% Large Cap (US/NASDAQ index funds remain "International").

## 8. Tax rules (FY 2026-27)

The tax-aware rebalancing plan (tab 4) and per-lot tax warnings follow
India FY 2026-27 rules:

- Equity MF: LTCG (holding > 12 months) taxed at 12.5% above the
  ₹1,250,000 equity LTCG exemption per PAN; STCG (holding ≤ 12 months)
  taxed at 20%.
- International MF: LTCG (holding > 24 months) taxed at 12.5% with no
  ₹1,250,000 exemption; ≤ 24 months taxed at slab.
- Debt MF: units acquired on/after 1 April 2023 taxed at slab (no
  indexation); pre-April-2023 units follow indexation LTCG rules.

Constants in the page: `LTCG_EXEMPTION = 1_250_000.0`,
`EQUITY_STCG_RATE = 0.20`, `INTL_LTCG_RATE = 0.125`,
`EQUITY_LTCG_RATE = 0.125`, `DEBT_POST_APRIL_2023 = date(2023, 4, 1)`.

## 9. Determinism and never-invented rules

- All MF analytics functions are pure/deterministic given the same
  inputs; no randomness is used anywhere in the MF engine.
- NAVs and scheme holdings are never invented: sources are
  api.mfapi.in / mftool (NAV), AMFI portfolio files, the MF Forecast
  API, or user CSVs. Missing or outdated disclosures are labelled
  (`missing` / `outdated`); schemes without live holdings data use a
  clearly-labelled category estimate or are flagged missing.
- The fund quality assessment is advisory only and never recommends
  redemption.
- Duplicate transactions are removed by normalized key; unit
  reconstruction floors at zero and uses FIFO cost basis.

## 10. Known limitations

- NAV fetching is best-effort: without network, only cached NAVs are
  available and schemes without cached NAVs show `nav_status = "missing"`.
- Schemes with no holdings data are flagged missing or use a
  category-estimate fallback (approximations only).
- Disclosure freshness matters: holdings older than 45 days are
  labelled `outdated`.
- Some backtests need NAV history (or index proxies) covering the
  selected horizon; otherwise the affected schemes are skipped and
  reported via `missing_series` / proxy notes.


