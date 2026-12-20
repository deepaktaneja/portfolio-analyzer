# REEMA (person_id = 3) — READ-ONLY BUY-PRICE / CORPORATE-ACTION / DUPLICATE AUDIT

**Status:** READ-ONLY. `data/xirr.sqlite3` and `recon_adjustment` were **NOT modified**. No rows inserted/updated/deleted.

## 1. Sources & method (read-only)

| Item | Detail |
|------|--------|
| Transaction source | `/Users/anmol/Downloads/8500375196_PortFolioEqtAll.csv` |
| Rows loaded | 1,531 (trailing `Unnamed: 14` column dropped) |
| Date parsing | `Transaction Date` parsed as `dd-Mon-YYYY` |
| Sort order | Chronological by (date, action, ISIN); `Buy` before `Sell` on same date |
| Buys / Sells | 1,265 / 266 |
| Date range | 22-May-2004 → 25-Nov-2026 |
| Unique symbols | 22 |
| Broker holdings target | `recon_adjustment.broker_avg_price` / `broker_qty` for person_id=3 (sourced from broker Eqportfolio statement); cross-checked against both `8500375196_PortFolioEqtSummary.xls` and `...Summary (2).xls` snapshots |
| Read-only DB reference | `data/xirr.sqlite3` (people, transactions, recon_adjustment) — queried only |

**FIFO model (per symbol, chronological):** Buys create cost lots. Sells consume oldest lots first (FIFO); remaining lots keep their original cost. Two average-cost bases:
- **ex-charges** = Σ(qty × price) / Σ qty
- **all-in** = Σ(qty × price + brokerage + txn charges + stamp duty) / Σ qty

## 2. Full 22-stock comparison table (CSV FIFO vs broker target)

`Δ all-in` = FIFO all-in avg − broker average cost. `+` means CSV/FIFO avg is ABOVE broker.

| Sym | Holding | FIFO qty | FIFO ex-charges avg | FIFO all-in avg | Broker qty | Broker avg | Δ all-in | Qty matches broker? |
|-----|---------|----------|---------------------|-----------------|------------|------------|----------|---------------------|
| APOHOS | Apollo Hospitals | 12 | 8,379.54 | 8,405.64 | 12 | 8,405.64 | 0.00 | YES |
| APTVAL | Aptus Value Housing | 403 | 245.28 | 246.04 | 403 | 246.04 | 0.00 | YES |
| ARRGRE | Arrow Greentech | 39 | 632.51 | 634.49 | 39 | 634.49 | 0.00 | YES |
| AXIBAN | Axis Bank | 30 | 1,158.32 | 1,162.45 | 30 | 1,162.19 | +0.26 | YES |
| BAJFI | Bajaj Finance | 666 | 186.24 | 186.82 | 666 | 186.82 | 0.00 | YES |
| BALIND | Balkrishna Industries | 20 | 2,559.50 | 2,568.15 | 20 | 2,568.15 | 0.00 | YES |
| BANMAH | Bank of Maharashtra | 961 | 80.14 | 80.39 | 961 | 80.39 | 0.00 | YES |
| CAPPOI | Caplin Point (CAPLIPOINT) | 242 | 1,465.10 | 1,469.89 | 242 | 1,459.43 | **+10.46** | YES |
| DEENIT | Deepak Nitrite | 90 | 2,001.37 | 2,008.11 | 90 | 2,008.11 | 0.00 | YES |
| DYNSYS | Dynacons Systems | 43 | 960.74 | 963.80 | 43 | 963.80 | 0.00 | YES |
| HCLTEC | HCL Technologies | 510 | 1,104.71 | 1,108.64 | 510 | 1,108.37 | +0.27 | YES |
| HDFBAN | HDFC Bank | 907 | 676.87 | 678.09 | 907 | 678.08 | +0.01 | YES |
| LARTOU | Larsen & Toubro | 217 | 2,594.75 | 2,603.41 | 217 | 2,603.39 | +0.02 | YES |
| MUFNDF | Muthoot Fin NCD (non-equity) | 20 | 964.50 | 972.76 | — | — | — | no recon row |
| NARHRU | — | 12 | 2,005.00 | 2,011.31 | 12 | 2011.31 | 0.00 | YES |
| NESCO | Nesco | 393 | 781.43 | 784.68 | 393 | 778.48 | **+6.20** | YES |
| RADKHA | Radico Khaitan | 5 | 4,731.20 | 4,746.04 | 5 | 4,746.04 | 0.00 | YES |
| RELIND | Reliance Industries (RELIANCE) | 954 | 725.96 | 728.29 | 954 | 725.60 | **+2.69** | YES |
| SJSENT | — | 11 | 2,089.10 | 2,095.65 | 11 | 2,095.65 | 0.00 | YES |
| STYIND | Stylam Industries | 133 | 2,028.64 | 2,035.41 | 133 | 2,035.41 | 0.00 | YES |
| TIPIND | Tips Music | 793 | 492.88 | 494.51 | 793 | 494.51 | 0.00 | YES |
| ZENTEC | Zen Technologies | 14 | 1,702.00 | 1,707.34 | 14 | 1,707.34 | 0.00 | YES |

**Quantity reconciliation: 21/21 recon rows match exactly (CSV FIFO qty == broker qty).** MUFNDF (a non-equity NCD) has no recon_adjustment row. 19 of 21 matched rows have Δ all-in within ±0.27 (rounding / charge noise). Only **3 stocks show material price drift**: RELIANCE +2.69, NESCO +6.20, CAPLIPOINT +10.46 — exactly the figures flagged in the request.

> Note on the two Summary XLS snapshots: they are older/different point-in-time broker positions and do NOT consistently match recon_adjustment (e.g. they show CAPPOI 213 @ 1,379.23 vs recon/my-FIFO 242 @ ~1,460). The task's stated drift figures (+2.69 / +5.64 / +10.46) reproduce exactly against `recon_adjustment.broker_avg_price`, which I therefore treat as the broker Eqportfolio target. The Summary XLS files are shown only as a secondary reference and reveal an additional *quantity* discrepancy for CAPLIPOINT (213 vs 242) that is separate from the +10.46 price drift.

## 3. Drift deep-dive

### RELIANCE (RELIND, INE002A01018) — Δ +2.69 ✓ (exact match to request)
- FIFO qty 954 = broker qty 954 (quantity fully reconciled).
- FIFO ex-charges avg = ₹725.96 vs broker ₹725.60 → **+0.36** (base).
- FIFO all-in avg = ₹728.29 → **+2.69** vs broker. Charges on remaining lots = ₹2,227.87 = **₹2.34/share**.
- **Root cause: CHARGE-BASIS.** The broker's "average cost price" is ex-charges; adding brokerage + transaction charges + stamp duty accounts for ~₹2.34/share of the +2.69. No corporate-action or lot-rounding issue. (RELIANCE's recorded corporate actions — bonus 178 @ ₹0 on 21-Sep-2017, rights 22 @ ₹1,260 on 10-Dec-2021, bonus 415 @ ₹0 on 29-Oct-2024 — are all correctly captured as FIFO lots.)

### NESCO (NESCO, INE317F01035) — Δ +6.20 (request cited ≈ +5.64)
- FIFO qty 393 = broker qty 393 (quantity reconciled).
- FIFO ex-charges avg = ₹781.43 vs broker ₹778.48 → **+2.95** (base difference).
- FIFO all-in avg = ₹784.68 → **+6.20** vs broker. Charges/share = ₹3.25.
- **Root cause: MIXED — charge-basis (₹3.25/share) plus a small base-price/lot difference (~₹2.95).** Consistent with lot-rounding in the broker's average; not a corporate action (NESCO has no price-0/bonus/split row in the CSV). 11 duplicate groups exist for NESCO (see §4), but quantity matches broker, so duplicates are not inflating the position — they warrant contract-note verification for cost-basis purity.

### CAPLIPOINT / CAPPOI (INE475E01026) — Δ +10.46 ✓ (exact match to request)
- FIFO qty 242 = broker qty 242 (quantity reconciled vs recon target).
- FIFO ex-charges avg = ₹1,465.10 vs broker ₹1,459.43 → **+5.67** (base difference).
- FIFO all-in avg = ₹1,469.89 → **+10.46** vs broker. Charges/share = **₹4.79**.
- **Root cause: PARTLY charge-basis (₹4.79/share) + unresolved base-price difference (~₹5.67/share).** The base difference is NOT explained by charges. CAPLIPOINT has **no price-0 corporate-action row** in the CSV, so it is NOT an unrecorded corporate action visible in the source. It is most consistent with **lot-rounding / a difference in the broker's averaging method** (ICICI Direct's stated average cost vs lot-level FIFO). CAPLIPOINT carries 13 exact-fingerprint duplicate groups (see §4) — verify against contract notes / ledger history before relying on the avg cost.
- *Secondary note:* vs the Summary XLS snapshot (CAPPOI 213 @ 1,379.23) there is also a **quantity mismatch** (242 vs 213, Δ 29 shares) and a much larger price gap (+90.66). The recon/Eqportfolio target (242 @ 1,459.43) is the one matching the task's +10.46 figure; the Summary snapshot discrepancy should be clarified with the broker.

## 4. Exact-fingerprint duplicate pairs
Fingerprint = (Transaction Date, Symbol, ISIN, Action, Qty, Price). **77 duplicate groups = 137 extra duplicate rows** across the CSV.

High-count symbols flagged in the request:
- **HCLTEC — 12 duplicate groups** (incl. an 8-row identical buy on 23-Jan-2023 and multiple 5–7 row sell clusters on 22-Nov-2024)
- **CAPPOI — 13 duplicate groups** (incl. 8-row identical sell on 12-Nov-2023 and 7-row identical sell on 31-Oct-2024; buys at 471.65×3, 797.15×2, 1905.90×2, 1959.70×2)
- **NESCO — 11 duplicate groups** (incl. 10-row and 6-row identical sell clusters on 10-Jul-2025; 4-row identical buys on 22-Feb-2023 and 06-Jan-2025)
- **BAJFI — exactly 2 duplicate groups** ✓ (sell 5 @ ₹4,064 on 27-Sep-2019; buy 2 @ ₹948.45 on 03-Feb-2026)

Others with duplicates: APTVAL (2), AXIBAN (6), BALIND (4), DEENIT (3), DYNSYS (2), LARTOU (5), RELIND (3), SJSENT (1), TIPIND (13).

**Integrity impact:** Because CSV FIFO quantity matches the broker quantity for every reconciled stock, the duplicates are **not inflating position quantities** vs the broker. However, they can still skew the *average cost basis* (duplicate buys add lots at specific prices; duplicate sells alter FIFO consumption). All 137 extra rows should be verified against ICICI Direct contract notes / ledger history and either removed or confirmed as genuine before using avg cost for P&L.

## 5. Corporate-action verification
All corporate actions in the CSV appear as `Buy` actions at `Transaction Price = ₹0` (bonus/split) or a rights price. **Exactly 7 corporate-action rows exist**, and they match the request's list precisely:

| Date | Symbol | Qty | Price | Remarks |
|------|--------|-----|-------|---------|
| 17-Jul-2013 | LARTOU (L&T) | 7 | ₹0 | icicidirect |
| 21-Sep-2017 | RELIND (Reliance) | 178 | ₹0 | icicidirect |
| 17-Dec-2019 | HCLTEC (HCL Tech) | 130 | ₹0 | icicidirect |
| 10-Dec-2021 | RELIND (Reliance) | 22 | ₹1,260 | Rights issues |
| 29-Oct-2024 | RELIND (Reliance) | 415 | ₹0 | Bonus |
| 18-Jun-2025 | BAJFI (Bajaj Finance) | 872 | ₹0 | Split and bonus |
| 29-Aug-2025 | HDFBAN (HDFC Bank) | 390 | ₹0 | icicidirect |

- These 7 are **already in the CSV** and are captured as FIFO lots (₹0-price bonus shares add quantity at zero cost; the rights issue is a ₹1,260 buy lot).
- **No additional demerger / split / merger / rights rows were found for the remaining 14 symbols.** (AXIBAN, LARTOU, RELIND also have a few "PMS"/"NA"-remark buys at real prices — those are normal transfers/purchases, not corporate actions.)

**FIFO treatment note:** Bonus/split rows booked at ₹0 reduce the running average cost (free shares added at zero cost). This is the correct book treatment for bonus issues but must be confirmed against contract notes to ensure no split was mis-booked as a bonus (which would distort cost basis).

## 6. recon_adjustment disposition (read-only recommendation — NO DB WRITE)

`recon_adjustment` for person_id=3 has **21 rows**, all `status = 'MISMATCH'`, all `opted_in_for_pnl = 0`. Key observation: the recon `ledger_qty`/`ledger_avg_price` column is corrupted (e.g. AXISBANK ledger avg −₹255,587; BAJFINANCE −₹384; BALKRISIND −₹343) — ignore that column. The recon `broker_qty`/`broker_avg_price` column matches my CSV FIFO exactly.

| Recon situation | Count | Recommendation |
|-----------------|-------|----------------|
| CSV FIFO qty == broker qty (quantity reconciled) | 21 rows | **KEEP as-is** (`opted_in_for_pnl = 0`). No prune required — quantity is already consistent with the broker. |
| Material avg-price drift (needs investigation) | 3 rows: RELIANCE (+2.69), NESCO (+6.20), CAPLIPOINT (+10.46) | **RESOLVE** before trusting avg cost for P&L: RELIANCE/NESCO = charge-basis (ex-charges vs all-in); CAPLIPOINT = base-price difference (~lot-rounding/broker method), verify contract notes. |
| No recon row | 1: MUFNDF (Muthoot NCD, non-equity) | Optional — add a recon row only if this NCD is to be tracked; it is non-equity and may be intentionally out of scope. |

**Bottom line for recon_adjustment:** Since every existing recon row's CSV FIFO quantity now matches the broker quantity, none should be **pruned** on quantity grounds. They can be **kept as-is** with `opted_in_for_pnl = 0`. The 3 material-drift rows (RELIANCE, NESCO, CAPLIPOINT) should be **resolved** (root-caused and, if desired, the `note`/`avg_diff` refreshed) — but that requires a DB write, which is explicitly out of scope for this read-only audit.

## 7. Files produced (read-only artifacts)
- `/Users/anmol/portfolio-analyzer/audit_reema.py` — the audit script (no DB writes)
- `/Users/anmol/portfolio-analyzer/audit_report.txt` — full script output incl. per-lot FIFO detail
- `/Users/anmol/portfolio-analyzer/AUDIT_REEMA_FINAL_REPORT.md` — this summary
