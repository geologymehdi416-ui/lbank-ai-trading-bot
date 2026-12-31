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

_default_state = f".mini_bot_state_v4_{STRATEGY}.json"
STATE_PATH = (
    os.getenv("STATE_PATH_V4")
    or os.getenv("STATE_PATH")
    or _default_state
)

COOLDOWN_SEC = int(os.getenv("COOLDOWN_SEC", "1800"))
ATR_MULT = float(os.getenv("ATR_MULT", "1.5"))
SL_MIN_PCT = float(os.getenv("SL_MIN_PCT", "0.004"))
SL_MAX_PCT = float(os.getenv("SL_MAX_PCT", "0.02"))
MIN_RR = float(os.getenv("MIN_RR", "1.0"))
ADX_MAX = float(os.getenv("ADX_MAX", "25"))
ADX_MIN_TREND = float(os.getenv("ADX_MIN_TREND", "18"))
BREAKOUT_LOOKBACK = int(os.getenv("BREAKOUT_LOOKBACK", "24"))
TL_LOOKBACK = int(os.getenv("TL_LOOKBACK", "60"))
TL_MAX_BELOW_VWAP_PCT = float(os.getenv("TL_MAX_BELOW_VWAP_PCT", "0.015"))
COST_PCT = float(os.getenv("COST_PCT", "0.0012"))
MAX_HOLD_BARS = int(os.getenv("MAX_HOLD_BARS", "32"))
MAX_OPEN = int(os.getenv("MAX_OPEN", "2"))
MAX_ENTRY_DELAY_SEC = int(os.getenv("MAX_ENTRY_DELAY_SEC", "1200"))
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
            "User-Agent": "Mozilla/5.0 (compatible; mini-bot/4.3)",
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


def ema(values, n: int):
    e = values[0]
    for v in values[1:]:
        e += (v - e) * 2.0 / (n + 1)
    return e


def _fit_trendline(points):
    """Fit y = m*x + b over [(idx, price), ...]."""
    n = len(points)
    if n < 2:
        return None
    mx = sum(p[0] for p in points) / n
    my = sum(p[1] for p in points) / n
    denom = sum((p[0] - mx) ** 2 for p in points)
    if denom == 0:
        return None
    m = sum((p[0] - mx) * (p[1] - my) for p in points) / denom
    b = my - m * mx
    return m, b


def _swing_highs(rows, lookback=60, win=2):
    sub = rows[-lookback:]
    offset = len(rows) - len(sub)
    out = []
    for i in range(win, len(sub) - win):
        h = sub[i][1]
        if all(h >= sub[i - k][1] for k in range(1, win + 1)) and all(
            h >= sub[i + k][1] for k in range(1, win + 1)
        ):
            out.append((offset + i, h))
    return out


def analyze_trendline_reclaim(rows, lookback=TL_LOOKBACK):
    """
    Detect a descending trendline breakout + demand/reclaim box + LONG plan
    matching the ATOMUSDT chart style, guarded against deep below-VWAP downtrends.
    """
    if len(rows) < lookback + 5:
        return None

    vw = vwap(rows)
    n = len(rows)
    _, cur_h, cur_l, price, _ = rows[-1]
    if price < vw * (1.0 - TL_MAX_BELOW_VWAP_PCT):
        return None

    highs = _swing_highs(rows, lookback=lookback, win=2)
    if len(highs) < 2:
        return None

    desc = [highs[0]]
    for idx, px in highs[1:]:
        if px <= desc[-1][1] * 1.005:
            desc.append((idx, px))
    if len(desc) < 2:
        return None

    fit = _fit_trendline(desc[-3:])
    if not fit:
        return None
    slope, intercept = fit
    if slope >= 0:
        return None

    _, prev_h, prev_l, prev_c, _ = rows[-2]
    line_prev = slope * (n - 2) + intercept
    line_now = slope * (n - 1) + intercept

    broke_recently = (prev_c > line_prev or prev_h > line_prev) or (price > line_now)
    if not broke_recently:
        return None

    box_rows = rows[-12:-1]
    box_low = min(r[2] for r in box_rows)
    box_high = max(r[3] for r in box_rows)
    reclaim_zone_ok = cur_l <= max(line_now, box_high) * 1.015 and price >= box_low

    atr, adx = atr_adx(rows)
    if not reclaim_zone_ok or atr <= 0:
        return None

    prior_highs = [r[1] for r in rows[-lookback:-2] if r[1] > price * 1.03]
    tp = max(prior_highs) if prior_highs else price + max(atr * 4.0, (price - box_low) * 2.5)

    sl_pad = max(atr * 0.4, price * 0.004)
    sl = max(box_low - sl_pad, price * (1.0 - SL_MAX_PCT))
    if sl >= price:
        sl = price * (1.0 - SL_MIN_PCT)

    rr = net_rr(price, sl, tp)
    if rr < MIN_RR:
        return None

    return {
        "price": price,
        "vwap": vw,
        "adx": adx,
        "side": "LONG",
        "tag": "TL-Reclaim",
        "why": "",
        "plan": {
            "entry": price,
            "sl": sl,
            "tp": tp,
            "rr": rr,
            "pattern": "TL_BREAK_RECLAIM",
            "box_low": box_low,
            "trendline_now": line_now,
        },
    }


def analyze_trend(rows):
    """Trendline reclaim first, then breakout of recent range or VWAP pullback in EMA100 direction."""
    price = rows[-1][3]
    prev_close = rows[-2][3]
    vw = vwap(rows)
    atr, adx = atr_adx(rows)

    tl = analyze_trendline_reclaim(rows)
    if tl and tl.get("plan"):
        return tl

    lb = min(BREAKOUT_LOOKBACK, len(rows) - 2)
    prior = rows[-(lb + 1) : -1]
    trend = ema([r[3] for r in rows], 100)

    hi_break = price > max(r[1] for r in prior) and price > trend and price > vw
    lo_break = price < min(r[2] for r in prior) and price < trend and price < vw

    recent_low = min(r[2] for r in rows[-6:-1])
    recent_high = max(r[1] for r in rows[-6:-1])
    long_pullback = (
        price > trend
        and price > vw
        and prev_close <= vw * 1.003
        and price > prev_close
        and recent_low <= vw * 1.004
    )
    short_pullback = (
        price < trend
        and price < vw
        and prev_close >= vw * 0.997
        and price < prev_close
        and recent_high >= vw * 0.996
    )

    side = "WAIT"
    tag = "Breakout"
    if hi_break:
        side, tag = "LONG", "BO-Long"
    elif long_pullback:
        side, tag = "LONG", "PB-Long"
    elif lo_break:
        side, tag = "SHORT", "BO-Short"
    elif short_pullback:
        side, tag = "SHORT", "PB-Short"

    a = {"price": price, "vwap": vw, "adx": adx, "side": side, "tag": tag, "plan": None, "why": ""}
    if side == "WAIT":
        a["why"] = "شکست یا پول‌بک معتبر نداریم"
        return a
    if adx < ADX_MIN_TREND:
        a["why"] = f"روند ضعیف (ADX {adx:.0f})"
        return a

    sign = 1 if side == "LONG" else -1
    sl_dist = min(max(atr * ATR_MULT, price * SL_MIN_PCT), price * SL_MAX_PCT)
    sl, tp = price - sign * sl_dist, price + sign * 2.2 * sl_dist
    rr = net_rr(price, sl, tp)
    if rr < MIN_RR:
        a["why"] = f"R:R کم ({rr:.2f})"
    else:
        a["plan"] = {"entry": price, "sl": sl, "tp": tp, "rr": rr, "pattern": tag}
    return a


def analyze(rows):
    return analyze_trend(rows) if STRATEGY == "trend" else analyze_reversion(rows)


def check_exit(pos, rows):
    last_eval = int(pos.get("last_eval_ts", pos["candle_ts"]))
    entry, sl, tp = pos["entry"], pos["sl"], pos["tp"]
    sign = 1 if pos["side"] == "LONG" else -1
    risk = abs(entry - sl) + entry * COST_PCT
    for ts, h, l, c, _ in rows:
        if ts <= last_eval:
            continue
        worst, best = (l, h) if sign > 0 else (h, l)
        if (worst - sl) * sign <= 0:
            outcome, px = "SL", sl
        elif (best - tp) * sign >= 0:
            outcome, px = "TP", tp
        elif ts - pos["candle_ts"] >= MAX_HOLD_BARS * CANDLE_SEC:
            outcome, px = "TIME", c
        else:
            continue
        return outcome, ((px - entry) * sign - entry * COST_PCT) / risk, ts
    return None


def stats(rs):
    if not rs:
        return "معامله‌ای نیست"
    wins = [r for r in rs if r > 0]
    loss = -sum(r for r in rs if r <= 0)
    eq = peak = dd = 0.0
    for r in rs:
        eq += r
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
    pf = f"{sum(wins) / loss:.2f}" if loss > 0 else "∞"
    return (
        f"n={len(rs)} | برد={100 * len(wins) / len(rs):.0f}% | R={eq:+.2f} | "
        f"میانگین={eq / len(rs):+.3f} | PF={pf} | MaxDD={dd:.2f}R"
    )


def fetch_history(sym: str, days: int):
    inst = f"{sym.split('_')[0]}-USDT-SWAP"
    need, after, raw = days * 96, None, []
    while len(raw) < need:
        params = {"instId": inst, "bar": "15m", "limit": 100}
        if after:
            params["after"] = after
        url = f"{OKX_BASE}/api/v5/market/history-candles?" + urllib.parse.urlencode(params)
        try:
            batch = _http_get_json(url).get("data") or []
        except Exception as e:
            print(f"[HISTORY ERR {sym}] {e}")
            break
        if not batch:
            break
        raw.extend(batch)
        after = batch[-1][0]
        time.sleep(0.15)
    dedup = {}
    for x in raw:
        ts = int(x[0]) // 1000
        if ts + CANDLE_SEC <= time.time():
            dedup[ts] = (ts, float(x[2]), float(x[3]), float(x[4]), float(x[5]))
    return [dedup[k] for k in sorted(dedup)]


def simulate(rows):
    trades, pos, free_at = [], None, 0
    for i in range(119, len(rows)):
        ts = rows[i][0]
        if pos and ts > pos["candle_ts"]:
            done = check_exit(pos, [rows[i]])
            if done:
                trades.append((done[2], done[1]))
                pos, free_at = None, ts + CANDLE_SEC + COOLDOWN_SEC
        if pos is None and ts + CANDLE_SEC >= free_at:
            a = analyze(rows[i - 119 : i + 1])
            if a["plan"]:
                pos = {**a["plan"], "side": a["side"], "candle_ts": ts, "last_eval_ts": ts}
    return trades


def backtest(days: int):
    global STRATEGY
    history = {sym: fetch_history(sym, days) for sym in dict.fromkeys(SYMBOLS)}
    current = STRATEGY
    for STRATEGY in ("reversion", "trend"):
        print(f"\n=== {STRATEGY} ===")
        everything = []
        for sym, rows in history.items():
            if len(rows) < 200:
                print(f"{sym}: داده کافی نیست (n={len(rows)})")
                continue
            trades = simulate(rows)
            everything += trades
            print(f"{sym} ({len(rows) / 96:.0f}d): {stats([r for _, r in trades])}")
        print(f"کل (بدون محدودیت MAX_OPEN): {stats([r for _, r in sorted(everything)])}")
    STRATEGY = current


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="do not save or send")
    ap.add_argument("--force-send", action="store_true")
    ap.add_argument("--reset-state", action="store_true")
    ap.add_argument("--backtest", type=int, metavar="DAYS")
    args = ap.parse_args()

    if args.backtest:
        backtest(args.backtest)
        return

    state = empty_state() if args.reset_state else load_state(STATE_PATH)
    cooldowns = state["cooldowns"]
    now_ts = int(time.time())
    lines = [f"<b>📊 Mini Bot v4.3 ({STRATEGY})</b>"]
    data = {s: fetch_klines(s) for s in dict.fromkeys(SYMBOLS)}
    closed_msgs = {}

    still = []
    for p in state["open"]:
        rows = data.get(p["symbol"], ([], ""))[0]
        done = check_exit(p, rows)
        if done:
            outcome, r, _ = done
            state["closed"].append({**p, "outcome": outcome, "r": r, "closed_ts": now_ts})
            cooldowns[p["symbol"]] = {"until_ts": now_ts + COOLDOWN_SEC}
            closed_msgs[p["symbol"]] = f"بسته شد: <b>{outcome}</b> ({r:+.2f}R)"
        else:
            if rows:
                p["last_eval_ts"] = max(rows[-1][0], p.get("last_eval_ts", 0))
            still.append(p)
    state["open"] = still

    for sym, (rows, src) in data.items():
        name = html.escape(sym)
        if len(rows) < 120:
            lines.append(f"• {name}: داده ناقص (n={len(rows)})")
        else:
            a = analyze(rows[-120:])
            last_ts = rows[-1][0]
            delay = now_ts - (last_ts + CANDLE_SEC)
            pos = next((x for x in state["open"] if x["symbol"] == sym), None)
            why = a["why"]
            if pos is None and a["plan"]:
                if cooldowns.get(sym, {}).get("until_ts", 0) > now_ts:
                    why = "کول‌داون"
                elif delay > MAX_ENTRY_DELAY_SEC:
                    why = f"سیگنال دیر شده ({delay // 60}m)"
                elif len(state["open"]) >= MAX_OPEN:
                    why = "سقف پوزیشن باز"
                else:
                    pos = {
                        **a["plan"], "symbol": sym, "side": a["side"],
                        "candle_ts": last_ts, "last_eval_ts": last_ts,
                        "ts": now_ts, "src": src,
                    }
                    state["open"].append(pos)
            if pos:
                pat = pos.get("pattern") or a.get("tag") or pos["side"]
                lvl = (
                    f"فعال ({pos['side']} / {html.escape(str(pat))}): ورود {fmt_px(pos['entry'])} | "
                    f"SL {fmt_px(pos['sl'])} | TP {fmt_px(pos['tp'])} | "
                    f"R:R خالص 1:{net_rr(pos['entry'], pos['sl'], pos['tp']):.2f}"
                )
            else:
                lvl = f"بدون ورود: {why}"
            lines.append(
                f"• <b>{name}</b> [{src}]: {fmt_px(a['price'])} | VWAP {fmt_px(a['vwap'])} | "
                f"ADX {a['adx']:.0f} | <b>{a['side']}</b> <i>({a['tag']} · {fmt_ts(last_ts)})</i>\n  └ {lvl}"
            )
        if sym in closed_msgs:
            lines.append(f"  └ {closed_msgs[sym]}")

    lines.append(f"ژورنال: باز={len(state['open'])} | {stats([x['r'] for x in state['closed']])}")
    report = "\n".join(lines)

    if not args.dry_run:
        save_state(STATE_PATH, state)
    print(report)
    if args.force_send or not args.dry_run:
        send_tg(report)


if __name__ == "__main__":
    main()
