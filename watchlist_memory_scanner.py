#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
watchlist_memory_scanner.py
---------------------------
Stateful watchlist analyzer with persistent JSON memory.
Tracks selected symbols, remembers previous setups/levels,
and delivers clear, trader-grade analysis with changes and invalidations.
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
    """
    Measures real candle strength and short-term price shift on 5m and 15m
    (ignoring 1m noise).
    """
    score = 0.0
    for tf_name, weight in (("5m", 1.3), ("15m", 1.7)):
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
        score += weight * max(-2.2, min(2.2, shift_pct * 1.6))
    return score


def _describe_action_status(side: str, price: float, entry: float) -> str:
    if price <= 0 or entry <= 0:
        return "نیاز به بررسی دستی روی چارت"
    diff_pct = (entry - price) / price * 100.0
    if abs(diff_pct) <= 0.15:
        return (
            "قیمت در محدوده ورود شورت است؛ با کندل نزولی تایید روی 5m/15m بررسی شود"
            if side == "SHORT"
            else "قیمت در محدوده ورود لانگ است؛ با کندل صعودی تایید روی 5m/15m بررسی شود"
        )
    if side == "SHORT":
        if diff_pct > 0:
            return (
                f"قیمت {diff_pct:.2f}% پایین‌تر از ورود شورت ({fmt_price(entry)}) است؛ "
                f"منتظر پول‌بک رو به بالا به این محدوده و تایید برگشت نزولی بمانید"
            )
        return (
            f"قیمت {abs(diff_pct):.2f}% از ورود شورت ({fmt_price(entry)}) عبور کرده؛ "
            f"در صورت بازگشت مجدد با ضعف صعودی بررسی شود"
        )
    else:
        if diff_pct < 0:
            return (
                f"قیمت {abs(diff_pct):.2f}% بالاتر از ورود لانگ ({fmt_price(entry)}) است؛ "
                f"منتظر اصلاح رو به پایین به این محدوده و تایید حمایت بمانید"
            )
        return (
            f"قیمت {diff_pct:.2f}% زیر ورود لانگ ({fmt_price(entry)}) است؛ "
            f"در صورت بازگشت بالای سطح با تایید کندلی بررسی شود"
        )


def _build_trader_analysis(
    desired_side: str,
    t4: str,
    t1: str,
    t15: str,
    mom: float,
    price: float,
    entry: float,
    sl: float,
    tp1: float,
    pd_: Optional[Dict[str, Any]],
    sweep_obj: Optional[Dict[str, Any]],
    mss_obj: Optional[Dict[str, Any]],
    zone: Optional[Dict[str, Any]],
    rr1: float,
) -> str:
    dir_fa = "لانگ (خرید)" if desired_side == "LONG" else "شورت (فروش)"
    htf_align = (
        "هم‌راستا با روند کلان"
        if (desired_side == "LONG" and t4 == "UP" and t1 == "UP")
        or (desired_side == "SHORT" and t4 == "DOWN" and t1 == "DOWN")
        else "اصلاحی در دل روند ترکیبی"
    )
    mom_txt = (
        "صعودی قوی"
        if mom >= 1.5
        else "صعودی ملایم"
        if mom > 0.3
        else "نزولی قوی"
        if mom <= -1.5
        else "نزولی ملایم"
        if mom < -0.3
        else "متعادل"
    )

    parts: List[str] = [
        f"ستاپ {dir_fa} ({htf_align}) | مومنتوم 5m/15m: {mom_txt} ({mom:+.2f})."
    ]

    if sweep_obj and mss_obj:
        parts.append(
            f"ساختار: سوئیپ نقدینگی {sweep_obj['pool_type']} در {sweep_obj['tf']} همراه با شکست ساختار (MSS) و حرکت پرقدرت."
        )
    elif sweep_obj:
        parts.append(
            f"ساختار: شکار نقدینگی {sweep_obj['pool_type']} در {sweep_obj['tf']} و واکنش به سطح کلیدی."
        )
    elif mss_obj:
        parts.append(f"ساختار: شکست ساختار کوتاه‌مدت (MSS) در {mss_obj['tf']}.")
    else:
        parts.append("ساختار: حرکت هم‌جهت با روند و فشار کندل‌های اخیر 5m/15m.")

    if zone:
        parts.append(f"ناحیه کلیدی: {zone['kind']} ({zone['tf']}).")
    if pd_:
        parts.append(f"موقعیت فعلی در موج: {pd_['zone']} ({pd_['pos']:.0f}%).")

    parts.append(
        f"پلن معامله: ورود {fmt_price(entry)}، حد ضرر {fmt_price(sl)} و تارگت اول {fmt_price(tp1)} (RR خالص {rr1:.2f})."
    )
    invalidation_txt = (
        f"با تثبیت قیمت بالای {fmt_price(sl)} سناریوی شورت باطل می‌شود."
        if desired_side == "SHORT"
        else f"با تثبیت قیمت زیر {fmt_price(sl)} سناریوی لانگ باطل می‌شود."
    )
    parts.append(invalidation_txt)
    return " ".join(parts)


def _reconcile_plan_direction(raw: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    D = raw["D"]
    price = float(raw["price"])
    prof = raw.get("prof", {})
    plan = raw.get("plan")

    t4 = D["4h"]["trend"]
    t1 = D["1h"]["trend"]
    t15 = D["15m"]["trend"]
    mom = _candle_momentum(D)
    pd_ = premium_discount(D, price)

    pen = float(prof.get("sweep_pen_atr", 0.05))
    buf_atr = float(prof.get("sl_buf_atr", 0.35))
    atr15 = max(float(D["15m"]["atr"]), price * 1e-4)

    desired_side: Optional[str] = None
    if t4 == "DOWN" and t1 == "DOWN":
        sw_long = detect_sweep(D["15m"], "LONG", 24, pen) or detect_sweep(D["5m"], "LONG", 24, pen)
        if t15 == "UP" and mom >= 2.2 and sw_long:
            desired_side = "LONG"
        elif mom <= 1.2:
            desired_side = "SHORT"
        else:
            desired_side = None
    elif t4 == "UP" and t1 == "UP":
        sw_short = detect_sweep(D["15m"], "SHORT", 24, pen) or detect_sweep(D["5m"], "SHORT", 24, pen)
        if t15 == "DOWN" and mom <= -2.2 and sw_short:
            desired_side = "SHORT"
        elif mom >= -1.2:
            desired_side = "LONG"
        else:
            desired_side = None
    else:
        score = (
            (1.5 if t4 == "UP" else -1.5 if t4 == "DOWN" else 0.0)
            + (1.5 if t1 == "UP" else -1.5 if t1 == "DOWN" else 0.0)
            + (1.2 if t15 == "UP" else -1.2 if t15 == "DOWN" else 0.0)
            + (0.9 * max(-3.0, min(3.0, mom)))
        )
        if score >= 1.6:
            desired_side = "LONG"
        elif score <= -1.6:
            desired_side = "SHORT"
        else:
            desired_side = None

    if not desired_side:
        return None

    sweep_obj = detect_sweep(D["15m"], desired_side, 24, pen) or detect_sweep(
        D["5m"], desired_side, 24, pen
    )
    mss_obj = detect_displacement_mss(D["15m"], desired_side, sweep_obj) or detect_displacement_mss(
        D["5m"], desired_side, sweep_obj
    )
    zone = pick_ict_zone([D["15m"], D["5m"]], desired_side, price)

    if plan and plan.get("side") == desired_side:
        entry = float(plan["entry"])
        sl = float(plan["sl"])
        tp1 = float(plan["tp1"])
        risk_pct = abs(sl - entry) / entry * 100.0 if entry > 0 else 0.5
        cost = 2.0 * FEE_PCT
        rr1 = max(0.5, (abs(tp1 - entry) / entry * 100.0 - cost) / max(0.1, risk_pct + cost))
        status = _describe_action_status(desired_side, price, entry)
        analysis_fa = _build_trader_analysis(
            desired_side,
            t4,
            t1,
            t15,
            mom,
            price,
            entry,
            sl,
            tp1,
            pd_,
            sweep_obj or plan.get("sweep"),
            mss_obj or plan.get("mss"),
            zone,
            rr1,
        )
        return {
            **plan,
            "side": desired_side,
            "entry": entry,
            "sl": sl,
            "tp1": tp1,
            "status": status,
            "sweep": sweep_obj or plan.get("sweep"),
            "mss": mss_obj or plan.get("mss"),
            "analysis_fa": analysis_fa,
        }

    if desired_side == "SHORT":
        entry = price
        if zone:
            z_mid = (zone["bottom"] + zone["top"]) / 2.0
            if z_mid >= price * 0.998 and abs(z_mid - price) / price * 100.0 <= MAX_ENTRY_DIST_PCT:
                entry = 0.35 * price + 0.65 * z_mid
        sl = max(entry * (1.0 + max(MIN_STOP_PCT, 0.85) / 100.0), entry + (0.95 + buf_atr) * atr15)
        if sweep_obj and sweep_obj["extreme"] > entry:
            sl = max(sl, sweep_obj["extreme"] + 0.30 * atr15)
        sl = min(sl, entry * (1.0 + MAX_STOP_PCT / 100.0))
        risk_pct = max(MIN_STOP_PCT, abs(sl - entry) / entry * 100.0)
        sl = entry * (1.0 + risk_pct / 100.0)
        tp1 = entry * (1.0 - max(0.95, 1.75 * risk_pct) / 100.0)
    else:
        entry = price
        if zone:
            z_mid = (zone["bottom"] + zone["top"]) / 2.0
            if z_mid <= price * 1.002 and abs(z_mid - price) / price * 100.0 <= MAX_ENTRY_DIST_PCT:
                entry = 0.35 * price + 0.65 * z_mid
        sl = min(entry * (1.0 - max(MIN_STOP_PCT, 0.85) / 100.0), entry - (0.95 + buf_atr) * atr15)
        if sweep_obj and sweep_obj["extreme"] < entry:
            sl = min(sl, sweep_obj["extreme"] - 0.30 * atr15)
        sl = max(sl, entry * (1.0 - MAX_STOP_PCT / 100.0))
        risk_pct = max(MIN_STOP_PCT, abs(sl - entry) / entry * 100.0)
        sl = entry * (1.0 - risk_pct / 100.0)
        tp1 = entry * (1.0 + max(0.95, 1.75 * risk_pct) / 100.0)

    cost = 2.0 * FEE_PCT
    rr1 = max(0.5, (abs(tp1 - entry) / entry * 100.0 - cost) / max(0.1, risk_pct + cost))
    status = _describe_action_status(desired_side, price, entry)
    analysis_fa = _build_trader_analysis(
        desired_side, t4, t1, t15, mom, price, entry, sl, tp1, pd_, sweep_obj, mss_obj, zone, rr1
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
            f"روند (4h/1h/15m): "
            f"{t_old.get('4h')}/{t_old.get('1h')}/{t_old.get('15m')} → "
            f"{t_new.get('4h')}/{t_new.get('1h')}/{t_new.get('15m')}"
        )

    if prev.get("has_setup") and not curr.get("has_setup"):
        changes.append("ستاپ قبلی لغو یا نامشخص شد (انتظار شفافیت)")
    elif not prev.get("has_setup") and curr.get("has_setup"):
        changes.append(f"ستاپ جدید {curr.get('side')} شکل گرفت")
    elif prev.get("has_setup") and curr.get("has_setup"):
        if prev.get("side") != curr.get("side"):
            changes.append(f"تغییر جهت از {prev.get('side')} به {curr.get('side')}")
        if prev.get("entry") != curr.get("entry"):
            changes.append(
                f"ورود: {fmt_price(float(prev['entry']))} → {fmt_price(float(curr['entry']))}"
            )
        if prev.get("sl") != curr.get("sl"):
            changes.append(
                f"حد ضرر: {fmt_price(float(prev['sl']))} → {fmt_price(float(curr['sl']))}"
            )
        if prev.get("status") != curr.get("status"):
            changes.append(f"تغییر شرط اقدام: {prev.get('status')} → {curr.get('status')}")

    prev_sw = (prev.get("sweep_pool"), prev.get("sweep_tf"))
    curr_sw = (curr.get("sweep_pool"), curr.get("sweep_tf"))
    if curr.get("sweep_pool") and prev_sw != curr_sw:
        changes.append(f"سوئیپ جدید: {curr.get('sweep_pool')} ({curr.get('sweep_tf')})")

    return changes


def format_memory_report(
    items: List[Dict[str, Any]],
    only_changed: bool = False,
) -> str:
    shown = [x for x in items if (x["changes"] or not only_changed)]
    active_count = sum(1 for x in items if x["curr"].get("has_setup"))
    lines: List[str] = [
        f"🧠 <b>گزارش تریدری حافظه‌دار واچ‌لیست (5m/15m/1H/4H)</b> — {local_now()}",
        f"تحت نظر: <b>{len(items)}</b> | ستاپ فعال: <b>{active_count}</b> | نمایش‌داده‌شده: <b>{len(shown)}</b>",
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
        lines.append(f"📌 <b>{sym}</b> | قیمت: <code>{px}</code> | {html.escape(tr_txt)}")

        if changes:
            lines.append("• تغییر نسبت به قبل: " + html.escape(" | ".join(changes)))
        else:
            lines.append("• تغییر نسبت به قبل: بدون تغییر")

        if curr.get("has_setup"):
            side_badge = "🟢 LONG" if curr.get("side") == "LONG" else "🔴 SHORT"
            lines.append(
                f"• جهت و سطوح: <b>{side_badge}</b> | "
                f"ورود: <code>{fmt_price(float(curr['entry']))}</code> | "
                f"SL: <code>{fmt_price(float(curr['sl']))}</code> | "
                f"TP1: <code>{fmt_price(float(curr['tp1']))}</code>"
            )
            lines.append(f"• شرط ورود و اقدام: {html.escape(str(curr['status']))}")
            lines.append(f"• تحلیل تریدر: {html.escape(str(curr['analysis_fa']))}")
        else:
            lines.append("• جهت و سطوح: بدون ستاپ قطعی (عدم هم‌راستایی کافی تایم‌فریم و مومنتوم)")
            lines.append("• شرط ورود و اقدام: صبر برای شفاف شدن حرکت و تایید کندل در 5m/15m")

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
