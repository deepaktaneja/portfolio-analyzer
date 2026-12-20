# Strategy Playbook & Rulebook — Direct Equity

**Live parameters:** Unified concentration/run-up AER threshold `2.20x` (configurable; backtest example `2.50x`) · Vol Stop-Loss `1.5x` · Benchmark XIRR `12%` · Base Unit SIP `₹25,000` · Per-Stock SIP Cap `₹65,000` · Rounding Granularity `₹1,000` · Max Monthly Ceiling `₹5,00,000`

## 1. Core Philosophy & Monthly Cadence
* **Once-a-month review (~15 minutes)** before deploying monthly SIPs, driven by deterministic formulas computed locally from daily Adjusted Close prices—no manual stock bucketing or extra technical indicators (no RSI, MACD, ADX, Bollinger Bandwidth, or VIX overlays).
* **Final rounding convention:** Compute lane multipliers and any proportional monthly ceiling scale-down first, then snap every final allocation to exact **₹1,000 multiples** (`round_to_1000`), bounded by the **₹65,000** per-stock monthly SIP cap.

## 2. New SIP Incubation Gate (Protecting Starter Positions)
* **Incubation eligibility:** A holding is in **Incubation Mode** only if `Holding Age < 365 days` **AND** (`Holding Age < 180 days` **OR** `Invested Cost < ₹1,00,000`).
* **One-way graduation (no re-entry):** Once a position reaches `365+ days` since first buy, it can **never** re-enter Incubation Mode—even if partial sells reduce remaining cost below `₹1,00,000`. Older positions move to `LAGGARD_EXIT` / hard-stop evaluation instead of receiving fresh incubating SIPs.
* **Two-speed incubating sizing (at `₹25,000` base unit, rounded to `₹1,000` multiples):**
  * **Incubating – Healthy (`1.0x` → ₹25,000):** `CMP` is `0%` to `+30%` above `200-DMA`.
  * **Incubating – Unconfirmed / Extended (`0.5x` → ₹13,000 rounded / ₹12,500 exact):** `CMP < 200-DMA`, `CMP > 200-DMA × 1.30`, or price history is insufficient to confirm trend.
* **Protection while incubating:** Profit trims and `LAGGARD_EXIT` are suppressed during incubation. Protection relies on a **40% Catastrophe Circuit Breaker** (`Avg Buy Price × 0.60`), plus a 2-minute thesis/earnings/governance check around day 180.

## 3. Monthly SIP Deployment — Bottom-Up Conviction Sizing
Each graduated holding is evaluated in explicit priority order from `200-DMA` distance (`(CMP - 200-DMA) / 200-DMA`) and `AER` (`Market Weight / Cost Weight`):

1. **Lane 3 — Run-Up / Concentration-Trim Pause (`0.0x` → ₹0):** The unified AER gate uses the configured threshold (live example `2.20x`; backtest example `2.50x`) for both run-up SIP pauses and concentration trims; the legacy separate `1.25x` AER freeze is removed. When `AER < threshold` and market weight is below its cap-tier trigger, normal SIP sizing continues. When `AER ≥ threshold` but weight is below the trigger, pause fresh SIPs and hold the position. When `AER ≥ threshold` and weight reaches the trigger, issue `CONCENTRATION_TRIM` to the cap-tier floor, subject to the 90-day per-stock sell cooldown. The independent price-extension rule (`200-DMA distance > +30%`) also pauses graduated-stock SIPs.
2. **Lane 4 — Broken Trend (`0.0x` → ₹0):** `CMP < 200-DMA` **OR** `AER < 0.85`. Freeze fresh SIPs, trigger the Warning Protocol, and verify GTT protection.
3. **Lane 1 — Resting Winner (`2.5x` → ₹63,000 rounded / ₹62,500 exact, capped at ₹65,000):** `0% ≤ 200-DMA distance ≤ +15%` **AND** `XIRR > Benchmark + 10%` **AND** `AER < 1.30`. Scale up on consolidated winners.
4. **Lane 2 — Cruising Compounder (`1.0x` → ₹25,000):** `0% ≤ 200-DMA distance ≤ +30%` **AND** `AER ≥ 0.85` (for stocks not qualifying for Lane 1); concentration-trim eligibility pauses SIP separately.

* **Ceiling, not a target:** Sum natural SIPs bottom-up against the **₹5,00,000** monthly ceiling. If total demand is below `₹5,00,000`, leave unspent cash in your liquid/arbitrage reserve. If total demand exceeds `₹5,00,000`, scale graduated allocations proportionally and re-round each final order to the nearest **₹1,000** within the **₹65,000** per-stock cap.

## 4. The 4-Tier Sell & Profit-Booking Ladder (Priority Order)
* **Priority 1 — Hard Volatility Stop-Loss (100% Exit):** Triggers on `Invested Cost ≥ ₹1,50,000` when `CMP ≤ Avg Buy × (1 − StopLoss%)`—where `StopLoss% = clamp(1.5 × AnnualVol, 20%, 45%)`—**OR** when `AER ≤ 0.50`. Always exit **100%** in one order (no partial stop-loss exits). Auto GTT sits at `max(Cost Floor, Trailing Peak Floor)`, ratcheting to `Peak × (1 − clamp(1.5 × AnnualVol, 35%, 45%))` once gain reaches `≥ +100%` (`2.0x` avg cost).
* **Priority 2 — Trend-Break Profit Lock (50% Exit):** Triggers when `AER ≥ 1.30` **AND** `CMP < 50-DMA × 0.95` (confirmed 5% break below `50-DMA`) to lock in gains before a deeper reversal.
* **Priority 3 — 2-Slab Market-Cap Concentration Trim:** Once the unified AER threshold is met, trigger at `12%` market weight for Large Cap and target a `10%` floor; trigger at `7%` for Mid/Small Cap and target a `5%` floor. A 90-day per-stock trim cooldown suppresses repeat trims after a sell. The AER threshold is configurable (live example `2.20x`; backtest example `2.50x`).
* **Priority 4 — Opportunity-Cost Laggard Exit:** Flags graduated holdings held `> 365 days` in the Bottom 5 with negative efficiency score and `CMP < 200-DMA` for review and reallocation.

## 5. Warning Level Protocol (3-Step Checklist)
Triggers when a graduated stock is paused at `0.0x` by a trend freeze (`CMP < 200-DMA` or `AER < 0.85`) **OR** trades within `10%` of its GTT stop (run-up and concentration-trim pauses do **not** trigger a warning):
1. **Do not sell existing shares** solely on a routine monthly warning check.
2. **Pause fresh SIPs (`0.0x`)** and redirect monthly cash toward eligible lanes or cash reserves.
3. **Verify active broker GTT orders** (including validity/expiry and post-corporate-action status) and run a 2-minute check for permanent governance, fraud, or severe balance-sheet/NBFC deterioration requiring an immediate 100% exit.

## 6. Laggard Exit (`LAGGARD_EXIT`) — 2-Minute Decision Filter
* **Hold (`0.0x` SIP):** Keep holding if quarterly YoY revenue/profit growth remains `> 15%` and the stock is simply digesting prior gains.
* **Exit 100% & Reallocate:** Exit if quarterly YoY revenue/profit growth has stalled `< 10%` for **2 consecutive quarters**.
* **Tax-Loss Harvesting:** Prioritize exiting stagnant loss-making laggards during **February–March** to offset realized capital gains from trims or exits.

## 7. Cash Redeployment & Re-Entry Rules
* **Park proceeds immediately:** Route net proceeds from trims or exits into a Liquid Fund / `LIQUIDBEES` rather than chasing single-day spikes.
* **Unified Monthly Ceiling & Staggered Redeployment:** Use the **₹5,00,000** monthly ceiling consistently; deploy harvested/redeployment cash in 3 monthly tranches into eligible `1.0x` / `2.5x` setups (respecting the **₹65,000** per-stock cap and **₹1,000** rounding), leaving excess cash in `LIQUIDBEES`.
* **Re-entry rules:** After a `HARD_STOP_LOSS` (GTT trigger or `AER ≤ 0.50`), the stock is **permanently locked out**. After a `LAGGARD_EXIT`, enforce a **90-day cooling-off period** and allow re-entry only after a confirmed uptrend reclaim (`CMP > 200-DMA` and `50-DMA > 200-DMA`).

## 8. Exclusions & Tax Reference
* **Exclusions:** Non-equity instruments (such as NCDs) or manually excluded tickers receive `₹0` SIP, are excluded from the equity `AER` denominator, and keep their historical `XIRR` intact.
* **Tax notes (India):** LTCG above `₹1.25 lakh` annual exemption is taxed at `12.5%` (held `> 12 months` for listed equity); STCG is taxed at `20%`. Verify exact tax impact with your CA.

## 9. Stage 4 Market-Cap Rules, Profiles & Validation
* **Market-cap classification precedence:** `config/cap_tier_overrides.json` (`override`) → local AMFI/disclosed-holdings cache → `Mid/Small` (`fallback`). Overrides are shared globally by ticker/ISIN and are stored in the JSON config, never in SQLite. The compact audit/override editor is in the **Unclassified / Fallback Tickers** expander.
* **Cap-tier visibility:** Show `Cap Tier` (`Large` or `Mid/Small`) with an `override` or `fallback` badge in both the Monthly Allocation & SIP Engine and the Stage 4 Action Center.
* **Profile isolation:** The Page **2 · Direct Equity** top-level Profile filter offers `All (Combined)`, `Reema`, and `Deepak`. Choosing a person scopes holdings, weights, SIP-engine calculations, trim triggers and cooldowns, and backtest reports by `person_id`; `All (Combined)` aggregates the profiles.
* **Validated 2-slab baseline (Dec 18):** The 2-slab run supersedes the earlier 1-slab run as the current validated baseline: `5Y: 20.91% XIRR / 21.46% Max DD`, `6Y: 18.94% XIRR / 22.72% Max DD`, and `7Y: 16.30% XIRR / 31.92% Max DD`.
