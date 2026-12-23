#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
mini_bot.py - Standalone VWAP scanner + journal + Telegram sender.
Analysis-only (NO order execution).
"""
import argparse
import datetime
import html
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = os.getenv("LBANK_BASE_URL", "https://api.lbkex.com").rstrip("/")
OKX_BASE = os.getenv("OKX_BASE_URL", "https://www.okx.com").rstrip("/")
KRAKEN_BASE = os.getenv("KRAKEN_BASE_URL", "https://api.kraken.com").rstrip("/")
BINANCE_BASE = os.getenv("BINANCE_BASE_URL", "https://api.binance.com").rstrip("/")
COINGECKO_BASE = os.getenv("COINGECKO_BASE_URL", "https://api.coingecko.com").rstrip("/")

SYMBOLS = [
    s.strip().upper()
    for s in os.getenv("SYMBOLS", "BTC_USDT,ETH_USDT,SOL_USDT").split(",")
    if s.strip()
]
STATE_PATH = os.getenv("STATE_PATH", ".mini_bot_state_v2.json")

COOLDOWN_SEC = int(os.getenv("COOLDOWN_SEC", "1800"))
STALE_WARN_HOURS = float(os.getenv("STALE_WARN_HOURS", "2.0"))
SL_PCT = float(os.getenv("SL_PCT", "0.01"))
ENTRY_BAND_PCT = float(os.getenv("ENTRY_BAND_PCT", "0.004"))

CG_IDS = {
    "BTC": "bitcoin",
    "ETH": "ethereum",
    "SOL": "solana",
    "XRP": "ripple",
    "DOGE": "dogecoin",
    "BNB": "binancecoin",
    "ADA": "cardano",
    "AVAX": "avalanche-2",
    "LINK": "chainlink",
    "TON": "the-open-network",
}

KRAKEN_PAIRS = {
    "BTC": "XBTUSDT",
    "ETH": "ETHUSDT",
    "SOL": "SOLUSDT",
    "XRP": "XRPUSDT",
    "DOGE": "DOGEUSDT",
}


def _http_get_json(url: str, timeout: int = 12):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (compatible; mini-bot/1.9)",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _finalize_rows(dedup: dict):
    rows = [dedup[k] for k in sorted(dedup)]
    return rows[-120:]


def fetch_lbank_klines(sym: str, tf: str = "minute15", size: int = 120):
    params = {"symbol": sym.lower(), "size": size, "type": tf}
    url = f"{BASE}/v2/kline.do?" + urllib.parse.urlencode(params)
    try:
        data = _http_get_json(url)
    except Exception as e:
        print(f"[LBANK KLINE ERR {sym}] {e}")
        return []
    rows = data.get("data") if isinstance(data, dict) else []
    dedup = {}
    for x in rows or []:
        if not isinstance(x, (list, tuple)) or len(x) < 6:
            continue
        try:
            ts = int(float(x[0]))
            if ts > 10**11:
                ts //= 1000
            h, l, c, v = float(x[2]), float(x[3]), float(x[4]), float(x[5])
            if min(h, l, c) <= 0 or h < l or v < 0:
                continue
            dedup[ts] = (ts, h, l, c, v)
        except Exception:
            continue
    return _finalize_rows(dedup)


def fetch_okx_candles(inst_id: str, bar: str = "15m", limit: int = 120):
    url = f"{OKX_BASE}/api/v5/market/candles?" + urllib.parse.urlencode(
        {"instId": inst_id, "bar": bar, "limit": limit}
    )
    try:
        data = _http_get_json(url)
    except Exception as e:
        print(f"[OKX KLINE ERR {inst_id}] {e}")
        return []
    rows = data.get("data") if isinstance(data, dict) else []
    dedup = {}
    for x in rows or []:
        if not isinstance(x, list) or len(x) < 6:
            continue
        try:
            ts = int(float(x[0]))
            if ts > 10**11:
                ts //= 1000
            h, l, c, v = float(x[2]), float(x[3]), float(x[4]), float(x[5])
            if min(h, l, c) <= 0 or h < l or v < 0:
                continue
            dedup[ts] = (ts, h, l, c, v)
        except Exception:
            continue
    return _finalize_rows(dedup)


def fetch_okx_swap_klines(sym: str, bar: str = "15m", limit: int = 120):
    base = sym.split("_")[0].upper()
    return fetch_okx_candles(f"{base}-USDT-SWAP", bar=bar, limit=limit)


def fetch_okx_spot_klines(sym: str, bar: str = "15m", limit: int = 120):
    base = sym.split("_")[0].upper()
    return fetch_okx_candles(f"{base}-USDT", bar=bar, limit=limit)


def fetch_kraken_klines(sym: str, interval: int = 15):
    base = sym.split("_")[0].upper()
    pair = KRAKEN_PAIRS.get(base, f"{base}USDT")
    url = f"{KRAKEN_BASE}/0/public/OHLC?" + urllib.parse.urlencode(
        {"pair": pair, "interval": interval}
    )
    try:
        data = _http_get_json(url)
    except Exception as e:
        print(f"[KRAKEN KLINE ERR {sym}] {e}")
        return []
    res = data.get("result") if isinstance(data, dict) else None
    if not isinstance(res, dict):
        return []
    series = next((v for k, v in res.items() if k != "last" and isinstance(v, list)), [])
    dedup = {}
    for x in series:
        if not isinstance(x, list) or len(x) < 7:
            continue
        try:
            ts = int(float(x[0]))
            h, l, c, v = float(x[2]), float(x[3]), float(x[4]), float(x[6])
            if min(h, l, c) <= 0 or h < l or v < 0:
                continue
            dedup[ts] = (ts, h, l, c, v)
        except Exception:
            continue
    return _finalize_rows(dedup)


def fetch_binance_klines(sym: str, interval: str = "15m", limit: int = 120):
    pair = sym.replace("_", "").upper()
    url = f"{BINANCE_BASE}/api/v3/klines?" + urllib.parse.urlencode(
        {"symbol": pair, "interval": interval, "limit": limit}
    )
    try:
        data = _http_get_json(url)
    except Exception as e:
        print(f"[BINANCE KLINE ERR {sym}] {e}")
        return []
    if not isinstance(data, list):
        return []
    dedup = {}
    for x in data:
        if not isinstance(x, list) or len(x) < 6:
            continue
        try:
            ts = int(float(x[0]))
            if ts > 10**11:
                ts //= 1000
            h, l, c, v = float(x[2]), float(x[3]), float(x[4]), float(x[5])
            if min(h, l, c) <= 0 or h < l or v < 0:
                continue
            dedup[ts] = (ts, h, l, c, v)
        except Exception:
            continue
    return _finalize_rows(dedup)


def fetch_coingecko_klines(sym: str):
    base = sym.split("_")[0].upper()
    coin_id = CG_IDS.get(base)
    if not coin_id:
        return []
    url = f"{COINGECKO_BASE}/api/v3/coins/{coin_id}/market_chart?" + urllib.parse.urlencode(
        {"vs_currency": "usd", "days": "1"}
    )
    try:
        data = _http_get_json(url)
    except Exception as e:
        print(f"[CG KLINE ERR {sym}] {e}")
        return []
    prices = data.get("prices") if isinstance(data, dict) else []
    dedup = {}
    for pt in prices or []:
        if not isinstance(pt, list) or len(pt) < 2:
            continue
        try:
            ts = int(float(pt[0]))
            if ts > 10**11:
                ts //= 1000
            px = float(pt[1])
            if px <= 0:
                continue
            dedup[ts] = (ts, px, px, px, 1.0)
        except Exception:
            continue
    return _finalize_rows(dedup)


def fetch_ticker(sym: str):
    url = f"{BASE}/v2/ticker/24hr.do?" + urllib.parse.urlencode({"symbol": sym.lower()})
    try:
        data = _http_get_json(url)
        rows = data.get("data") if isinstance(data, dict) else None
        if isinstance(rows, list) and rows:
            t = rows[0].get("ticker") if isinstance(rows[0], dict) else rows[0]
            if isinstance(t, dict) and t.get("latest"):
                return float(t["latest"])
    except Exception as e:
        print(f"[TICKER ERR {sym}] {e}")
    return None


def fetch_klines(sym: str):
    providers = [
        ("OKX-SWAP", lambda: fetch_okx_swap_klines(sym)),
        ("OKX-SPOT", lambda: fetch_okx_spot_klines(sym)),
        ("LBank", lambda: fetch_lbank_klines(sym)),
        ("Kraken", lambda: fetch_kraken_klines(sym)),
        ("Binance", lambda: fetch_binance_klines(sym)),
        ("CoinGecko", lambda: fetch_coingecko_klines(sym)),
    ]
    best_rows, best_src = [], "None"
    for name, fn in providers:
        rows = fn()
        if len(rows) >= 30:
            return rows, name
        if len(rows) > len(best_rows):
            best_rows, best_src = rows, name

    px = fetch_ticker(sym)
    if px:
        now_ts = int(time.time())
        synth = [(now_ts - (30 - i) * 900, px, px, px, 1.0) for i in range(30)]
        return synth, "TickerSynth"
    return best_rows, best_src


def vwap(rows, n: int = 64):
    sub = rows[-n:]
    pv = sum(((h + l + c) / 3.0) * v for _, h, l, c, v in sub)
    vv = sum(v for _, _, _, _, v in sub)
    return (pv / vv) if vv > 0 else sub[-1][3]


def build_levels(side: str, price: float, vw: float, sl_pct: float = SL_PCT):
    if side == "LONG":
        entry = price
        sl = price * (1.0 - sl_pct)
        tp = vw
    elif side == "SHORT":
        entry = price
        sl = price * (1.0 + sl_pct)
        tp = vw
    else:
        return None

    risk = abs(entry - sl)
    reward = abs(tp - entry)
    rr = (reward / risk) if risk > 0 else 0.0
    return {"entry": entry, "sl": sl, "tp": tp, "rr": rr}


def fmt_ts(ts: int) -> str:
    return datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).strftime(
        "%m-%d %H:%M UTC"
    )


def fmt_px(px: float) -> str:
    if px >= 1000:
        return f"{px:.2f}"
    if px >= 10:
        return f"{px:.3f}"
    return f"{px:.4f}"


def load_state(path: str):
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict):
                d.setdefault("open", [])
                d.setdefault("closed", [])
                d.setdefault("cooldowns", {})
                return d
        except Exception as e:
            print(f"[STATE WARN] {e}")
    return {"open": [], "closed": [], "cooldowns": {}}


def save_state(path: str, d):
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def send_tg(text: str) -> bool:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat:
        print("[WARN] TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID missing; skipped send.")
        return False

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    for mode in ("HTML", None):
        payload = {
            "chat_id": chat,
            "text": text[:3900],
            "disable_web_page_preview": True,
        }
        if mode:
            payload["parse_mode"] = mode
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=12) as resp:
                print("[TG OK]", resp.read().decode("utf-8", "replace")[:200])
                return True
        except urllib.error.HTTPError as e:
            print(
                f"[TG HTTP {e.code} mode={mode}] "
                + e.read().decode("utf-8", "replace")[:300]
            )
            if mode is None:
                return False
        except Exception as e:
            print(f"[TG ERR mode={mode}] {e}")
            return False
    return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force-send", action="store_true")
    ap.add_argument("--reset-state", action="store_true")
    args = ap.parse_args()

    state = (
        {"open": [], "closed": [], "cooldowns": {}}
        if args.reset_state
        else load_state(STATE_PATH)
    )
    cooldowns = state.setdefault("cooldowns", {})
    now_ts = int(time.time())
    lines = ["<b>Mini VWAP Report (v1.9 - SWAP)</b>"]
    stale_items = []

    for sym in dict.fromkeys(SYMBOLS):
        rows, src = fetch_klines(sym)
        if len(rows) < 30:
            lines.append(f"• {html.escape(sym)}: داده ناقص (n={len(rows)})")
            continue

        last_ts, _, _, price, _ = rows[-1]
        age_hours = (now_ts - last_ts) / 3600.0
        if age_hours > STALE_WARN_HOURS:
            stale_items.append(f"{sym}={age_hours:.1f}h({src})")

        vw = vwap(rows)
        low_band = vw * (1.0 - ENTRY_BAND_PCT)
        high_band = vw * (1.0 + ENTRY_BAND_PCT)
        side = "LONG" if price < low_band else ("SHORT" if price > high_band else "WAIT")

        still = []
        closed_now_msg = None
        for p in state["open"]:
            if p["symbol"] != sym:
                still.append(p)
                continue
            last_eval = int(p.get("last_eval_ts", p.get("candle_ts", 0)))
            closed = None
            for _, h, l, _, _ in [r for r in rows if r[0] > last_eval]:
                if p["side"] == "LONG":
                    if l <= p["sl"]:
                        closed = ("SL", -1.0)
                        break
                    if h >= p["tp"]:
                        closed = ("TP", 1.5)
                        break
                else:
                    if h >= p["sl"]:
                        closed = ("SL", -1.0)
                        break
                    if l <= p["tp"]:
                        closed = ("TP", 1.5)
                        break
            if closed:
                state["closed"].append(
                    {**p, "outcome": closed[0], "r": closed[1], "closed_ts": now_ts}
                )
                cooldowns[sym] = {
                    "until_ts": max(now_ts, last_ts) + COOLDOWN_SEC,
                    "side": p["side"],
                    "outcome": closed[0],
                }
                closed_now_msg = f"بسته شد: <b>{closed[0]}</b> ({closed[1]:+.1f}R)"
            else:
                p["last_eval_ts"] = last_ts
                still.append(p)
        state["open"] = still

        cd = cooldowns.get(sym)
        in_cooldown = bool(cd and int(cd.get("until_ts", 0)) > max(now_ts, last_ts))

        pos = next((x for x in state["open"] if x["symbol"] == sym), None)
        if side in ("LONG", "SHORT") and pos is None and not in_cooldown:
            plan = build_levels(side, price, vw, SL_PCT)
            pos = {
                "symbol": sym,
                "side": side,
                "entry": plan["entry"],
                "sl": plan["sl"],
                "tp": plan["tp"],
                "candle_ts": last_ts,
                "last_eval_ts": last_ts,
                "ts": now_ts,
                "src": src,
            }
            state["open"].append(pos)

        if pos:
            risk = abs(pos["entry"] - pos["sl"])
            reward = abs(pos["tp"] - pos["entry"])
            rr = (reward / risk) if risk > 0 else 0.0
            lvl = (
                f"فعال ({pos['side']}): "
                f"ورود {fmt_px(pos['entry'])} | "
                f"SL {fmt_px(pos['sl'])} | "
                f"TP {fmt_px(pos['tp'])} | "
                f"R:R 1:{rr:.2f}"
            )
        elif side in ("LONG", "SHORT") and not in_cooldown:
            plan = build_levels(side, price, vw, SL_PCT)
            lvl = (
                f"پیشنهاد ({side}): "
                f"ورود {fmt_px(plan['entry'])} | "
                f"SL {fmt_px(plan['sl'])} | "
                f"TP {fmt_px(plan['tp'])} | "
                f"R:R 1:{plan['rr']:.2f}"
            )
        else:
            ref_side = "LONG" if price < vw else "SHORT"
            plan = build_levels(ref_side, price, vw, SL_PCT)
            reason = "کول‌داون" if in_cooldown else "WAIT"
            lvl = (
                f"بدون ورود ({reason}) | سناریو {ref_side}: "
                f"ورود {fmt_px(plan['entry'])} | "
                f"SL {fmt_px(plan['sl'])} | "
                f"TP {fmt_px(plan['tp'])}"
            )

        cd_tag = ""
        if in_cooldown and pos is None:
            rem_min = max(1, int((int(cd["until_ts"]) - max(now_ts, last_ts)) / 60))
            cd_tag = f" | ⏸ کول‌داون {rem_min}m"

        lines.append(
            f"• <b>{html.escape(sym)}</b> [{src}]: {fmt_px(price)} | VWAP {fmt_px(vw)} | "
            f"<b>{side}</b> <i>({fmt_ts(last_ts)})</i>{cd_tag}\n"
            f"  └ {lvl}"
        )
        if closed_now_msg:
            lines.append(f"  └ {closed_now_msg}")

    if stale_items:
        lines.append("⚠️ تاخیر کندل: " + ", ".join(stale_items))

    total_r = sum(float(x.get("r", 0.0)) for x in state["closed"])
    lines.append(
        f"ژورنال: باز={len(state['open'])} | بسته={len(state['closed'])} | R={total_r:+.2f}"
    )
    report = "\n".join(lines)

    save_state(STATE_PATH, state)
    print(report)
    if args.force_send or (not args.dry_run):
        send_tg(report)


if __name__ == "__main__":
    main()
