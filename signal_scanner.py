#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
signal_scanner.py
-----------------
Sniper Fibonacci, ICT Liquidity (BSL/SSL, Sweep, MSS, OB/FVG) &
5-pillar scanner with multi-source kline fallback, detailed error logging,
controlled Telegram delivery, and setup journal integration.
"""
from __future__ import annotations

import argparse
import html
import json
import logging
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

log = logging.getLogger("signal_scanner")


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
        return val if math.isfinite(val) else default
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(float(raw))
    except ValueError:
        return default


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


LBANK_SPOT_BASE = os.getenv("LBANK_SPOT_BASE_URL", "https://api.lbank.info").rstrip("/")
LBANK_FUTURES_BASE = os.getenv("LBANK_FUTURES_BASE_URL", "https://lbkperp.lbank.com").rstrip("/")
KUCOIN_BASE = os.getenv("KUCOIN_BASE_URL", "https://api.kucoin.com").rstrip("/")
CRYPTOCOMPARE_BASE = os.getenv("CRYPTOCOMPARE_BASE_URL", "https://min-api.cryptocompare.com").rstrip("/")

DEFAULT_SYMBOLS = os.getenv(
    "SYMBOLS",
    "BTC_USDT,ETH_USDT,SOL_USDT,XRP_USDT,BNB_USDT,DOGE_USDT,ADA_USDT,AVAX_USDT,"
    "LINK_USDT,LTC_USDT,SUI_USDT,AAVE_USDT,UNI_USDT,NEAR_USDT,ICP_USDT,"
    "RENDER_USDT,ONDO_USDT,PYTH_USDT,JUP_USDT,FIL_USDT,BCH_USDT",
)

CAPITAL_USDT = _env_float("CAPITAL_USDT", 1000.0)
RISK_PCT = _env_float("RISK_PCT", 0.50)
FEE_PCT = _env_float("FEE_PCT", 0.06)
TARGET_LEVERAGE = _env_float("TARGET_LEVERAGE", 5.0)
MAX_LEVERAGE = _env_float("MAX_LEVERAGE", 20.0)
MAX_ENTRY_DIST_PCT = _env_float("MAX_ENTRY_DIST_PCT", 2.5)
MIN_STOP_PCT = _env_float("MIN_STOP_PCT", 0.35)
MAX_STOP_PCT = _env_float("MAX_STOP_PCT", 4.50)
MAX_SETUPS_IN_REPORT = _env_int("MAX_SETUPS_IN_REPORT", 8)
REQUEST_INTERVAL_SEC = _env_float("REQUEST_INTERVAL_SEC", 0.10)

MIN_SEND_INTERVAL_SEC = _env_float("MIN_SEND_INTERVAL_SEC", 3600.0)
SEND_STATE_FILE = os.getenv("SEND_STATE_FILE", ".last_send_state.json")
ALLOW_DIRECT_TELEGRAM = _env_bool("TELEGRAM_SEND_FROM_SCANNER", True)

TREND_ARROW: Dict[str, str] = {
    "UP": "↑",
    "DOWN": "↓",
    "RANGE": "↔",
}

TF_SEC_MAP: Dict[str, int] = {
    "5m": 300,
    "15m": 900,
    "1h": 3600,
    "4h": 14400,
}

LBANK_SPOT_TF_MAP: Dict[str, str] = {
    "5m": "minute5",
    "15m": "minute15",
    "1h": "hour1",
    "4h": "hour4",
}

KUCOIN_TF_MAP: Dict[str, str] = {
    "5m": "5min",
    "15m": "15min",
    "1h": "1hour",
    "4h": "4hour",
}

_LAST_REQ_TS = 0.0


class ScanError(Exception):
    pass


class Candles:
    def __init__(self, rows: List[Tuple[int, float, float, float, float, float]]) -> None:
        self.rows = rows
        self.t: List[int] = [r[0] for r in rows]
        self.o: List[float] = [r[1] for r in rows]
        self.h: List[float] = [r[2] for r in rows]
        self.l: List[float] = [r[3] for r in rows]
        self.c: List[float] = [r[4] for r in rows]
        self.v: List[float] = [r[5] for r in rows]

    def __len__(self) -> int:
        return len(self.rows)


def _pace_request() -> None:
    global _LAST_REQ_TS
    if REQUEST_INTERVAL_SEC > 0:
        now = time.monotonic()
        wait = REQUEST_INTERVAL_SEC - (now - _LAST_REQ_TS)
        if wait > 0:
            time.sleep(wait)
        _LAST_REQ_TS = time.monotonic()


def http_json(
    url: str,
    body: Optional[Dict[str, Any]] = None,
    timeout: float = 15.0,
) -> Any:
    _pace_request()
    headers = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/124.0 Safari/537.36",
        "Accept": "application/json, text/plain, */*",
    }
    data: Optional[bytes] = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
        return json.loads(raw)
    except (urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError) as e:
        raise ScanError("HTTP error for %s: %s" % (url, e)) from e


def normalize_symbol(sym: str) -> str:
    s = re.sub(r"[^A-Za-z0-9_]", "", sym.strip().upper())
    if "_" not in s and s.endswith("USDT") and len(s) > 4:
        s = s[:-4] + "_USDT"
    return s


def _base_asset(symbol: str) -> str:
    return symbol.split("_", 1)[0].upper()


def _parse_klines_payload(
    payload: Any,
    interval_sec: int,
    reverse_order: bool = False,
    source_kind: str = "standard",
) -> Optional[Candles]:
    if source_kind == "cryptocompare":
        data_obj = payload.get("Data") if isinstance(payload, dict) else None
        rows_raw = data_obj.get("Data") if isinstance(data_obj, dict) else None
    else:
        rows_raw = payload.get("data") if isinstance(payload, dict) else payload

    if not isinstance(rows_raw, list) or not rows_raw:
        return None
    if reverse_order:
        rows_raw = list(reversed(rows_raw))

    parsed: Dict[int, Tuple[int, float, float, float, float, float]] = {}
    for r in rows_raw:
        try:
            if source_kind == "cryptocompare" and isinstance(r, dict):
                ts = int(float(r.get("time", 0)))
                o = float(r.get("open", 0))
                h = float(r.get("high", 0))
                l = float(r.get("low", 0))
                c = float(r.get("close", 0))
                v = float(r.get("volumeto", r.get("volumefrom", 0)) or 0)
            elif isinstance(r, (list, tuple)) and len(r) >= 6:
                ts = int(float(r[0]))
                if ts > 10**11:
                    ts //= 1000
                if reverse_order:
                    # KuCoin format: [time, open, close, high, low, volume, turnover]
                    o, c, h, l, v = (float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5]))
                else:
                    o, h, l, c, v = (float(x) for x in r[1:6])
            else:
                continue
        except (ValueError, TypeError):
            continue

        if ts <= 0 or min(o, h, l, c) <= 0 or h < l or v < 0:
            continue
        parsed[ts] = (ts, o, h, l, c, v)

    rows = [parsed[k] for k in sorted(parsed)]
    if rows and rows[-1][0] + interval_sec > time.time():
        rows.pop()
    if len(rows) < 60:
        return None
    return Candles(rows)


def _cc_url_for_tf(base: str, tf: str, size: int) -> str:
    if tf == "5m":
        return "%s/data/v2/histominute?fsym=%s&tsym=USD&limit=%d&aggregate=5" % (
            CRYPTOCOMPARE_BASE, urllib.parse.quote(base), size * 5 + 20
        )
    if tf == "15m":
        return "%s/data/v2/histominute?fsym=%s&tsym=USD&limit=%d&aggregate=15" % (
            CRYPTOCOMPARE_BASE, urllib.parse.quote(base), size * 15 + 30
        )
    if tf == "4h":
        return "%s/data/v2/histohour?fsym=%s&tsym=USD&limit=%d&aggregate=4" % (
            CRYPTOCOMPARE_BASE, urllib.parse.quote(base), size * 4 + 20
        )
    return "%s/data/v2/histohour?fsym=%s&tsym=USD&limit=%d&aggregate=1" % (
        CRYPTOCOMPARE_BASE, urllib.parse.quote(base), size + 20
    )


def fetch_klines(symbol: str, tf: str, size: int = 200) -> Candles:
    sec = TF_SEC_MAP.get(tf, 900)
    lb_tf = LBANK_SPOT_TF_MAP.get(tf, tf)
    kc_tf = KUCOIN_TF_MAP.get(tf, "15min")
    spot_sym = symbol.lower()
    contract = symbol.replace("_", "").lower()
    kc_sym = symbol.replace("_", "-")
    base = _base_asset(symbol)
    now_s = int(time.time())
    start_s = now_s - (size + 40) * sec

    candidates: List[Tuple[str, bool, str]] = [
        ("%s/v2/kline.do?symbol=%s&type=%s&size=%d" % (LBANK_SPOT_BASE, urllib.parse.quote(spot_sym), urllib.parse.quote(lb_tf), size), False, "standard"),
        ("%s/v1/kline.do?symbol=%s&type=%s&size=%d" % (LBANK_SPOT_BASE, urllib.parse.quote(spot_sym), urllib.parse.quote(lb_tf), size), False, "standard"),
        ("%s/fapi/v1/klines?symbol=%s&interval=%s&limit=%d" % (LBANK_FUTURES_BASE, urllib.parse.quote(contract), urllib.parse.quote(tf), size), False, "standard"),
        (
            "%s/api/v1/market/candles?type=%s&symbol=%s&startAt=%d&endAt=%d"
            % (KUCOIN_BASE, urllib.parse.quote(kc_tf), urllib.parse.quote(kc_sym), start_s, now_s),
            True,
            "standard",
        ),
        (_cc_url_for_tf(base, tf, size), False, "cryptocompare"),
    ]
    errs: List[str] = []
    for url, rev, kind in candidates:
        try:
            payload = http_json(url)
            cs = _parse_klines_payload(payload, sec, reverse_order=rev, source_kind=kind)
            if cs is not None:
                return cs
            errs.append("empty/short data from %s" % url.split("?")[0])
        except ScanError as e:
            errs.append(str(e))
    raise ScanError("No klines for %s (%s) -> %s" % (symbol, tf, " | ".join(errs[-2:])))


def fetch_price(symbol: str) -> Optional[float]:
    spot_sym = symbol.lower()
    contract = symbol.replace("_", "").lower()
    kc_sym = symbol.replace("_", "-")
    base = _base_asset(symbol)
    endpoints = [
        "%s/v2/ticker/price.do?symbol=%s" % (LBANK_SPOT_BASE, urllib.parse.quote(spot_sym)),
        "%s/v1/ticker.do?symbol=%s" % (LBANK_SPOT_BASE, urllib.parse.quote(spot_sym)),
        "%s/fapi/v1/ticker/price?symbol=%s" % (LBANK_FUTURES_BASE, urllib.parse.quote(contract)),
        "%s/api/v1/market/orderbook/level1?symbol=%s" % (KUCOIN_BASE, urllib.parse.quote(kc_sym)),
        "%s/data/price?fsym=%s&tsyms=USD" % (CRYPTOCOMPARE_BASE, urllib.parse.quote(base)),
    ]
    for url in endpoints:
        try:
            payload = http_json(url)
            if isinstance(payload, dict):
                if "USD" in payload and payload["USD"] is not None:
                    val = float(payload["USD"])
                    if math.isfinite(val) and val > 0:
                        return val
                data = payload.get("data", payload)
                if isinstance(data, list) and data:
                    data = data[0]
                if isinstance(data, dict):
                    for key in ("price", "lastPrice", "latestPrice", "close"):
                        if key in data and data[key] is not None:
                            val = float(data[key])
                            if math.isfinite(val) and val > 0:
                                return val
                    ticker = data.get("ticker")
                    if isinstance(ticker, dict) and ticker.get("latest") is not None:
                        val = float(ticker["latest"])
                        if math.isfinite(val) and val > 0:
                            return val
        except ScanError:
            continue
    return None


def fetch_pairs() -> List[str]:
    found: List[str] = []
    for url in (
        "%s/v2/currencyPairs.do" % LBANK_SPOT_BASE,
        "%s/v1/accuracy.do" % LBANK_SPOT_BASE,
        "%s/fapi/v1/ticker/price" % LBANK_FUTURES_BASE,
    ):
        try:
            payload = http_json(url)
            rows = payload.get("data") if isinstance(payload, dict) else payload
            if isinstance(rows, list):
                for item in rows:
                    if isinstance(item, dict):
                        s = item.get("symbol") or item.get("contractId") or ""
                        if s:
                            found.append(normalize_symbol(str(s)))
                    elif isinstance(item, str):
                        found.append(normalize_symbol(item))
            if found:
                break
        except ScanError:
            continue
    return list(dict.fromkeys(x for x in found if x))


def _ema(vals: List[float], period: int) -> List[float]:
    if not vals:
        return []
    k = 2.0 / (period + 1.0)
    out = [vals[0]]
    for x in vals[1:]:
        out.append(x * k + out[-1] * (1.0 - k))
    return out


def _atr(cs: Candles, period: int = 14) -> float:
    if len(cs) < 2:
        return max(cs.h[-1] - cs.l[-1], 1e-8) if len(cs) else 1e-8
    trs: List[float] = []
    for i in range(1, len(cs)):
        hl = cs.h[i] - cs.l[i]
        hc = abs(cs.h[i] - cs.c[i - 1])
        lc = abs(cs.l[i] - cs.c[i - 1])
        trs.append(max(hl, hc, lc))
    window = trs[-period:] if len(trs) >= period else trs
    return max(sum(window) / max(len(window), 1), 1e-10)


def build_tf(cs: Candles, tf_name: str) -> Dict[str, Any]:
    ema_fast = _ema(cs.c, 20)
    ema_slow = _ema(cs.c, 50)
    atr_val = _atr(cs, 14)
    close_px = cs.c[-1]
    spread_pct = ((ema_fast[-1] - ema_slow[-1]) / max(close_px, 1e-12)) * 100.0
    if spread_pct > 0.25 and close_px >= ema_slow[-1]:
        trend = "UP"
    elif spread_pct < -0.25 and close_px <= ema_slow[-1]:
        trend = "DOWN"
    else:
        trend = "RANGE"

    highs_24 = cs.h[-25:-1] if len(cs) > 25 else cs.h[:-1]
    lows_24 = cs.l[-25:-1] if len(cs) > 25 else cs.l[:-1]
    swing_high = max(highs_24) if highs_24 else cs.h[-1]
    swing_low = min(lows_24) if lows_24 else cs.l[-1]

    vols = cs.v[-21:-1] if len(cs) > 21 else cs.v[:-1]
    avg_vol = sum(vols) / max(len(vols), 1)
    vol_ratio = cs.v[-1] / max(avg_vol, 1e-12)

    return {
        "tf": tf_name,
        "cs": cs,
        "close": close_px,
        "atr": atr_val,
        "trend": trend,
        "swing_high": swing_high,
        "swing_low": swing_low,
        "vol_ratio": vol_ratio,
    }


def ict_liquidity_pools(d15: Dict[str, Any], price: float) -> Dict[str, Any]:
    cs = d15["cs"]
    atr_val = max(float(d15["atr"]), price * 1e-4)
    tol = 0.15 * atr_val
    lookback = cs.h[-40:-1] if len(cs) > 40 else cs.h[:-1]
    lows_lb = cs.l[-40:-1] if len(cs) > 40 else cs.l[:-1]

    bsl_cands = [h for h in lookback if h > price]
    ssl_cands = [l for l in lows_lb if l < price]
    bsl = min(bsl_cands) if bsl_cands else (max(lookback) if lookback else price * 1.01)
    ssl = max(ssl_cands) if ssl_cands else (min(lows_lb) if lows_lb else price * 0.99)

    eqh = sum(1 for h in lookback if abs(h - bsl) <= tol) >= 2
    eql = sum(1 for l in lows_lb if abs(l - ssl) <= tol) >= 2
    return {"bsl": bsl, "ssl": ssl, "eqh": eqh, "eql": eql}


def detect_sweep(
    d: Dict[str, Any],
    side: str,
    lookback: int = 24,
    pen_atr: float = 0.06,
) -> Optional[Dict[str, Any]]:
    cs = d["cs"]
    if len(cs) < lookback + 2:
        return None
    atr_val = max(float(d["atr"]), cs.c[-1] * 1e-4)
    pen = max(pen_atr * atr_val, cs.c[-1] * 1e-5)

    if side == "SHORT":
        prev_high = max(cs.h[-(lookback + 1) : -1])
        for idx in (len(cs) - 2, len(cs) - 1):
            if cs.h[idx] > prev_high + pen and cs.c[idx] < prev_high:
                pool = "BSL+EQ" if idx == len(cs) - 1 else "BSL"
                return {
                    "tf": d["tf"],
                    "pool_type": pool,
                    "level": prev_high,
                    "extreme": cs.h[idx],
                }
    else:
        prev_low = min(cs.l[-(lookback + 1) : -1])
        for idx in (len(cs) - 2, len(cs) - 1):
            if cs.l[idx] < prev_low - pen and cs.c[idx] > prev_low:
                pool = "SSL+EQ" if idx == len(cs) - 1 else "SSL"
                return {
                    "tf": d["tf"],
                    "pool_type": pool,
                    "level": prev_low,
                    "extreme": cs.l[idx],
                }
    return None


def detect_displacement_mss(
    d: Dict[str, Any],
    side: str,
    sweep_obj: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    cs = d["cs"]
    if len(cs) < 8:
        return None
    atr_val = max(float(d["atr"]), cs.c[-1] * 1e-4)
    last_body = abs(cs.c[-1] - cs.o[-1])
    prev_body = abs(cs.c[-2] - cs.o[-2])
    if side == "SHORT":
        bearish_impulse = (cs.c[-1] < cs.o[-1] and last_body >= 1.1 * atr_val) or (
            cs.c[-2] < cs.o[-2] and prev_body >= 1.2 * atr_val and cs.c[-1] <= cs.c[-2]
        )
        broke_struct = cs.c[-1] < min(cs.l[-5:-1])
        if bearish_impulse and (broke_struct or sweep_obj is not None):
            return {"tf": d["tf"], "direction": "BEARISH", "strength": round(last_body / atr_val, 2)}
    else:
        bullish_impulse = (cs.c[-1] > cs.o[-1] and last_body >= 1.1 * atr_val) or (
            cs.c[-2] > cs.o[-2] and prev_body >= 1.2 * atr_val and cs.c[-1] >= cs.c[-2]
        )
        broke_struct = cs.c[-1] > max(cs.h[-5:-1])
        if bullish_impulse and (broke_struct or sweep_obj is not None):
            return {"tf": d["tf"], "direction": "BULLISH", "strength": round(last_body / atr_val, 2)}
    return None


def pick_ict_zone(
    tfs: List[Dict[str, Any]],
    side: str,
    price: float,
) -> Optional[Dict[str, Any]]:
    for d in tfs:
        cs = d["cs"]
        if len(cs) < 5:
            continue
        for i in range(len(cs) - 2, max(1, len(cs) - 18), -1):
            if side == "SHORT":
                if cs.l[i - 1] > cs.h[i + 1]:
                    bot, top = cs.h[i + 1], cs.l[i - 1]
                    if top >= price * 0.997:
                        return {"tf": d["tf"], "kind": "5m FVG" if d["tf"] == "5m" else "OB+FVG", "bottom": bot, "top": top}
                if cs.c[i] > cs.o[i] and cs.c[i + 1] < cs.o[i + 1] and abs(cs.c[i + 1] - cs.o[i + 1]) > abs(cs.c[i] - cs.o[i]):
                    bot, top = min(cs.o[i], cs.c[i]), max(cs.o[i], cs.c[i], cs.h[i])
                    if top >= price * 0.997:
                        return {"tf": d["tf"], "kind": "5m OB" if d["tf"] == "5m" else "OB+FVG", "bottom": bot, "top": top}
            else:
                if cs.h[i - 1] < cs.l[i + 1]:
                    bot, top = cs.h[i - 1], cs.l[i + 1]
                    if bot <= price * 1.003:
                        return {"tf": d["tf"], "kind": "5m FVG" if d["tf"] == "5m" else "OB+FVG", "bottom": bot, "top": top}
                if cs.c[i] < cs.o[i] and cs.c[i + 1] > cs.o[i + 1] and abs(cs.c[i + 1] - cs.o[i + 1]) > abs(cs.c[i] - cs.o[i]):
                    bot, top = min(cs.o[i], cs.c[i], cs.l[i]), max(cs.o[i], cs.c[i])
                    if bot <= price * 1.003:
                        return {"tf": d["tf"], "kind": "5m OB" if d["tf"] == "5m" else "OB+FVG", "bottom": bot, "top": top}
    return None


def premium_discount(D: Dict[str, Any], price: float) -> Optional[Dict[str, Any]]:
    d15 = D.get("15m") or D.get("1h")
    if not d15:
        return None
    hi = float(d15["swing_high"])
    lo = float(d15["swing_low"])
    rng = hi - lo
    if rng <= 1e-12:
        return None
    pos = max(0.0, min(100.0, ((price - lo) / rng) * 100.0))
    if pos >= 62.0:
        zone = "پریمیوم (بالا)"
    elif pos <= 38.0:
        zone = "دیسکانت (پایین)"
    else:
        zone = "تعادل (میانی)"
    return {"pos": pos, "zone": zone, "high": hi, "low": lo}


def coin_volatility_profile(D: Dict[str, Any], price: float) -> Dict[str, float]:
    d15 = D["15m"]
    atr15_pct = (float(d15["atr"]) / max(price, 1e-12)) * 100.0
    return {
        "atr15_pct": atr15_pct,
        "sweep_pen_atr": 0.06 if atr15_pct < 1.2 else 0.10,
        "sl_buf_atr": 0.35 if atr15_pct < 1.2 else 0.50,
    }


def _overview_bias(D: Dict[str, Any], price: float) -> Tuple[str, str, float]:
    score = 0.0
    weights = {"4h": 1.6, "1h": 1.3, "15m": 1.0, "5m": 0.7}
    for tf_name, w in weights.items():
        d = D.get(tf_name)
        if not d:
            continue
        t = d["trend"]
        if t == "UP":
            score += w
        elif t == "DOWN":
            score -= w
        if price > d["close"]:
            score += 0.25 * w
        elif price < d["close"]:
            score -= 0.25 * w

    if score >= 1.1:
        return "لانگ", "قوی" if score >= 2.4 else "متوسط", score
    if score <= -1.1:
        return "شورت", "قوی" if score <= -2.4 else "متوسط", score
    return "خنثی", "رنج/مختلط", score


def current_session_fa() -> str:
    utc_h = datetime.now(timezone.utc).hour
    if 7 <= utc_h < 13:
        return "سشن لندن"
    if 13 <= utc_h < 21:
        return "سشن نیویورک/لندن"
    return "سشن آسیا"


def build_balanced_plan(
    D: Dict[str, Any],
    price: float,
    prof: Dict[str, float],
    symbol: str = "",
) -> Optional[Dict[str, Any]]:
    bias, _, score = _overview_bias(D, price)
    if bias == "خنثی":
        return None
    side = "LONG" if bias == "لانگ" else "SHORT"
    pen = prof.get("sweep_pen_atr", 0.06)
    buf = prof.get("sl_buf_atr", 0.35)
    atr15 = max(float(D["15m"]["atr"]), price * 1e-4)
    liq = ict_liquidity_pools(D["15m"], price)
    pd_ = premium_discount(D, price)

    sweep = detect_sweep(D["15m"], side, 24, pen) or detect_sweep(D["5m"], side, 24, pen)
    mss = detect_displacement_mss(D["15m"], side, sweep) or detect_displacement_mss(D["5m"], side, sweep)
    zone = pick_ict_zone([D["15m"], D["5m"]], side, price)

    if not (sweep or mss or zone or abs(score) >= 2.2):
        return None

    entry = price
    model_tag = "ساختار چندتایم‌فریمی + Fib"
    if zone:
        z_mid = 0.5 * (float(zone["bottom"]) + float(zone["top"]))
        if abs(z_mid - price) / price * 100.0 <= MAX_ENTRY_DIST_PCT:
            entry = 0.5 * (price + z_mid)
            model_tag = "همگرایی Fib 0.5 [15m] + %s" % zone["kind"]

    dist_pct = ((entry - price) / max(price, 1e-12)) * 100.0
    if abs(dist_pct) > MAX_ENTRY_DIST_PCT:
        entry = price
        dist_pct = 0.0

    cost = 2.0 * FEE_PCT
    if side == "SHORT":
        sl = max(entry * (1.0 + max(MIN_STOP_PCT, 0.70) / 100.0), entry + (1.0 + buf) * atr15)
        if sweep and float(sweep.get("extreme", 0.0)) > entry:
            sl = max(sl, float(sweep["extreme"]) + 0.25 * atr15)
        sl = min(sl, entry * (1.0 + MAX_STOP_PCT / 100.0))
        risk_pct = max(MIN_STOP_PCT, ((sl - entry) / entry) * 100.0)
        sl = entry * (1.0 + risk_pct / 100.0)

        tp1 = float(liq["ssl"]) if liq.get("ssl") and float(liq["ssl"]) < entry else entry * (1.0 - max(1.0, 1.5 * risk_pct) / 100.0)
        if ((entry - tp1) / entry) * 100.0 < risk_pct * 1.15:
            tp1 = entry * (1.0 - max(1.0, 1.5 * risk_pct) / 100.0)
        tp2 = entry * (1.0 - max(1.5, 2.2 * risk_pct) / 100.0)
        tp3 = entry * (1.0 - max(2.2, 3.2 * risk_pct) / 100.0)
        tp1_lbl = "SSL 15m"
    else:
        sl = min(entry * (1.0 - max(MIN_STOP_PCT, 0.70) / 100.0), entry - (1.0 + buf) * atr15)
        if sweep and 0.0 < float(sweep.get("extreme", 0.0)) < entry:
            sl = min(sl, float(sweep["extreme"]) - 0.25 * atr15)
        sl = max(sl, entry * (1.0 - MAX_STOP_PCT / 100.0))
        risk_pct = max(MIN_STOP_PCT, ((entry - sl) / entry) * 100.0)
        sl = entry * (1.0 - risk_pct / 100.0)

        tp1 = float(liq["bsl"]) if liq.get("bsl") and float(liq["bsl"]) > entry else entry * (1.0 + max(1.0, 1.5 * risk_pct) / 100.0)
        if ((tp1 - entry) / entry) * 100.0 < risk_pct * 1.15:
            tp1 = entry * (1.0 + max(1.0, 1.5 * risk_pct) / 100.0)
        tp2 = entry * (1.0 + max(1.5, 2.2 * risk_pct) / 100.0)
        tp3 = entry * (1.0 + max(2.2, 3.2 * risk_pct) / 100.0)
        tp1_lbl = "BSL 15m"

    def _net_rr(tp_val: float) -> float:
        rew_pct = abs(tp_val - entry) / entry * 100.0 - cost
        return max(0.0, rew_pct / max(0.1, risk_pct + cost))

    rr1 = _net_rr(tp1)
    rr2 = _net_rr(tp2)
    rr3 = _net_rr(tp3)
    if rr1 < 1.0:
        return None

    vol_ratio = float(D["15m"].get("vol_ratio", 1.0))
    tech_sc = min(20, 12 + (4 if sweep else 0) + (4 if mss else 0))
    fund_sc = 17
    opp_sc = min(20, 14 + (6 if rr2 >= 1.6 else 3))
    whale_sc = min(20, int(round(8 + min(12.0, vol_ratio * 6.0))))
    risk_sc = min(20, 14 + (4 if risk_pct <= 2.0 else 1))
    total_sc = tech_sc + fund_sc + opp_sc + whale_sc + risk_sc

    whale_txt = "ورود/فشار نهنگ قوی (%.1fx)" % vol_ratio if vol_ratio >= 1.5 else "جریان حجم فعال (%.1fx)" % vol_ratio
    summary_fa = (
        "کل %d/100 (تکنیکال %d | فاندامنتال %d [پایدار] | فرصت %d | نهنگ %d [%s] | ریسک %d)"
        % (total_sc, tech_sc, fund_sc, opp_sc, whale_sc, whale_txt, risk_sc)
    )

    dir_fa = "شورت (فروش)" if side == "SHORT" else "لانگ (خرید)"
    trig_txt = (
        "سوئیپ %s (%s) + MSS و حرکت پرقدرت" % (sweep["pool_type"], sweep["tf"])
        if (sweep and mss)
        else ("سوئیپ %s (%s)" % (sweep["pool_type"], sweep["tf"]) if sweep else "شکست ساختار %s" % mss["tf"] if mss else "هم‌گرایی ساختار")
    )
    zone_txt = pd_["zone"] if pd_ else "نامشخص"
    analysis_fa = (
        "%s [هم‌راستا/پشتیبانی‌شده] | روند: 4H %s / 1H %s / 15m %s (%s) | "
        "محرک: %s | مدل: %s | تارگت ۱: %s (%s) | ابطال: تثبیت فراتر از SL (%s)."
        % (
            dir_fa,
            D["4h"]["trend"],
            D["1h"]["trend"],
            D["15m"]["trend"],
            zone_txt,
            trig_txt,
            model_tag,
            fmt_price(tp1),
            tp1_lbl,
            fmt_price(sl),
        )
    )
    status = (
        "در محدوده ورود؛ با تایید کندل 5m/15m بررسی شود"
        if abs(dist_pct) <= 0.15
        else "منتظر رسیدن قیمت به محدوده %s (%+.2f%%)" % ("شورت" if side == "SHORT" else "لانگ", dist_pct)
    )

    return {
        "symbol": symbol,
        "side": side,
        "entry": entry,
        "dist_pct": dist_pct,
        "sl": sl,
        "risk_pct": risk_pct,
        "tp1": tp1,
        "tp1_lbl": tp1_lbl,
        "rr1": rr1,
        "tp2": tp2,
        "tp2_lbl": "هدف گام ۲",
        "rr2": rr2,
        "tp3": tp3,
        "tp3_lbl": "هدف گام ۳",
        "rr3": rr3,
        "model_tag": model_tag,
        "confluence": bool(sweep and mss),
        "sweep": sweep,
        "mss": mss,
        "pillars": {"total_score": total_sc, "vol_ratio": vol_ratio, "summary_fa": summary_fa},
        "quality_score": total_sc,
        "analysis_fa": analysis_fa,
        "status": status,
    }


def fmt_price(p: float) -> str:
    if p >= 1000:
        return "%.2f" % p
    if p >= 1:
        return "%.4f" % p
    if p >= 0.01:
        return "%.5f" % p
    return "%.8f" % p


def local_now() -> str:
    off = _env_float("TZ_OFFSET_HOURS", 3.5)
    t = datetime.now(timezone.utc) + timedelta(hours=off)
    sign = "+" if off >= 0 else "-"
    hh, mm = int(abs(off)), int(round((abs(off) - int(abs(off))) * 60))
    return t.strftime("%Y-%m-%d %H:%M") + " (UTC%s%02d:%02d)" % (sign, hh, mm)


def _read_last_send_ts() -> float:
    try:
        with open(SEND_STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return float(data.get("last_send_ts", 0.0) or 0.0)
    except (OSError, ValueError, TypeError):
        pass
    return 0.0


def _write_last_send_ts(ts: float) -> None:
    try:
        parent = os.path.dirname(SEND_STATE_FILE)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(SEND_STATE_FILE, "w", encoding="utf-8") as f:
            json.dump({"last_send_ts": ts}, f)
    except OSError as e:
        log.warning("could not write send state %s: %s", SEND_STATE_FILE, e)


def _can_send_now(force: bool = False) -> Tuple[bool, float]:
    if force or os.getenv("FORCE_SEND", "").strip().lower() in ("1", "true", "yes"):
        return True, 0.0
    if MIN_SEND_INTERVAL_SEC <= 0:
        return True, 0.0
    last_ts = _read_last_send_ts()
    if last_ts <= 0:
        return True, 0.0
    elapsed = time.time() - last_ts
    if elapsed >= MIN_SEND_INTERVAL_SEC:
        return True, 0.0
    return False, MIN_SEND_INTERVAL_SEC - elapsed


def full_entry_block_fa(r: Dict[str, Any]) -> Optional[List[str]]:
    p = r.get("plan")
    if not p:
        return None
    side = p["side"]
    entry, sl = p["entry"], p["sl"]
    risk_pct = p["risk_pct"]
    cost = 2.0 * FEE_PCT

    lev = max(1.0, min(MAX_LEVERAGE, TARGET_LEVERAGE))
    target_risk_usdt = CAPITAL_USDT * (max(0.05, RISK_PCT) / 100.0)
    effective_stop_pct = max(0.1, risk_pct + cost)
    suggested_notional = target_risk_usdt / (effective_stop_pct / 100.0)
    max_notional = CAPITAL_USDT * lev
    notional = min(suggested_notional, max_notional)
    actual_risk_usdt = notional * (effective_stop_pct / 100.0)
    actual_risk_pct = (actual_risk_usdt / CAPITAL_USDT) * 100.0 if CAPITAL_USDT > 0 else 0.0

    how = "بازار" if abs(p["dist_pct"]) <= 0.15 else "لیمیت"
    if p.get("confluence"):
        badge = "🟢 Sweep + MSS"
    elif p.get("sweep"):
        badge = "🟡 %s" % p["sweep"]["pool_type"]
    elif p.get("mss"):
        badge = "🔵 MSS"
    else:
        badge = "⚪ ساختار/فیبو"

    pillars = p.get("pillars") or {}
    lines = [
        "<b>%s</b> (قیمت: <code>%s</code>) | <b>%s</b> (%s) | %s"
        % (html.escape(r["symbol"]), fmt_price(r["price"]), side, how, html.escape(badge)),
        "• ورود: <code>%s</code> (%+.2f%%) | مدل: %s"
        % (fmt_price(entry), p["dist_pct"], html.escape(p["model_tag"])),
        "• حد ضرر (SL): <code>%s</code> (%.2f%%)" % (fmt_price(sl), risk_pct),
    ]
    for idx, (tp_key, lbl_key, rr_key) in enumerate(
        [("tp1", "tp1_lbl", "rr1"), ("tp2", "tp2_lbl", "rr2"), ("tp3", "tp3_lbl", "rr3")],
        start=1,
    ):
        val = p.get(tp_key)
        ratio = p.get(rr_key)
        lbl = p.get(lbl_key) or ""
        if val is not None and ratio is not None:
            lines.append(
                "• TP%d [%s]: <code>%s</code> (RR خالص %.2f)"
                % (idx, html.escape(lbl), fmt_price(val), ratio)
            )
    lines.append(
        "• اهرم: <b>%.0fx</b> | حجم پیشنهادی: <b>%.2f</b> | ریسک حساب: %.2f%% (%.2f واحد)"
        % (lev, notional, actual_risk_pct, actual_risk_usdt)
    )
    if pillars.get("summary_fa"):
        lines.append("• امتیاز ۵ محوره: %s" % html.escape(pillars["summary_fa"]))
    lines.append("• تحلیل: %s" % html.escape(p["analysis_fa"]))
    lines.append("• وضعیت: %s" % html.escape(p["status"]))
    return lines


def coin_view_fa(r: Dict[str, Any]) -> str:
    D = r["D"]
    price = r["price"]
    liq = r["liq"]
    prof = r.get("prof", {})
    pd_ = premium_discount(D, price)
    bias, strength, _ = _overview_bias(D, price)
    side = "LONG" if bias == "لانگ" else "SHORT" if bias == "شورت" else None
    sw_obj = (
        (
            detect_sweep(D["15m"], side, 24, prof.get("sweep_pen_atr", 0.05))
            or detect_sweep(D["5m"], side, 24, prof.get("sweep_pen_atr", 0.05))
        )
        if side
        else None
    )
    sweep_txt = sw_obj["pool_type"] if sw_obj else "خیر"
    zone = "دیسکانت" if pd_ and pd_["pos"] < 50 else "پریمیوم" if pd_ else "نامشخص"
    trend = "%s%s%s" % (
        TREND_ARROW[D["4h"]["trend"]],
        TREND_ARROW[D["1h"]["trend"]],
        TREND_ARROW[D["15m"]["trend"]],
    )
    bsl_txt = fmt_price(liq["bsl"]) + ("(EQH)" if liq["eqh"] else "") if liq.get("bsl") else "-"
    ssl_txt = fmt_price(liq["ssl"]) + ("(EQL)" if liq["eql"] else "") if liq.get("ssl") else "-"
    plan = r.get("plan")
    if plan:
        sc = (plan.get("pillars") or {}).get("total_score")
        sc_txt = " [امتیاز:%d]" % sc if sc is not None else ""
        entry_txt = "%s ورود %s | SL %s | TP1 %s%s" % (
            plan["side"], fmt_price(plan["entry"]), fmt_price(plan["sl"]), fmt_price(plan["tp1"]), sc_txt
        )
    else:
        entry_txt = "BSL:%s / SSL:%s" % (bsl_txt, ssl_txt)
    return (
        "<b>%s</b> (%s): <b>%s</b> (%s) | روند: %s | %s | Sweep: %s | %s"
        % (
            html.escape(r["symbol"]),
            fmt_price(price),
            bias,
            strength,
            trend,
            zone,
            html.escape(sweep_txt),
            html.escape(entry_txt),
        )
    )


def format_report(results: List[Dict[str, Any]], errors: List[Tuple[str, str]]) -> str:
    lev = max(1.0, min(MAX_LEVERAGE, TARGET_LEVERAGE))
    lines = [
        "📊 <b>تحلیل زنده فیبوناچی نقطه‌زن و ICT (5m/15m/1H/4H)</b> — %s" % local_now(),
        "%s | اهرم: <b>%.0fx</b> | بازه ارسال: <b>1h</b> | سقف فاصله ورود: %.1f%%"
        % (current_session_fa(), lev, MAX_ENTRY_DIST_PCT),
    ]
    setups: List[Tuple[int, List[str]]] = []
    for r in results:
        p = r.get("plan")
        block = full_entry_block_fa(r)
        if p and block:
            setups.append((p.get("quality_score", 0), block))
    setups.sort(key=lambda x: -x[0])
    shown_setups = setups[:MAX_SETUPS_IN_REPORT]

    lines.append("ارزهای بررسی‌شده: %d | ستاپ‌های پیشنهادی: %d" % (len(results), len(shown_setups)))
    if shown_setups:
        lines.append("")
        lines.append("🎯 <b>بهترین نقاط ورود، حد ضرر، تارگت‌ها و تحلیل</b>")
        for _, block in shown_setups:
            lines.append("")
            lines.extend(block)
    else:
        lines.append("")
        lines.append("⏸ در این لحظه ستاپی ثبت نشد.")

    lines.append("")
    lines.append("🧭 <b>نمای کلی بازار و نقدینگی BSL/SSL</b>")
    for r in results:
        try:
            lines.append(coin_view_fa(r))
        except Exception:
            lines.append("%s: خطا در تحلیل" % html.escape(r["symbol"]))

    for sym, err in errors:
        lines.append("❗ %s: %s" % (html.escape(sym), html.escape(err[:140])))
    return "\n".join(lines)


def analyze_symbol(symbol: str) -> Dict[str, Any]:
    C = {tf: fetch_klines(symbol, tf) for tf in ("4h", "1h", "15m", "5m")}
    price = fetch_price(symbol) or C["5m"].c[-1]
    D: Dict[str, Any] = {tf: build_tf(C[tf], tf) for tf in ("4h", "1h", "15m", "5m")}

    last_close = D["5m"]["close"]
    if abs(price - last_close) / last_close > 0.02:
        price = last_close
    prof = coin_volatility_profile(D, price)
    plan = build_balanced_plan(D, price, prof, symbol=symbol)
    liq = ict_liquidity_pools(D["15m"], price)

    try:
        from setup_journal import evaluate_open_setups, record_setup

        evaluate_open_setups(symbol, C.get("5m"), price)
        if plan:
            record_setup(
                "signal_scanner",
                {"symbol": symbol, "price": price, "D": D, "plan": plan, "liq": liq, "prof": prof},
                plan,
            )
    except Exception as exc:
        log.debug("journal hook skipped for %s: %s", symbol, exc)

    return {"symbol": symbol, "price": price, "D": D, "plan": plan, "liq": liq, "prof": prof}


def to_plain(text: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", text))


def write_report_file(parts: List[str]) -> None:
    path = os.getenv("REPORT_FILE", "report.txt")
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n\n".join(parts).strip() + "\n")
    except OSError as e:
        log.warning("could not write %s: %s", path, e)


def split_message(text: str, limit: int = 3800) -> List[str]:
    chunks: List[str] = []
    cur = ""
    for line in text.split("\n"):
        while len(line) > limit:
            if cur:
                chunks.append(cur)
                cur = ""
            chunks.append(line[:limit])
            line = line[limit:]
        if len(cur) + len(line) + 1 > limit:
            chunks.append(cur)
            cur = line
        else:
            cur = cur + "\n" + line if cur else line
    if cur:
        chunks.append(cur)
    return chunks


def send_telegram(text: str) -> bool:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat:
        log.warning("TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID missing; printing report")
        print(text)
        return False
    ok = True
    url = "https://api.telegram.org/bot%s/sendMessage" % token
    for chunk in split_message(text):
        try:
            resp = http_json(
                url,
                body={
                    "chat_id": chat,
                    "text": chunk,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                },
            )
            if not isinstance(resp, dict) or not resp.get("ok"):
                log.error("telegram API returned not ok: %s", resp)
                ok = False
        except ScanError as e:
            log.error("telegram send failed: %s", e)
            ok = False
    return ok


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Sniper Fibonacci, ICT Liquidity & OB/FVG Scanner")
    ap.add_argument("--symbols", default=os.getenv("SYMBOLS", DEFAULT_SYMBOLS))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force-send", action="store_true", help="Ignore 1-hour send interval once")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    symbols = [normalize_symbol(s) for s in args.symbols.split(",") if s.strip()]
    symbols = list(dict.fromkeys(symbols))
    if not symbols:
        log.error("no symbols to scan")
        return 2

    results: List[Dict[str, Any]] = []
    errors: List[Tuple[str, str]] = []
    pairs = fetch_pairs()
    if pairs:
        for sym in [x for x in symbols if x.lower() not in pairs]:
            errors.append((sym, "جفت‌ارز در LBank پیدا نشد"))
        symbols = [x for x in symbols if x.lower() in pairs]

    for sym in symbols:
        try:
            results.append(analyze_symbol(sym))
        except ScanError as e:
            log.error("%s: %s", sym, e)
            errors.append((sym, str(e)))
        except Exception as e:
            log.exception("%s: unexpected error", sym)
            errors.append((sym, "unexpected error: %s" % e))

    outbox: List[str] = []
    can_send, rem_sec = _can_send_now(force=args.force_send)

    def send(t: str) -> bool:
        outbox.append(to_plain(t))
        if args.dry_run:
            print(t)
            return True
        if not ALLOW_DIRECT_TELEGRAM:
            log.info("direct telegram send from scanner disabled; report written for workflow")
            return False
        if not can_send:
            log.info("skipping telegram send; %.0fs remaining until next 1h slot", rem_sec)
            return False
        sent = send_telegram(t)
        if sent:
            _write_last_send_ts(time.time())
        return sent

    if not results:
        err_msg = (
            "❗ <b>اسکن ناموفق بود</b>\n"
            + "\n".join("%s: %s" % (html.escape(s), html.escape(e[:160])) for s, e in errors[:8])
        )
        log.error("scan produced 0 results; errors=%d", len(errors))
        send(err_msg)
        write_report_file(outbox)
        return 1

    rep = format_report(results, errors)
    send(rep)
    write_report_file(outbox)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
