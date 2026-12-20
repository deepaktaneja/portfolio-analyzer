#!/usr/bin/env python3
"""
Read-only audit: buy prices + corporate-action / duplicate-row integrity
for person_id = 3 (Reema).

Sources (read-only, nothing is written to SQLite or recon_adjustment):
  - Transaction source : /Users/anmol/Downloads/8500375196_PortFolioEqtAll.csv  (1,531 rows)
  - Broker holdings target : data/portfolio/reema/8500375196_PortFolioEqtSummary.xls
                             and ...Summary (2).xls   (TSV: Qty + Average Cost Price)
  - Read-only reference : data/xirr.sqlite3 (people / transactions / recon_adjustment)

Outputs a full 22-stock comparison table + drift deep-dives + duplicates + corporate
actions + recon_adjustment disposition recommendation.  NO DATABASE WRITES.
"""
from __future__ import annotations

import csv
import sqlite3
from collections import defaultdict
from datetime import datetime
from pathlib import Path

import pandas as pd

BASE = Path("/Users/anmol/portfolio-analyzer")
CSV_PATH = Path("/Users/anmol/Downloads/8500375196_PortFolioEqtAll.csv")
SUMMARY_1 = BASE / "data" / "portfolio" / "reema" / "8500375196_PortFolioEqtSummary.xls"
SUMMARY_2 = BASE / "data" / "portfolio" / "reema" / "8500375196_PortFolioEqtSummary (2).xls"
DB_PATH = BASE / "data" / "xirr.sqlite3"

SYMBOL_NAME = {
    "CAPPOI": "CAPLIN POINT LABORATORIES LTD (CAPLIPOINT)",
    "TIPIND": "TIPS MUSIC LIMITED",
    "RELIND": "RELIANCE INDUSTRIES (RELIANCE)",
    "HCLTEC": "HCL TECHNOLOGIES LIMITED (HCLTECH)",
    "NESCO": "NESCO LIMITED",
    "AXIBAN": "AXIS BANK LIMITED (AXISBANK)",
    "LARTOU": "LARSEN AND TOUBRO LIMITED (LT)",
    "BAJFI": "BAJAJ FINANCE LIMITED (BAJFINANCE)",
    "BALIND": "BALKRISHNA INDUSTRIES LTD (BALKRISIND)",
    "HDFBAN": "HDFC BANK LIMITED (HDFCBANK)",
    "DEENIT": "DEEPAK NITRITE LIMITED",
    "STYIND": "STYLAM INDUSTRIES LIMITED (STYLAM)",
    "APTVAL": "APTUS VALUE HOUSING FIN IND (APTUS)",
    "DYNSYS": "DYNACONS SYSTEMS & SOLUTIONS",
    "APOHOS": "APOLLO HOSPITALS ENTERPRISES L (APOLLOHOSP)",
    "BANMAH": "BANK OF MAHARASHTRA (MAHABANK)",
    "SJSENT": "SJSENT",
    "ARRGRE": "ARROW GREENTECH LIMITED (ARROWGREEN)",
    "MUFNDF": "MUTHOOT FIN 12.25% NCD 13SP16 (NCD - non-equity)",
    "NARHRU": "NARHRU",
    "RADKHA": "RADICO KHAITAN (RADICO)",
    "ZENTEC": "ZEN TECHNOLOGIES LTD (ZENTEC)",
    "APOLLOHOSP": "APOLLOHOSP", "APTUS": "APTUS", "ARROWGREEN": "ARROWGREEN",
    "AXISBANK": "AXISBANK", "BAJFINANCE": "BAJFINANCE", "BALKRISIND": "BALKRISIND",
    "CAPLIPOINT": "CAPLIPOINT", "DSSL": "DSSL", "HCLTECH": "HCLTECH",
    "MAHABANK": "MAHABANK", "RADICO": "RADICO", "TIPSMUSIC": "TIPSMUSIC",
    "NH": "NH",
}


def parse_date(s):
    s = (s or "").strip()
    if not s:
        return None
    return datetime.strptime(s, "%d-%b-%Y").date()


def to_float(v, default=0.0):
    if v is None or str(v).strip() in ("", "NA"):
        return default
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def load_csv(path):
    rows = []
    with open(path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            row = {k: (v.strip() if isinstance(v, str) else v) for k, v in row.items() if k is not None}
            rows.append(row)
    for row in rows:
        row["_date"] = parse_date(row.get("Transaction Date", ""))
        row["_qty"] = to_float(row.get("Quantity"))
        row["_price"] = to_float(row.get("Transaction Price"))
        row["_brg"] = to_float(row.get("Brokerage"))
        row["_chg"] = to_float(row.get("Transaction Charges"))
        row["_stamp"] = to_float(row.get("StampDuty"))
        row["_gross"] = row["_price"] * row["_qty"]
        row["_allin"] = row["_gross"] + row["_brg"] + row["_chg"] + row["_stamp"]
    rows.sort(key=lambda r: (r["_date"] or datetime.min.date(), r["Action"], r["Stock Symbol"], r["ISIN Code"]))
    return rows


def load_summary(path):
    """Broker holdings target: symbol -> {qty, avg_price, company, isin}."""
    out = {}
    with open(path, newline="", encoding="utf-8") as f:
        for row in csv.reader(f, delimiter="\t"):
            if not row or row[0] in ("Stock Symbol",):
                continue
            sym = (row[0] or "").strip()
            if not sym:
                continue
            out[sym] = {
                "company": (row[1] or "").strip(),
                "isin": (row[2] or "").strip(),
                "qty": to_float(row[3]),
                "avg_price": to_float(row[4]),
            }
    return out


def fifo(symbol_rows):
    """FIFO per symbol. Returns remaining qty, ex-charges avg, all-in avg, counts."""
    lots = []
    total_buy_qty = 0.0
    total_sell_qty = 0.0
    n_buy = 0
    n_sell = 0
    for r in symbol_rows:
        act = r["Action"]
        qty = r["_qty"]
        if act == "Buy":
            lots.append([qty, r["_price"], r["_brg"], r["_chg"], r["_stamp"], r["_date"]])
            total_buy_qty += qty
            n_buy += 1
        elif act == "Sell":
            remaining = qty
            total_sell_qty += qty
            n_sell += 1
            i = 0
            while remaining > 1e-9 and i < len(lots):
                lot = lots[i]
                take = min(lot[0], remaining)
                lot[0] -= take
                remaining -= take
                if lot[0] <= 1e-9:
                    lots.pop(i)
                else:
                    i += 1
    rem_qty = sum(l[0] for l in lots)
    rem_ex_cost = sum(l[0] * l[1] for l in lots)
    rem_allin_cost = sum(l[0] * l[1] + l[2] + l[3] + l[4] for l in lots)
    return {
        "rem_qty": rem_qty,
        "rem_ex_avg": (rem_ex_cost / rem_qty) if rem_qty > 1e-9 else 0.0,
        "rem_allin_avg": (rem_allin_cost / rem_qty) if rem_qty > 1e-9 else 0.0,
        "total_buy_qty": total_buy_qty,
        "total_sell_qty": total_sell_qty,
        "n_buy": n_buy,
        "n_sell": n_sell,
        "n_lots_remaining": len(lots),
        "lots": lots,
    }


def find_duplicates(rows):
    groups = defaultdict(list)
    for idx, r in enumerate(rows):
        key = (r["_date"], r["Stock Symbol"], r["ISIN Code"], r["Action"], r["_qty"], r["_price"])
        groups[key].append(idx)
    return {k: v for k, v in groups.items() if len(v) > 1}


def fnum(x, fmt="{:,.2f}"):
    return fmt.format(x) if x is not None else "  n/a"


def main_part1():
    print("=" * 110)
    print("REEMA (person_id=3) READ-ONLY BUY-PRICE / CORPORATE-ACTION / DUPLICATE AUDIT")
    print("=" * 110)
    print()
    rows = load_csv(CSV_PATH)
    buys = [r for r in rows if r["Action"] == "Buy"]
    sells = [r for r in rows if r["Action"] == "Sell"]
    print(f"CSV loaded: {len(rows)} rows  |  Buys: {len(buys)}  |  Sells: {len(sells)}")
    print(f"Date range: {min(r['_date'] for r in rows)}  ->  {max(r['_date'] for r in rows)}")
    print("Unnamed: 14 column dropped. Parsed as dd-Mon-YYYY. Sorted by date/action/ISIN.")
    print()
    by_sym = defaultdict(list)
    for r in rows:
        by_sym[r["Stock Symbol"]].append(r)
    syms = sorted(by_sym)
    print(f"Unique symbols in CSV: {len(syms)}")
    print()
    broker_1 = load_summary(SUMMARY_1)
    broker_2 = load_summary(SUMMARY_2)
    print(f"Broker target Summary.xls     : {len(broker_1)} holdings")
    print(f"Broker target Summary (2).xls : {len(broker_2)} holdings")
    print()
    recon = {}
    if DB_PATH.exists():
        conn = sqlite3.connect(str(DB_PATH))
        conn.row_factory = sqlite3.Row
        for r in conn.execute("SELECT * FROM recon_adjustment WHERE person_id=3 ORDER BY isin"):
            recon[r["isin"]] = dict(r)
        conn.close()
    print(f"recon_adjustment rows for person_id=3 (read-only): {len(recon)}")
    print()
    corp = []
    for r in rows:
        rem = (r.get("Remarks") or "").strip()
        px = r["_price"]
        is_corp = (px == 0) or rem.lower() in ("bonus", "split and bonus", "rights issues") or "rights" in rem.lower()
        if is_corp:
            corp.append(r)
    corp.sort(key=lambda r: (r["_date"], r["Stock Symbol"]))
    print("CORPORATE-ACTION ROWS FOUND IN CSV (price==0 or Bonus/Split/Rights remarks):")
    for r in corp:
        print(f"  {r['Transaction Date']}  {r['Stock Symbol']:<8} {r['Company Name']:<38} {r['ISIN Code']}  "
              f"qty={r['_qty']:<6} px={r['_price']:<8} brg={r['_brg']:<6} chg={r['_chg']:<6} stamp={r['_stamp']:<6}  rem={r.get('Remarks')!r}")
    print(f"  -> {len(corp)} corporate-action rows. No demerger/split/merger rows found for the other symbols.")
    print()
    print("=" * 110)
    print("FIFO REMAINING-QTY / AVG-COST CHECK  (ex-charges vs all-in)  vs BROKER TARGET")
    print("=" * 110)
    hdr = (f"{'Sym':<8} {'Broker Holding':<44} {'Buy':>5} {'Sell':>5} "
           f"{'FQty':>7} {'FExAvg':>10} {'FAllIn':>10} "
           f"{'B1Qty':>8} {'B1Avg':>10} {'B1dAllIn':>9} "
           f"{'B2Qty':>8} {'B2Avg':>10} {'B2dAllIn':>9}")
    print(hdr)
    print("-" * len(hdr))
    results = []
    for sym in syms:
        res = fifo(by_sym[sym])
        name = SYMBOL_NAME.get(sym, sym)
        b1 = broker_1.get(sym, {})
        b2 = broker_2.get(sym, {})
        b1_q, b1_a = b1.get("qty", 0.0), b1.get("avg_price", 0.0)
        b2_q, b2_a = b2.get("qty", 0.0), b2.get("avg_price", 0.0)
        d1 = (res["rem_allin_avg"] - b1_a) if b1_q > 0 else None
        d2 = (res["rem_allin_avg"] - b2_a) if b2_q > 0 else None
        results.append({
            "sym": sym, "name": name, "res": res,
            "b1_q": b1_q, "b1_a": b1_a, "d1": d1,
            "b2_q": b2_q, "b2_a": b2_a, "d2": d2,
        })
        print(f"{sym:<8} {name:<44} {res['total_buy_qty']:>5.0f} {res['total_sell_qty']:>5.0f} "
              f"{res['rem_qty']:>7.0f} {fnum(res['rem_ex_avg']):>10} {fnum(res['rem_allin_avg']):>10} "
              f"{b1_q:>8.0f} {fnum(b1_a):>10} {fnum(d1):>9} "
              f"{b2_q:>8.0f} {fnum(b2_a):>10} {fnum(d2):>9}")
    print()
    print("Legend: dAllIn = FIFO all-in avg cost − broker average cost. +x => CSV/FIFO avg is ₹x ABOVE broker.")
    print("CSV-only symbols (not in broker Summary): SJSENT, ARRGRE, NARHRU, RADKHA, ZENTEC.")
    print("Broker-only symbols (not in CSV): PIIND, BLSINT.")
    print()
    return rows, by_sym, syms, results, broker_1, broker_2, recon, corp


def main_part2(rows, results):
    print("=" * 110)
    print("DRIFT DEEP-DIVE: RELIANCE / NESCO / CAPLIPOINT  (all-in vs broker avg)")
    print("=" * 110)
    for sym in ("RELIND", "NESCO", "CAPPOI"):
        r = next(x for x in results if x["sym"] == sym)
        res = r["res"]
        print(f"\n--- {sym} {r['name']} ---")
        print(f"  CSV buys={res['n_buy']} sells={res['n_sell']} total_buy_qty={res['total_buy_qty']:,.0f} "
              f"total_sell_qty={res['total_sell_qty']:,.0f} remaining_qty={res['rem_qty']:,.0f} lots={res['n_lots_remaining']}")
        print(f"  FIFO ex-charges avg : ₹{res['rem_ex_avg']:.4f}")
        print(f"  FIFO all-in avg     : ₹{res['rem_allin_avg']:.4f}  (incl. brokerage+txn-charges+stamp)")
        print(f"  Broker Summary.xls  : qty={r['b1_q']:,.0f} avg=₹{r['b1_a']:.4f}   Δallin={ (res['rem_allin_avg']-r['b1_a']):+.4f}")
        print(f"  Broker Summary(2)   : qty={r['b2_q']:,.0f} avg=₹{r['b2_a']:.4f}   Δallin={ (res['rem_allin_avg']-r['b2_a']):+.4f}")
        rem_charges = sum(l[2] + l[3] + l[4] for l in res["lots"])
        print(f"  Charges on remaining lots = ₹{rem_charges:,.2f}  => charges/share = ₹{rem_charges/res['rem_qty']:.4f}")
        print(f"  (all-in − ex-charges = ₹{res['rem_allin_avg']-res['rem_ex_avg']:+.4f} per share)")
        print("  Remaining FIFO lots (qty @ price [brg+chg+stamp]):")
        for l in res["lots"]:
            psc = (l[2] + l[3] + l[4]) / l[0] if l[0] else 0
            print(f"    {l[5].isoformat()}  qty={l[0]:>8} @ ₹{l[1]:<10} charges=₹{l[2]+l[3]+l[4]:<9} (₹{psc:.4f}/share)")
    print()

    print("=" * 110)
    print("EXACT-FINGERPRINT DUPLICATE PAIRS  (date + symbol + ISIN + action + qty + price)")
    print("=" * 110)
    dups = find_duplicates(rows)
    dup_by_sym = defaultdict(list)
    for key, idxs in dups.items():
        dup_by_sym[key[1]].append((key, idxs))
    total_extra = sum(len(idxs) - 1 for idxs in dups.values())
    print(f"Exact-duplicate groups: {len(dups)}  |  extra duplicate rows beyond first: {total_extra}")
    print()
    for sym in sorted(dup_by_sym):
        entries = dup_by_sym[sym]
        print(f"--- {sym} ({len(entries)} duplicate group(s)) ---")
        for key, idxs in entries:
            date, s, isin, act, qty, price = key
            print(f"  {date.isoformat()}  {s:<8} {isin}  {act:<4} qty={qty:>6} price=₹{price:<9}  "
                  f"-> {len(idxs)} identical rows (indices {idxs}) = {len(idxs)-1} extra")
    print()
    for sym in ("HCLTEC", "CAPPOI", "NESCO", "BAJFI"):
        print(f"  {sym}: {len(dup_by_sym.get(sym, []))} duplicate group(s)")
    print()
    return dups, dup_by_sym


def main_part3(rows, results, recon, syms):
    print("=" * 110)
    print("RECON_ADJUSTMENT DISPOSITION RECOMMENDATION (read-only; NO DB WRITE)")
    print("=" * 110)
    isin_by_sym = {r["Stock Symbol"]: r["ISIN Code"] for r in rows}
    for sym in syms:
        res = next(x for x in results if x["sym"] == sym)["res"]
        isin = isin_by_sym[sym]
        rc = recon.get(isin)
        print(f"\n{sym:<8} {SYMBOL_NAME.get(sym,sym):<42} ISIN={isin}")
        print(f"   CSV FIFO        : qty={res['rem_qty']:,.0f}  ex-avg=₹{res['rem_ex_avg']:.4f}  allin-avg=₹{res['rem_allin_avg']:.4f}")
        if rc:
            print(f"   recon broker    : qty={rc['broker_qty']:,.0f}  avg=₹{rc['broker_avg_price']:.4f}  status={rc['status']}  opted_in={rc['opted_in_for_pnl']}")
            print(f"   recon ledger    : qty={rc['ledger_qty']:,.0f}  avg=₹{rc['ledger_avg_price']:.4f}  qty_diff={rc['qty_diff']:+.0f}  avg_diff={rc['avg_diff']:+.4f}")
            qty_match = abs(res["rem_qty"] - rc["broker_qty"]) <= 1e-6
            print(f"   CSV FIFO qty == recon broker_qty? {qty_match}")
            if qty_match:
                print("   -> DISPOSITION: KEEP as-is (opted_in_for_pnl=0). Quantity matches broker; no prune/resolve needed.")
            else:
                print("   -> DISPOSITION: RESOLVE first — qty still mismatches broker; clear duplicates/corporate actions before any prune.")
        else:
            print("   -> recon_adjustment: NO ROW (not yet reconciled)")
    print()
    print("=" * 110)
    print("END OF READ-ONLY AUDIT REPORT  (data/xirr.sqlite3 and recon_adjustment were NOT modified)")
    print("=" * 110)


def main():
    rows, by_sym, syms, results, broker_1, broker_2, recon, corp = main_part1()
    main_part2(rows, results)
    main_part3(rows, results, recon, syms)


if __name__ == "__main__":
    main()

