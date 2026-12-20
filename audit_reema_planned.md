# REEMA (person_id=3) BUY-PRICE / CORPORATE-ACTION AUDIT PLAN (read-only)

## Sources
- Transaction source: `/Users/anmol/Downloads/8500375196_PortFolioEqtAll.csv` (1,531 data rows; header has trailing `Unnamed: 14` to drop)
- Broker holdings target: `data/portfolio/reema/8500375196_PortFolioEqtSummary.xls` and `...Summary (2).xls` (TSV: Stock Symbol, Company Name, ISIN Code, Qty, Average Cost Price, ...) — referred to in task as `8500375196_Eqportfolio (1).xls`
- Read-only reference (no writes): `data/xirr.sqlite3` tables `people`, `transactions`, `recon_adjustment` for person_id=3

## Steps (no mutation of sqlite or recon_adjustment)
1. Load CSV, drop Unnamed: 14, parse `Transaction Date` as dd-Mon-YYYY, sort by (date, action, ISIN)
2. Per-symbol FIFO: remaining qty + avg cost — (a) ex-charges (price only), (b) all-in (price + brokerage + transaction charges + stamp duty)
3. Compare 22 stocks vs broker holdings target (both Summary versions + recon_adjustment broker column)
4. Deep-dive RELIANCE/RELIND (+2.69), NESCO (+5.64), CAPLIPOINT/CAPPOI (+10.46) drift: charge-basis / lot-rounding / unrecorded corporate action
5. Exact-fingerprint duplicate pairs (HCLTEC, CAPPOI, NESCO, BAJFI x2)
6. Verify the 7 recorded corporate actions + scan remaining 14 symbols for demerger/split/merger rows
7. Recon_adjustment disposition recommendation (keep/resolve/prune) + full 22-stock comparison table — output only, NO DB write
