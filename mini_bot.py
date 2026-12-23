#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
mini_bot.py - Minimal standalone VWAP scanner + journal + Telegram sender.
Analysis-only (NO order execution).
"""
import argparse
import html
import json
import os
import time
import urllib.parse
import urllib.request

BASE = os.getenv("LBANK_BASE_URL", "https://api.lbkex.com").rstrip("/")
SYMBOLS = os.getenv("SYMBOLS", "BTC_USDT,ETH_USDT,SOL_USDT").split(",")
STATE_PATH = os.getenv("STATE_PATH", ".mini_bot_state.json")


def fetch_klines(sym: str, tf: str = "minute15", size: int = 120):
    url = f"{BASE}/v2/kline.do?" + urllib.parse.urlencode(
        {"symbol": sym.lower(), "size": size, "type": tf, "time": int(time.time()) - size * 900}
    )
    req = urllib.request.Request(url, headers={"User-Agent": "mini-bot/1.0"})
    with urllib.request.urlopen(req, timeout=10) as r:
        data = json.loads(r.read().decode("utf-8", "replace"))
    rows = data.get("data") if isinstance(data, dict) else []
    out = []
    for x in rows or []:
        try:
            out.append((int(float(x[0])), float(x[2]), float(x[3]), float(x[4]), float(x[5])))
        except Exception:
            pass
    return out


def vwap(rows, n: int = 64):
    sub = rows[-n:]
    pv = sum(((h + l + c) / 3.0) * v for _, h, l, c, v in sub)
    vv = sum(v for _, _, _, _, v in sub)
    return (pv / vv) if vv > 0 else sub[-1][3]


def load_state(path: str):
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict):
                d.setdefault("open", [])
                d.setdefault("closed", [])
                return d
        except Exception:
            pass
    return {"open": [], "closed": []}


def save_state(path: str, d):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def send_tg(text: str):
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat:
        print("[WARN] Telegram env missing; skipped send.")
        return
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    body = json.dumps({"chat_id": chat, "text": text[:3900], "parse_mode": "HTML"}).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10):
        pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    state = load_state(STATE_PATH)
    lines = ["<b>Mini VWAP Report</b>"]

    for raw in SYMBOLS:
        sym = raw.strip().upper()
        if not sym:
            continue
        rows = fetch_klines(sym)
        if len(rows) < 30:
            lines.append(f"• {html.escape(sym)}: داده ناقص")
            continue
        price = rows[-1][3]
        vw = vwap(rows)
        side = "LONG" if price < vw * 0.996 else ("SHORT" if price > vw * 1.004 else "WAIT")
        lines.append(f"• <b>{html.escape(sym)}</b>: {price:.4f} | VWAP {vw:.4f} | {side}")

        # ثبت ساده در ژورنال اگر باز نباشد
        if side in ("LONG", "SHORT") and not any(x["symbol"] == sym for x in state["open"]):
            sl = price * (0.99 if side == "LONG" else 1.01)
            tp = vw
            state["open"].append({"symbol": sym, "side": side, "entry": price, "sl": sl, "tp": tp, "ts": int(time.time())})

        # بررسی بسته شدن روی آخرین کندل‌ها
        still = []
        for pos in state["open"]:
            if pos["symbol"] != sym:
                still.append(pos)
                continue
            closed_now = None
            for _, h, l, _, _ in rows[-5:]:
                if pos["side"] == "LONG":
                    if l <= pos["sl"]:
                        closed_now = ("SL", -1.0)
                        break
                    if h >= pos["tp"]:
                        closed_now = ("TP", 1.5)
                        break
                else:
                    if h >= pos["sl"]:
                        closed_now = ("SL", -1.0)
                        break
                    if l <= pos["tp"]:
                        closed_now = ("TP", 1.5)
                        break
            if closed_now:
                state["closed"].append({**pos, "outcome": closed_now[0], "r": closed_now[1], "closed_ts": int(time.time())})
            else:
                still.append(pos)
        state["open"] = still

    total_r = sum(x.get("r", 0.0) for x in state["closed"])
    lines.append(f"ژورنال: باز={len(state['open'])} | بسته={len(state['closed'])} | R={total_r:+.2f}")
    report = "\n".join(lines)

    save_state(STATE_PATH, state)
    print(report)
    if not args.dry_run:
        send_tg(report)


if __name__ == "__main__":
    main()
