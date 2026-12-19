#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
backtest.py - walk-forward backtest for signal_scanner.py (analysis only).

Runs the scanner's own build_balanced_plan() on historical LBank candles, using only
candles that were already closed at each decision time (no look-ahead), then simulates
the trade bar by bar on 5m data.

Usage:
  python backtest.py --days 21
  python backtest.py --days 21 --symbols BTC_USDT,ETH_USDT --step 12
  python backtest.py --module signal_scanner_old     # A/B test against an older copy

Conservative assumptions:
  * Limit entries fill only if price trades through the level; "market" entries fill at next open.
  * On the fill bar only the stop is checked. In any bar, stop is checked before targets.
  * Management mirrors the report: 50% at TP1 then SL to entry, 30% at TP2, rest at TP3.
  * Fees + slippage are charged on the whole position.
"""
from __future__ import annotations

import argparse
import bisect
import csv
import importlib
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

PAGE = 2000
TFS = ("4h", "1h", "15m", "5m")


# ----------------------------------------------------------------- data
def fetch_range(ss: Any, symbol: str, tf: str, start: int, end: int) -> List[Tuple[float, ...]]:
    typ, sec = ss.TF_MAP[tf]
    rows: Dict[int, Tuple[float, ...]] = {}
    cur = start
    for _ in range(60):
        if cur >= end:
            break
        data = ss.http_json(
            ss.LBANK_BASE + "/v2/kline.do",
            {"symbol": symbol.lower(), "size": PAGE, "type": typ, "time": cur},
        )
        raw = data.get("data") if isinstance(data, dict) else None
        if not isinstance(raw, list) or not raw:
            break
        last = cur
        for r in raw:
            try:
                ts = int(float(r[0]))
                if ts > 10 ** 11:
                    ts //= 1000
                o, h, l, c, v = (float(x) for x in r[1:6])
            except (ValueError, TypeError, IndexError):
                continue
            if min(o, h, l, c) <= 0 or h < l or v < 0:
                continue
            rows[ts] = (ts, o, h, l, c, v)
            last = max(last, ts)
        if last + sec <= cur:
            break
        cur = last + sec
    now = time.time()
    return [rows[k] for k in sorted(rows) if k + sec <= now]


# ----------------------------------------------------------------- simulation
def simulate(
    plan: Dict[str, Any],
    o: List[float], h: List[float], l: List[float], c: List[float],
    i0: int, valid_bars: int, max_hold: int, cost_pct: float,
) -> Tuple[int, Optional[Dict[str, Any]]]:
    """Returns (last_index_used, trade_or_None). None = order never filled."""
    long = plan["side"] == "LONG"
    sgn = 1.0 if long else -1.0
    entry, sl = plan["entry"], plan["sl"]
    tp1, tp2, tp3 = plan.get("tp1"), plan.get("tp2"), plan.get("tp3")
    n = len(c)
    if i0 + 1 >= n or tp1 is None:
        return i0, None

    price = c[i0]
    market = abs(entry - price) / price <= 0.0015
    last_wait = min(n - 1, i0 + valid_bars)
    fill, pf = None, 0.0

    if market:
        fill = i0 + 1
        pf = o[fill]
    else:
        for j in range(i0 + 1, last_wait + 1):
            touched = (l[j] <= entry) if long else (h[j] >= entry)
            if touched:
                fill = j
                pf = min(entry, o[j]) if long else max(entry, o[j])
                break
            sl_hit = (l[j] <= sl) if long else (h[j] >= sl)
            tp_hit = (h[j] >= tp1) if long else (l[j] <= tp1)
            if sl_hit or tp_hit:
                return j, None
    if fill is None:
        return last_wait, None
    if (long and pf <= sl) or ((not long) and pf >= sl):
        return fill, None

    risk_eff = abs(pf - sl) / pf * 100.0
    if risk_eff <= 0:
        return fill, None

    def gain(px: float) -> float:
        return sgn * (px - pf) / pf * 100.0

    rem, realized, stage, cur_sl = 1.0, 0.0, 0, sl
    reason = "TIMEOUT"
    end_idx = min(n - 1, fill + max_hold)
    k = fill
    exit_k = end_idx
    done = False
    while k <= end_idx and not done:
        if (l[k] <= cur_sl) if long else (h[k] >= cur_sl):
            realized += rem * gain(cur_sl)
            rem = 0.0
            reason = "SL" if stage == 0 else "BE"
            exit_k, done = k, True
            break
        if k > fill:
            if stage == 0 and ((h[k] >= tp1) if long else (l[k] <= tp1)):
                if tp2 is None:
                    realized += rem * gain(tp1)
                    rem, reason, exit_k, done = 0.0, "TP1", k, True
                else:
                    realized += 0.5 * gain(tp1)
                    rem, stage, cur_sl = 0.5, 1, pf
            elif stage == 1 and tp2 is not None and ((h[k] >= tp2) if long else (l[k] <= tp2)):
                if tp3 is None:
                    realized += rem * gain(tp2)
                    rem, reason, exit_k, done = 0.0, "TP2", k, True
                else:
                    realized += 0.3 * gain(tp2)
                    rem, stage = 0.2, 2
            elif stage == 2 and tp3 is not None and ((h[k] >= tp3) if long else (l[k] <= tp3)):
                realized += rem * gain(tp3)
                rem, reason, exit_k, done = 0.0, "TP3", k, True
        k += 1
    if rem > 0:
        realized += rem * gain(c[end_idx])
        exit_k = end_idx
        reason = "TIMEOUT"

    r_mult = (realized - cost_pct) / risk_eff
    return exit_k, {
        "R": r_mult, "reason": reason, "fill_idx": fill, "exit_idx": exit_k,
        "bars": exit_k - fill, "risk_pct": risk_eff,
    }


# ----------------------------------------------------------------- stats
def stats(trades: List[Dict[str, Any]]) -> Dict[str, float]:
    n = len(trades)
    if n == 0:
        return {"n": 0, "win": 0.0, "avgR": 0.0, "sumR": 0.0, "pf": 0.0, "mdd": 0.0}
    rs = [t["R"] for t in trades]
    wins = [x for x in rs if x > 0]
    losses = [-x for x in rs if x < 0]
    pf = (sum(wins) / sum(losses)) if losses else float("inf")
    eq = peak = mdd = 0.0
    for x in rs:
        eq += x
        peak = max(peak, eq)
        mdd = max(mdd, peak - eq)
    return {
        "n": n, "win": 100.0 * len(wins) / n, "avgR": sum(rs) / n,
        "sumR": sum(rs), "pf": pf, "mdd": mdd,
    }


def print_table(title: str, groups: Dict[str, List[Dict[str, Any]]]) -> None:
    print("\n== %s" % title)
    print("%-14s %5s %7s %8s %8s %6s %7s" % ("group", "n", "win%", "avgR", "sumR", "PF", "maxDD"))
    for key in sorted(groups):
        s = stats(groups[key])
        pf = "inf" if s["pf"] == float("inf") else "%.2f" % s["pf"]
        print("%-14s %5d %7.1f %8.2f %8.2f %6s %7.2f" % (
            key, s["n"], s["win"], s["avgR"], s["sumR"], pf, s["mdd"]))


# ----------------------------------------------------------------- walk-forward
def _slice(ss: Any, rows: List[Tuple[float, ...]], ts: List[float], sec: int, T: float, name: str):
    e = bisect.bisect_right(ts, T - sec) - 1
    if e + 1 < 100:
        return None, e
    return ss.build_tf(ss.Candles(rows[max(0, e - 159): e + 1]), name), e


def run_symbol(ss: Any, sym: str, H: Dict[str, List[Tuple[float, ...]]],
               btc: Dict[str, List[Tuple[float, ...]]], start_ts: int, args: argparse.Namespace
               ) -> Tuple[List[Dict[str, Any]], int, int]:
    ts = {tf: [r[0] for r in H[tf]] for tf in TFS}
    secs = {tf: ss.TF_MAP[tf][1] for tf in TFS}
    bts = {tf: [r[0] for r in btc[tf]] for tf in ("4h", "1h")}
    r5 = H["5m"]
    o5 = [r[1] for r in r5]
    h5 = [r[2] for r in r5]
    l5 = [r[3] for r in r5]
    c5 = [r[4] for r in r5]
    cost = 2.0 * (ss.FEE_PCT + args.slip)

    trades: List[Dict[str, Any]] = []
    signals = 0
    busy_until = -1
    btc_cache: Dict[Tuple[int, int], Dict[str, Any]] = {}
    i = bisect.bisect_left(ts["5m"], start_ts)
    n5 = len(r5)
    while i < n5 - 2:
        if i <= busy_until:
            i += 1
            continue
        T = ts["5m"][i] + secs["5m"]
        D: Dict[str, Any] = {}
        bad = False
        for tf in TFS:
            d, e = _slice(ss, H[tf], ts[tf], secs[tf], T, tf)
            if d is None:
                bad = True
                break
            D[tf] = d
        if bad:
            i += args.step
            continue

        ctx: Dict[str, Any] = {"ok": False, "btc_4h": "RANGE", "btc_1h": "RANGE"}
        if not sym.startswith("BTC_"):
            e4 = bisect.bisect_right(bts["4h"], T - secs["4h"]) - 1
            e1 = bisect.bisect_right(bts["1h"], T - secs["1h"]) - 1
            key = (e4, e1)
            if key not in btc_cache:
                b4, _ = _slice(ss, btc["4h"], bts["4h"], secs["4h"], T, "4h")
                b1, _ = _slice(ss, btc["1h"], bts["1h"], secs["1h"], T, "1h")
                btc_cache[key] = (
                    {"ok": True, "btc_4h": b4["trend"], "btc_1h": b1["trend"]} if b4 and b1 else ctx
                )
            ctx = btc_cache[key]

        price = c5[i]
        try:
            prof = ss.coin_volatility_profile(D, price)
            intel = ss._build_chart_intel(D, price)
            plan = ss.build_balanced_plan(D, price, prof, symbol="", ctx=ctx, why=[], intel=intel)
        except Exception as ex:  # keep walking on odd data
            print("warn %s @%d: %s" % (sym, i, ex), file=sys.stderr)
            i += args.step
            continue

        if plan and ss._is_top_tradable(plan) and plan["score"] >= args.min_score:
            signals += 1
            last, tr = simulate(plan, o5, h5, l5, c5, i, args.valid_bars, args.max_hold, cost)
            busy_until = last
            if tr:
                tr.update(
                    symbol=sym, side=plan["side"], score=plan["score"], grade=plan["grade"],
                    counter=bool(plan.get("counter")), confluence=bool(plan.get("confluence")),
                    model=plan.get("model_tag", ""),
                    time=datetime.fromtimestamp(T, timezone.utc).strftime("%Y-%m-%d %H:%M"),
                )
                trades.append(tr)
            i = max(i + 1, last + 1)
            continue
        i += args.step
    return trades, signals, len(trades)


def main() -> int:
    ap = argparse.ArgumentParser(description="Walk-forward backtest for signal_scanner")
    ap.add_argument("--module", default="signal_scanner")
    ap.add_argument("--symbols", default="")
    ap.add_argument("--days", type=int, default=21)
    ap.add_argument("--step", type=int, default=12, help="decision step in 5m bars (12 = hourly)")
    ap.add_argument("--valid-bars", type=int, default=24, help="limit order lifetime in 5m bars")
    ap.add_argument("--max-hold", type=int, default=288, help="max bars in trade (288 = 24h)")
    ap.add_argument("--slip", type=float, default=0.02, help="slippage %% per side")
    ap.add_argument("--min-score", type=float, default=0.0)
    ap.add_argument("--csv", default="backtest_trades.csv")
    args = ap.parse_args()

    ss = importlib.import_module(args.module)
    ss._session_bonus = lambda: 0.0  # live clock is meaningless in a backtest

    symbols = [ss.normalize_symbol(s) for s in (args.symbols or ss.DEFAULT_SYMBOLS).split(",") if s.strip()]
    symbols = list(dict.fromkeys(symbols))
    end = int(time.time())
    start = end - args.days * 86400

    def load(sym: str) -> Dict[str, List[Tuple[float, ...]]]:
        out = {}
        for tf in TFS:
            sec = ss.TF_MAP[tf][1]
            out[tf] = fetch_range(ss, sym, tf, start - 170 * sec, end)
        return out

    print("loading BTC context ...")
    btc_full = load("BTC_USDT")
    all_trades: List[Dict[str, Any]] = []
    total_signals = 0
    for sym in symbols:
        try:
            H = btc_full if sym == "BTC_USDT" else load(sym)
        except Exception as ex:
            print("skip %s: %s" % (sym, ex))
            continue
        if any(len(H[tf]) < 100 for tf in TFS):
            print("skip %s: not enough candles" % sym)
            continue
        tr, sig, _ = run_symbol(ss, sym, H, btc_full, start, args)
        total_signals += sig
        all_trades.extend(tr)
        s = stats(tr)
        print("%-10s signals %3d filled %3d sumR %6.2f" % (sym, sig, len(tr), s["sumR"]))

    print("\nsignals: %d | filled: %d | fill rate: %.0f%%" % (
        total_signals, len(all_trades), 100.0 * len(all_trades) / max(1, total_signals)))
    if not all_trades:
        print("no trades to analyse")
        return 0

    print_table("overall", {"all": all_trades})
    by: Dict[str, Dict[str, List[Dict[str, Any]]]] = {k: defaultdict(list) for k in
                                                       ("grade", "side", "type", "exit")}
    for t in all_trades:
        by["grade"][t["grade"]].append(t)
        by["side"][t["side"]].append(t)
        by["type"]["counter" if t["counter"] else "with-trend"].append(t)
        by["exit"][t["reason"]].append(t)
    for k, g in by.items():
        print_table("by " + k, g)

    with open(args.csv, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["time", "symbol", "side", "score", "grade", "counter",
                                          "confluence", "model", "R", "reason", "bars", "risk_pct"],
                           extrasaction="ignore")
        w.writeheader()
        w.writerows(all_trades)
    print("\ntrades saved to %s" % args.csv)
    print("Note: fewer than ~100 trades means the numbers are noise, not evidence.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
