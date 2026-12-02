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
    analyze_symbol,
    fmt_price,
    local_now,
    normalize_symbol,
    send_telegram,
    split_message,
    to_plain,
    write_report_file,
)

DEFAULT_MEMORY_FILE = os.getenv("WATCHLIST_MEMORY_FILE", "watchlist_memory.json")
DEFAULT_WATCHLIST = os.getenv("WATCHLIST_SYMBOLS", "BTC_USDT,ETH_USDT,SOL_USDT,LTC_USDT")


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


def _compact_snapshot(r: Dict[str, Any]) -> Dict[str, Any]:
    D = r["D"]
    plan = r.get("plan") or {}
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
