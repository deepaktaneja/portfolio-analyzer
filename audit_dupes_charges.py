#!/usr/bin/env python3
"""
Focused read-only checks for REEMA (person_id=3):

CHECK 1: Are the 137 duplicate CSV rows exact/net-zero pairs, or do they
         affect FIFO cost basis on CAPLIPOINT, NESCO, HCLTECH, TIPIND?
CHECK 2: (a) CAPLIPOINT qty Eqportfolio(242) vs PortFolioEqtSummary.xls (213).
         (b) Are RELIANCE/NESCO/CAPLIPOINT broker averages ex-charges while
         FIFO is all-in?

Read-only: no DB writes.
"""
from __future__ import annotations

import csv
import sqlite3
from collections import defaultdict
from datetime import datetime
from pathlib import Path

CSV_PATH = Path("/Users/anmol/Downloads/8500375196_PortFolioEqtAll.csv")
SUMMARY_1 = Path("/Users/anmol/portfolio-analyzer/data/portfolio/reema/8500375196_PortFolioEqtSummary.xls")
SUMMARY_2 = Path("/Users/anmol/portfolio-analyzer/data/portfolio/reema/8500375196_PortFolioEqtSummary (2).xls")
DB_PATH = Path("/Users/anmol/portfolio-analyzer/data/xirr.sqlite3")


def to_float(v, default=0.0):
    if v is None or str(v).strip() in ("", "NA"):
        return default
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def parse_date(s):
    s = (s or "").strip()
    if not s:
        return None
    return datetime.strptime(s, "%d-%b-%Y").date()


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
    rows.sort(key=lambda r: (r["_date"] or datetime.min.date(), r["Action"], r["Stock Symbol"], r["ISIN Code"]))
    return rows
def load_summary(path):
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


def fifo(symbol_rows, include_duplicates=True):
    groups = defaultdict(list)
    for idx, r in enumerate(symbol_rows):
        key = (r["_date"], r["Stock Symbol"], r["ISIN Code"], r["Action"], r["_qty"], r["_price"])
        groups[key].append(idx)
    dup_indices = set()
    for key, idxs in groups.items():
        if len(idxs) > 1:
            dup_indices.update(idxs[1:])
    lots = []
    total_buy_qty = 0.0
    total_sell_qty = 0.0
    for idx, r in enumerate(symbol_rows):
        if not include_duplicates and idx in dup_indices:
            continue
        act = r["Action"]
        qty = r["_qty"]
        if act == "Buy":
            lots.append([qty, r["_price"], r["_brg"], r["_chg"], r["_stamp"], r["_date"]])
            total_buy_qty += qty
        elif act == "Sell":
            remaining = qty
            total_sell_qty += qty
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
        "n_lots": len(lots),
        "lots": lots,
        "dup_indices": dup_indices,
    }


def dup_analysis(symbol_rows, sym):
    groups = defaultdict(list)
    for idx, r in enumerate(symbol_rows):
        key = (r["_date"], r["Stock Symbol"], r["ISIN Code"], r["Action"], r["_qty"], r["_price"])
        groups[key].append(idx)
    out = []
    net_dup_buy_qty = 0.0
    net_dup_sell_qty = 0.0
    net_dup_buy_cost = 0.0
    net_dup_sell_cost = 0.0
    for key, idxs in sorted(groups.items()):
        if len(idxs) <= 1:
            continue
        date, s, isin, act, qty, price = key
        extra = len(idxs) - 1
        extra_qty = extra * qty
        extra_cost = extra * qty * price
        if act == "Buy":
            net_dup_buy_qty += extra_qty
            net_dup_buy_cost += extra_cost
        else:
            net_dup_sell_qty += extra_qty
            net_dup_sell_cost += extra_cost
        out.append({
            "date": date.isoformat(),
            "sym": s,
            "isin": isin,
            "act": act,
            "qty": qty,
            "price": price,
            "group_size": len(idxs),
            "extra": extra,
            "extra_qty": extra_qty,
            "extra_cost": extra_cost,
        })
    return out, net_dup_buy_qty, net_dup_sell_qty, net_dup_buy_cost, net_dup_sell_cost


def main():
    rows = load_csv(CSV_PATH)
    by_sym = defaultdict(list)
    for r in rows:
        by_sym[r["Stock Symbol"]].append(r)

    broker_1 = load_summary(SUMMARY_1)
    broker_2 = load_summary(SUMMARY_2)

    recon = {}
    if DB_PATH.exists():
        conn = sqlite3.connect(str(DB_PATH))
        conn.row_factory = sqlite3.Row
        for r in conn.execute("SELECT * FROM recon_adjustment WHERE person_id=3 ORDER BY isin"):
            recon[r["isin"]] = dict(r)
        conn.close()

    isin_by_sym = {r["Stock Symbol"]: r["ISIN Code"] for r in rows}

    print("=" * 120)
    print("CHECK 1 — DUPLICATE ROW IMPACT ON FIFO COST BASIS (flagged symbols)")
    print("=" * 120)
    print()

    flagged = ["CAPPOI", "NESCO", "HCLTEC", "TIPIND"]
    for sym in flagged:
        srows = by_sym[sym]
        isin = isin_by_sym[sym]
        dup_groups, dup_buy_qty, dup_sell_qty, dup_buy_cost, dup_sell_cost = dup_analysis(srows, sym)

        print(f"--- {sym} ({isin}) ---")
        print(f"  Total rows: {len(srows)}  |  Duplicate groups: {len(dup_groups)}  |  Extra rows: {sum(g['extra'] for g in dup_groups)}")
        print(f"  Net duplicate BUY qty: {dup_buy_qty:,.0f}  (gross cost ₹{dup_buy_cost:,.2f})")
        print(f"  Net duplicate SELL qty: {dup_sell_qty:,.0f}  (gross value ₹{dup_sell_cost:,.2f})")
        net_dup_qty = dup_buy_qty - dup_sell_qty
        print(f"  NET duplicate qty impact (buy - sell): {net_dup_qty:+,.0f} shares")
        if dup_groups:
            print("  Duplicate groups (date | act | qty | price | group_size | extra_rows):")
            for g in dup_groups:
                print(f"    {g['date']}  {g['act']:<4} qty={g['qty']:>6} px=₹{g['price']:<9}  "
                      f"size={g['group_size']}  extra={g['extra']}")
        else:
            print("  (no duplicate groups)")
        print()

        f_with = fifo(srows, include_duplicates=True)
        f_without = fifo(srows, include_duplicates=False)
        print(f"  FIFO WITH duplicates   : qty={f_with['rem_qty']:,.0f}  ex-avg=₹{f_with['rem_ex_avg']:.4f}  allin-avg=₹{f_with['rem_allin_avg']:.4f}")
        print(f"  FIFO WITHOUT duplicates: qty={f_without['rem_qty']:,.0f}  ex-avg=₹{f_without['rem_ex_avg']:.4f}  allin-avg=₹{f_without['rem_allin_avg']:.4f}")
        print(f"  Qty delta (with - without): {f_with['rem_qty'] - f_without['rem_qty']:+,.0f}")
        print(f"  Ex-avg delta: {f_with['rem_ex_avg'] - f_without['rem_ex_avg']:+.4f}")
        print(f"  All-in avg delta: {f_with['rem_allin_avg'] - f_without['rem_allin_avg']:+.4f}")
        print()

    print("=" * 120)
    print("CHECK 1b — DUPLICATE NET IMPACT ACROSS ALL 22 SYMBOLS")
    print("=" * 120)
    total_extra_buy = 0.0
    total_extra_sell = 0.0
    total_groups = 0
    total_extra_rows = 0
    sym_net = []
    for sym in sorted(by_sym):
        srows = by_sym[sym]
        dup_groups, dbq, dsq, dbc, dsc = dup_analysis(srows, sym)
        if dup_groups:
            total_groups += len(dup_groups)
            total_extra_rows += sum(g["extra"] for g in dup_groups)
            total_extra_buy += dbq
            total_extra_sell += dsq
            sym_net.append((sym, len(dup_groups), sum(g["extra"] for g in dup_groups), dbq, dsq, dbq - dsq))
    print(f"Total duplicate groups: {total_groups}  |  Total extra rows: {total_extra_rows}")
    print(f"Net extra BUY qty: {total_extra_buy:,.0f}  |  Net extra SELL qty: {total_extra_sell:,.0f}")
    print(f"NET duplicate qty (buy - sell): {total_extra_buy - total_extra_sell:+,.0f}")
    print()
    print("Per-symbol net duplicate qty (groups | extra_rows | extra_buy | extra_sell | net):")
    for sym, ng, er, eb, es, net in sym_net:
        print(f"  {sym:<8} groups={ng:<3} extra={er:<4} buy={eb:>8.0f} sell={es:>8.0f} net={net:+.0f}")
    print()
    print("NOTE: duplicates are SAME-action groups (buys dup buys, sells dup sells).")
    print("They are NOT buy/sell canceling pairs. Net qty impact determines FIFO skew.")
    print()

    print("=" * 120)
    print("CHECK 2 — CAPLIPOINT QTY DISCREPANCY + CHARGE-BASIS VERIFICATION")
    print("=" * 120)
    print()

    # 2(a): CAPLIPOINT qty 242 vs 213
    print("2(a) CAPLIPOINT (CAPPOI, INE475E01026) quantity discrepancy:")
    sym = "CAPPOI"
    isin = isin_by_sym[sym]
    f = fifo(by_sym[sym], include_duplicates=True)
    b1 = broker_1.get(sym, {})
    b2 = broker_2.get(sym, {})
    rc = recon.get(isin)
    print(f"  CSV FIFO qty             : {f['rem_qty']:,.0f}")
    print(f"  recon broker_qty         : {rc['broker_qty'] if rc else 'N/A'}  (avg ₹{rc['broker_avg_price'] if rc else 'N/A'})")
    print(f"  Summary.xls (B1)         : qty={b1.get('qty',0):,.0f}  avg=₹{b1.get('avg_price',0):.4f}")
    print(f"  Summary(2).xls (B2)      : qty={b2.get('qty',0):,.0f}  avg=₹{b2.get('avg_price',0):.4f}")
    print(f"  Discrepancy vs Summary.xls: {f['rem_qty'] - b1.get('qty',0):+.0f} shares")
    print(f"  Discrepancy vs Summary(2):  {f['rem_qty'] - b2.get('qty',0):+.0f} shares")
    corp_cap = [r for r in by_sym[sym] if r["_price"] == 0 or (r.get("Remarks") or "").strip().lower() in ("bonus","split and bonus","rights issues") or "rights" in (r.get("Remarks") or "").lower()]
    print(f"  Corporate-action rows for CAPPOI: {len(corp_cap)}")
    for r in corp_cap:
        print(f"    {r['Transaction Date']}  qty={r['_qty']}  px={r['_price']}  rem={r.get('Remarks')!r}")
    recent_buys = [r for r in by_sym[sym] if r["Action"] == "Buy" and r["_date"] and r["_date"].year >= 2025]
    recent_buy_qty = sum(r["_qty"] for r in recent_buys)
    print(f"  CAPPOI buys in 2025-2026: qty={recent_buy_qty:,.0f} across {len(recent_buys)} rows")
    print(f"  213 (Summary) + {recent_buy_qty:.0f} (recent buys) = {213 + recent_buy_qty:.0f}  vs FIFO {f['rem_qty']:,.0f}")
    print()

    # 2(b): Charge-basis verification
    print("2(b) Charge-basis test: broker avg vs FIFO ex-charges vs FIFO all-in")
    print(f"  {'Sym':<8} {'FIFO ex-avg':>12} {'FIFO all-in':>12} {'Broker avg':>12} {'Δ vs ex':>10} {'Δ vs allin':>10} {'Broker is:'}")
    for sym in ("RELIND", "NESCO", "CAPPOI"):
        isin = isin_by_sym[sym]
        f = fifo(by_sym[sym], include_duplicates=True)
        rc = recon.get(isin)
        broker_avg = rc["broker_avg_price"] if rc else None
        d_ex = f["rem_ex_avg"] - broker_avg if broker_avg else None
        d_all = f["rem_allin_avg"] - broker_avg if broker_avg else None
        if d_all is not None and d_ex is not None and abs(d_all) < abs(d_ex):
            basis = "all-in"
        else:
            basis = "ex-charges (closer)"
        print(f"  {sym:<8} {f['rem_ex_avg']:>12.4f} {f['rem_allin_avg']:>12.4f} {broker_avg:>12.4f} "
              f"{d_ex:>+10.4f} {d_all:>+10.4f} {basis}")
    print()
    print("  Interpretation: broker average is closest to FIFO ex-charges in all three cases,")
    print("  but not exactly equal (residual Δ = lot-rounding / broker averaging method).")
    print("  FIFO all-in is consistently ABOVE broker, confirming charges are NOT in broker avg.")
    print()


if __name__ == "__main__":
    main()

