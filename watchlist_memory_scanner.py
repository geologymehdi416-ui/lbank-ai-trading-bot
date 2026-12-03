#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
watchlist_memory_scanner.py
---------------------------
Stateful watchlist analyzer with persistent JSON memory.
Tracks only selected symbols, remembers previous setups/levels,
and highlights changes in analysis, entry zones, sweeps, and invalidations.
"""
from __future__ import annotations

import argparse
import html
import json
import os
import sys
import time
from typing import Any, Dict, List, Optional

from signal_scanner import (
    FEE_PCT,
    MAX_ENTRY_DIST_PCT,
    MAX_STOP_PCT,
    MIN_STOP_PCT,
    analyze_symbol,
    detect_displacement_mss,
    detect_sweep,
    fmt_price,
    local_now,
    normalize_symbol,
    pick_ict_zone,
    premium_discount,
    send_telegram,
    split_message,
    to_plain,
    write_report_file,
)

DEFAULT_MEMORY_FILE = os.getenv("WATCHLIST_MEMORY_FILE", "watchlist_memory.json")
DEFAULT_WATCHLIST = os.getenv(
    "WATCHLIST_SYMBOLS",
    "BTC_USDT,ETH_USDT,SOL_USDT,LTC_USDT,AGT_USDT,HYPE_USDT,XAUT_USDT,PAXG_USDT,ZEC_USDT",
)


def load_memory(path: str) -> Dict[str, Any]:
    if not os.path.exists(path):
        return {"updated_at": None, "symbols": {}}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("symbols"), dict):
            return data
    except (OSError, json.JSONDecodeError, TypeError):
        pass
    return {"updated_at": None, "symbols": {}}


def save_memory(path: str, memory: Dict[str, Any]) -> None:
    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(memory, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, path)


def _candle_momentum(D: Dict[str, Any]) -> float:
    score = 0.0
    for tf_name, weight in (("5m", 1.2), ("15m", 1.5)):
        d = D.get(tf_name)
        if not d:
            continue
        cs = d["cs"]
        a = max(float(d["atr"]), 1e-12)
        n = len(cs)
        if n < 6:
            continue
        for i in range(n - 5, n):
            body = cs.c[i] - cs.o[i]
            rng = max(cs.h[i] - cs.l[i], 1e-12)
            strength = max(-1.5, min(1.5, body / a))
            close_pos = (cs.c[i] - cs.l[i]) / rng
            bias_c = (close_pos - 0.5) * 2.0
            score += weight * (0.65 * strength + 0.35 * bias_c)

        shift_pct = ((cs.c[-1] - cs.c[-6]) / max(cs.c[-6], 1e-12)) * 100.0
        score += weight * max(-2.0, min(2.0, shift_pct * 1.5))
    return score


def _reconcile_plan_direction(raw: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """
    Ensures the setup direction aligns with higher-timeframe trend + real candle momentum,
    rebuilding a clean entry/SL/TP1 when flipping between LONG and SHORT.
    """
    D = raw["D"]
    price = float(raw["price"])
    prof = raw.get("prof", {})
    plan = raw.get("plan")

    t4 = D["4h"]["trend"]
    t1 = D["1h"]["trend"]
    t15 = D["15m"]["trend"]
    mom = _candle_momentum(D)

    htf_bias = 0.0
    htf_bias += 2.0 if t4 == "UP" else (-2.0 if t4 == "DOWN" else 0.0)
    htf_bias += 1.5 if t1 == "UP" else (-1.5 if t1 == "DOWN" else 0.0)
    htf_bias += 0.8 if t15 == "UP" else (-0.8 if t15 == "DOWN" else 0.0)
    combined = htf_bias + 0.8 * max(-3.0, min(3.0, mom))

    desired_side: Optional[str] = None
    if t4 == "DOWN" and t1 == "DOWN" and mom <= 1.2:
        desired_side = "SHORT"
    elif t4 == "UP" and t1 == "UP" and mom >= -1.2:
        desired_side = "LONG"
    elif combined >= 1.4:
        desired_side = "LONG"
    elif combined <= -1.4:
        desired_side = "SHORT"

    if plan and (not desired_side or plan.get("side") == desired_side):
        return plan

    if not desired_side:
        return plan

    atr15 = max(float(D["15m"]["atr"]), price * 1e-4)
    buf_atr = float(prof.get("sl_buf_atr", 0.35))
    pen = float(prof.get("sweep_pen_atr", 0.05))
    sweep_obj = detect_sweep(D["15m"], desired_side, 24, pen) or detect_sweep(
        D["5m"], desired_side, 24, pen
    )
    mss_obj = detect_displacement_mss(D["15m"], desired_side, sweep_obj) or detect_displacement_mss(
        D["5m"], desired_side, sweep_obj
    )
    zone = pick_ict_zone([D["15m"], D["5m"]], desired_side, price)

    if desired_side == "SHORT":
        entry = price
        if zone:
            z_mid = (zone["bottom"] + zone["top"]) / 2.0
            if z_mid >= price * 0.998 and abs(z_mid - price) / price * 100.0 <= MAX_ENTRY_DIST_PCT:
                entry = 0.4 * price + 0.6 * z_mid
        sl = max(entry * (1.0 + max(MIN_STOP_PCT, 0.75) / 100.0), entry + (0.85 + buf_atr) * atr15)
        if sweep_obj and sweep_obj["extreme"] > entry:
            sl = max(sl, sweep_obj["extreme"] + 0.25 * atr15)
        sl = min(sl, entry * (1.0 + MAX_STOP_PCT / 100.0))
        risk_pct = max(MIN_STOP_PCT, abs(sl - entry) / entry * 100.0)
        sl = entry * (1.0 + risk_pct / 100.0)
        tp1 = entry * (1.0 - max(0.85, 1.6 * risk_pct) / 100.0)
    else:
        entry = price
        if zone:
            z_mid = (zone["bottom"] + zone["top"]) / 2.0
            if z_mid <= price * 1.002 and abs(z_mid - price) / price * 100.0 <= MAX_ENTRY_DIST_PCT:
                entry = 0.4 * price + 0.6 * z_mid
        sl = min(entry * (1.0 - max(MIN_STOP_PCT, 0.75) / 100.0), entry - (0.85 + buf_atr) * atr15)
        if sweep_obj and sweep_obj["extreme"] < entry:
            sl = min(sl, sweep_obj["extreme"] - 0.25 * atr15)
        sl = max(sl, entry * (1.0 - MAX_STOP_PCT / 100.0))
        risk_pct = max(MIN_STOP_PCT, abs(sl - entry) / entry * 100.0)
        sl = entry * (1.0 - risk_pct / 100.0)
        tp1 = entry * (1.0 + max(0.85, 1.6 * risk_pct) / 100.0)

    dist_pct = (entry - price) / price * 100.0
    cost = 2.0 * FEE_PCT
    rr1 = (abs(tp1 - entry) / entry * 100.0 - cost) / (risk_pct + cost)
    pd_ = premium_discount(D, price)
    zone_txt = f" در ناحیه {pd_['zone']}" if pd_ else ""
    dir_fa = "لانگ (خرید)" if desired_side == "LONG" else "شورت (فروش)"
    status = (
        "محدوده ورود فعال؛ با تأیید کندل بررسی شود"
        if abs(dist_pct) <= 0.15
        else (
            f"منتظر رسیدن قیمت به محدوده شورت ({dist_pct:+.2f}%)"
            if desired_side == "SHORT"
            else f"منتظر رسیدن قیمت به محدوده لانگ ({dist_pct:+.2f}%)"
        )
    )
    analysis_fa = (
        f"ستاپ {dir_fa} (4H {t4} / 1H {t1} / 15m {t15}){zone_txt} "
        f"هم‌راستا با مومنتوم کندل‌ها ({mom:+.2f})؛ تارگت اول با RR خالص {rr1:.2f} "
        f"و باطل‌شدن فراتر از SL ({fmt_price(sl)}) تنظیم شد."
    )
    return {
        "side": desired_side,
        "entry": entry,
        "sl": sl,
        "tp1": tp1,
        "status": status,
        "sweep": sweep_obj,
        "mss": mss_obj,
        "analysis_fa": analysis_fa,
    }


def _compact_snapshot(r: Dict[str, Any]) -> Dict[str, Any]:
    D = r["D"]
    plan = _reconcile_plan_direction(r) or {}
    sweep = plan.get("sweep") or {}
    return {
        "symbol": r["symbol"],
        "price": round(float(r["price"]), 8),
        "trends": {
            "4h": D["4h"]["trend"],
            "1h": D["1h"]["trend"],
            "15m": D["15m"]["trend"],
        },
        "has_setup": bool(plan),
        "side": plan.get("side"),
        "entry": round(float(plan["entry"]), 8) if plan.get("entry") is not None else None,
        "sl": round(float(plan["sl"]), 8) if plan.get("sl") is not None else None,
        "tp1": round(float(plan["tp1"]), 8) if plan.get("tp1") is not None else None,
        "status": plan.get("status"),
        "sweep_pool": sweep.get("pool_type"),
        "sweep_tf": sweep.get("tf"),
        "analysis_fa": plan.get("analysis_fa"),
        "last_seen_ts": int(time.time()),
    }


def _diff_with_memory(
    prev: Optional[Dict[str, Any]], curr: Dict[str, Any]
) -> List[str]:
    if not prev:
        return ["ثبت اولیه در حافظه"]

    changes: List[str] = []
    if prev.get("trends") != curr.get("trends"):
        t_old = prev.get("trends") or {}
        t_new = curr.get("trends") or {}
        changes.append(
            f"تغییر روند (4h/1h/15m): "
            f"{t_old.get('4h')}/{t_old.get('1h')}/{t_old.get('15m')} → "
            f"{t_new.get('4h')}/{t_new.get('1h')}/{t_new.get('15m')}"
        )

    if prev.get("has_setup") and not curr.get("has_setup"):
        changes.append("ستاپ قبلی از بین رفت یا باطل شد")
    elif not prev.get("has_setup") and curr.get("has_setup"):
        changes.append(f"ستاپ جدید {curr.get('side')} شکل گرفت")
    elif prev.get("has_setup") and curr.get("has_setup"):
        if prev.get("side") != curr.get("side"):
            changes.append(f"تغییر جهت ستاپ از {prev.get('side')} به {curr.get('side')}")
        if prev.get("entry") != curr.get("entry"):
            changes.append(
                f"به‌روزرسانی ورود از {fmt_price(float(prev['entry']))} به {fmt_price(float(curr['entry']))}"
            )
        if prev.get("sl") != curr.get("sl"):
            changes.append(
                f"به‌روزرسانی حد ضرر از {fmt_price(float(prev['sl']))} به {fmt_price(float(curr['sl']))}"
            )
        if prev.get("status") != curr.get("status"):
            changes.append(f"تغییر وضعیت: {prev.get('status')} → {curr.get('status')}")

    prev_sw = (prev.get("sweep_pool"), prev.get("sweep_tf"))
    curr_sw = (curr.get("sweep_pool"), curr.get("sweep_tf"))
    if curr.get("sweep_pool") and prev_sw != curr_sw:
        changes.append(f"شکار نقدینگی جدید: {curr.get('sweep_pool')} ({curr.get('sweep_tf')})")

    return changes


def format_memory_report(
    items: List[Dict[str, Any]],
    only_changed: bool = False,
) -> str:
    shown = [x for x in items if (x["changes"] or not only_changed)]
    lines: List[str] = [
        f"🧠 <b>تحلیل حافظه‌دار واچ‌لیست</b> — {local_now()}",
        f"تعداد ارزهای تحت نظر: <b>{len(items)}</b> | نمایش‌داده‌شده: <b>{len(shown)}</b>",
    ]

    if not shown:
        lines.append("")
        lines.append("⏸ در این نوبت تغییر جدیدی در ارزهای حافظه ثبت نشد.")
        return "\n".join(lines)

    for item in shown:
        curr = item["curr"]
        changes = item["changes"]
        sym = html.escape(curr["symbol"])
        px = fmt_price(float(curr["price"]))
        tr = curr["trends"]
        tr_txt = f"4H:{tr['4h']} | 1H:{tr['1h']} | 15m:{tr['15m']}"

        lines.append("")
        lines.append(f"📌 <b>{sym}</b> (قیمت: <code>{px}</code>) | {html.escape(tr_txt)}")

        if changes:
            lines.append("• تغییرات نسبت به قبل: " + html.escape(" | ".join(changes)))
        else:
            lines.append("• تغییرات نسبت به قبل: بدون تغییر ساختاری")

        if curr.get("has_setup"):
            lines.append(
                f"• ستاپ: <b>{html.escape(str(curr['side']))}</b> | "
                f"ورود: <code>{fmt_price(float(curr['entry']))}</code> | "
                f"SL: <code>{fmt_price(float(curr['sl']))}</code> | "
                f"TP1: <code>{fmt_price(float(curr['tp1']))}</code>"
            )
            lines.append(f"• وضعیت: {html.escape(str(curr['status']))}")
            lines.append(f"• تحلیل: {html.escape(str(curr['analysis_fa']))}")
        else:
            lines.append("• ستاپ: در این لحظه ستاپ تاییدشده یا آماده ورود ندارد")

    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Watchlist scanner with persistent JSON memory")
    ap.add_argument("--symbols", default="", help="Comma-separated symbols to add/scan")
    ap.add_argument("--memory-file", default=DEFAULT_MEMORY_FILE)
    ap.add_argument("--only-changed", action="store_true", help="Report only symbols with changes")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    memory = load_memory(args.memory_file)
    stored_symbols: Dict[str, Any] = memory.setdefault("symbols", {})

    cli_symbols = [normalize_symbol(s) for s in args.symbols.split(",") if s.strip()]
    if cli_symbols:
        symbols = list(dict.fromkeys(cli_symbols))
    elif stored_symbols:
        symbols = list(stored_symbols.keys())
    else:
        symbols = [normalize_symbol(s) for s in DEFAULT_WATCHLIST.split(",") if s.strip()]

    analyzed_items: List[Dict[str, Any]] = []
    for sym in symbols:
        try:
            raw = analyze_symbol(sym)
            curr = _compact_snapshot(raw)
            prev = stored_symbols.get(sym)
            changes = _diff_with_memory(prev, curr)
            analyzed_items.append({"prev": prev, "curr": curr, "changes": changes})
            stored_symbols[sym] = curr
        except Exception as exc:
            analyzed_items.append(
                {
                    "prev": stored_symbols.get(sym),
                    "curr": {
                        "symbol": sym,
                        "price": 0.0,
                        "trends": {"4h": "-", "1h": "-", "15m": "-"},
                        "has_setup": False,
                        "analysis_fa": f"خطا در دریافت داده: {exc}",
                    },
                    "changes": [f"خطا: {exc}"],
                }
            )

    memory["updated_at"] = int(time.time())
    save_memory(args.memory_file, memory)

    report = format_memory_report(analyzed_items, only_changed=args.only_changed)
    outbox: List[str] = []
    if args.dry_run:
        for chunk in split_message(report):
            print(chunk)
            outbox.append(to_plain(chunk))
    else:
        send_telegram(report)
        for chunk in split_message(report):
            outbox.append(to_plain(chunk))

    write_report_file(outbox)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
