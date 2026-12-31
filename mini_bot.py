#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
mini_bot.py - Standalone VWAP scanner + Trendline Reclaim + journal + Telegram sender.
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

SYMBOLS = [
    s.strip().upper()
    for s in os.getenv("SYMBOLS", "BTC_USDT,ETH_USDT,SOL_USDT").split(",")
    if s.strip()
]
STRATEGY = os.getenv("STRATEGY", "trend").lower()  # trend | reversion
if STRATEGY not in ("trend", "reversion"):
    raise SystemExit("STRATEGY must be trend or reversion")
STATE_PATH = os.getenv("STATE_PATH_V4", f".mini_bot_state_v4_{STRATEGY}.json")

COOLDOWN_SEC = int(os.getenv("COOLDOWN_SEC", "1800"))
ATR_MULT = float(os.getenv("ATR_MULT", "1.5"))
SL_MIN_PCT = float(os.getenv("SL_MIN_PCT", "0.004"))
SL_MAX_PCT = float(os.getenv("SL_MAX_PCT", "0.02"))
MIN_RR = float(os.getenv("MIN_RR", "1.0"))
ADX_MAX = float(os.getenv("ADX_MAX", "25"))
ADX_MIN_TREND = float(os.getenv("ADX_MIN_TREND", "18"))
BREAKOUT_LOOKBACK = int(os.getenv("BREAKOUT_LOOKBACK", "24"))
TL_LOOKBACK = int(os.getenv("TL_LOOKBACK", "60"))
COST_PCT = float(os.getenv("COST_PCT", "0.0012"))
MAX_HOLD_BARS = int(os.getenv("MAX_HOLD_BARS", "32"))
MAX_OPEN = int(os.getenv("MAX_OPEN", "2"))
MAX_ENTRY_DELAY_SEC = int(os.getenv("MAX_ENTRY_DELAY_SEC", "300"))
ENTRY_BAND_PCT = float(os.getenv("ENTRY_BAND_PCT", "0.004"))

CANDLE_SEC = 900  # 15m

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
            "User-Agent": "Mozilla/5.0 (compatible; mini-bot/4.2)",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _finalize_rows(dedup: dict):
    rows = [dedup[k] for k in sorted(dedup)]
    return rows[-150:]


def _parse_rows(series, vol_idx: int = 5):
    """Rows are [ts, open, high, low, close, ...]; returns (ts, h, l, c, v)."""
    dedup = {}
    for x in series or []:
        if not isinstance(x, (list, tuple)) or len(x) <= vol_idx:
            continue
        try:
            ts = int(float(x[0]))
            if ts > 10**11:
                ts //= 1000
            h, l, c, v = float(x[2]), float(x[3]), float(x[4]), float(x[vol_idx])
            if min(h, l, c) <= 0 or h < l or v < 0:
                continue
            dedup[ts] = (ts, h, l, c, v)
        except (TypeError, ValueError):
            continue
    return _finalize_rows(dedup)


def fetch_lbank_klines(sym: str, tf: str = "minute15", size: int = 150):
    params = {
        "symbol": sym.lower(),
        "size": size,
        "type": tf,
        "time": int(time.time()) - size * CANDLE_SEC,
    }
    url = f"{BASE}/v2/kline.do?" + urllib.parse.urlencode(params)
    try:
        data = _http_get_json(url)
    except Exception as e:
        print(f"[LBANK KLINE ERR {sym}] {e}")
        return []
    return _parse_rows(data.get("data") if isinstance(data, dict) else [])


def fetch_okx_candles(inst_id: str, bar: str = "15m", limit: int = 150):
    url = f"{OKX_BASE}/api/v5/market/candles?" + urllib.parse.urlencode(
        {"instId": inst_id, "bar": bar, "limit": limit}
    )
    try:
        data = _http_get_json(url)
    except Exception as e:
        print(f"[OKX KLINE ERR {inst_id}] {e}")
        return []
    return _parse_rows(data.get("data") if isinstance(data, dict) else [])


def fetch_okx_swap_klines(sym: str):
    base = sym.split("_")[0].upper()
    return fetch_okx_candles(f"{base}-USDT-SWAP")


def fetch_okx_spot_klines(sym: str):
    base = sym.split("_")[0].upper()
    return fetch_okx_candles(f"{base}-USDT")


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
    return _parse_rows(series, vol_idx=6)


def fetch_binance_klines(sym: str, interval: str = "15m", limit: int = 150):
    pair = sym.replace("_", "").upper()
    url = f"{BINANCE_BASE}/api/v3/klines?" + urllib.parse.urlencode(
        {"symbol": pair, "interval": interval, "limit": limit}
    )
    try:
        data = _http_get_json(url)
    except Exception as e:
        print(f"[BINANCE KLINE ERR {sym}] {e}")
        return []
    return _parse_rows(data if isinstance(data, list) else [])


def fetch_klines(sym: str):
    providers = [
        ("OKX-SWAP", fetch_okx_swap_klines),
        ("OKX-SPOT", fetch_okx_spot_klines),
        ("LBank", fetch_lbank_klines),
        ("Kraken", fetch_kraken_klines),
        ("Binance", fetch_binance_klines),
    ]
    best_rows, best_src = [], "None"
    for name, fn in providers:
        now_ts = int(time.time())
        rows = [r for r in fn(sym) if r[0] + CANDLE_SEC <= now_ts]
        if len(rows) >= 120:
            return rows, name
        if len(rows) > len(best_rows):
            best_rows, best_src = rows, name
    return best_rows, best_src


def vwap(rows, n: int = 64):
    sub = rows[-n:]
    pv = sum(((h + l + c) / 3.0) * v for _, h, l, c, v in sub)
    vv = sum(v for _, _, _, _, v in sub)
    return (pv / vv) if vv > 0 else sub[-1][3]


def atr_adx(rows, n: int = 14):
    atr = plus = minus = adx = 0.0
    count = 0
    for i in range(1, len(rows)):
        _, h, l, _, _ = rows[i]
        _, ph, pl, pc, _ = rows[i - 1]
        tr = max(h - l, abs(h - pc), abs(l - pc))
        up, down = h - ph, pl - l
        pdm = up if up > down and up > 0 else 0.0
        mdm = down if down > up and down > 0 else 0.0
        k = 1.0 / min(i, n)
        atr += (tr - atr) * k
        plus += (pdm - plus) * k
        minus += (mdm - minus) * k
        if i >= n:
            total = plus + minus
            dx = 100.0 * abs(plus - minus) / total if total > 0 else 0.0
            count += 1
            adx += (dx - adx) / min(count, n)
    return atr, adx


def net_rr(entry: float, sl: float, tp: float) -> float:
    cost = entry * COST_PCT
    risk = abs(entry - sl) + cost
    return max(0.0, abs(tp - entry) - cost) / risk if risk > 0 else 0.0


def analyze_reversion(rows):
    price = rows[-1][3]
    vw = vwap(rows)
    atr, adx = atr_adx(rows)
    dist = price / vw - 1.0
    side = "LONG" if dist < -ENTRY_BAND_PCT else ("SHORT" if dist > ENTRY_BAND_PCT else "WAIT")
    a = {"price": price, "vwap": vw, "adx": adx, "side": side, "tag": "VWAP-Rev", "plan": None, "why": ""}
    if side == "WAIT":
        a["why"] = "نزدیک VWAP"
        return a
    sl_dist = min(max(atr * ATR_MULT, price * SL_MIN_PCT), price * SL_MAX_PCT)
    sl = price - sl_dist if side == "LONG" else price + sl_dist
    rr = net_rr(price, sl, vw)
    if adx > ADX_MAX:
        a["why"] = f"بازار رونددار (ADX {adx:.0f})"
    elif rr < MIN_RR:
        a["why"] = f"R:R کم ({rr:.2f})"
    else:
        a["plan"] = {"entry": price, "sl": sl, "tp": vw, "rr": rr, "pattern": "VWAP_REV"}
    return a


def fmt_ts(ts: int) -> str:
    return datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).strftime(
        "%m-%d %H:%M UTC"
    )


def fmt_px(px: float) -> str:
    if px >= 1000:
        return f"{px:.2f}"
    if px >= 10:
        return f"{px:.3f}"
    if px >= 0.01:
        return f"{px:.4f}"
    return f"{px:.8f}"


def empty_state():
    return {"open": [], "closed": [], "cooldowns": {}}


def load_state(path: str):
    if not os.path.exists(path):
        return empty_state()
    try:
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
        if not isinstance(d, dict):
            raise ValueError("state is not a JSON object")
    except Exception as e:
        raise SystemExit(f"[STATE ERR] cannot read {path}: {e}")
    for key, value in empty_state().items():
        d.setdefault(key, value)
    return d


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
        print("[WARN] TELEGRAM_
