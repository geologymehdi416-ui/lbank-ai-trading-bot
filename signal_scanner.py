#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
signal_scanner.py (v11.4 - LIT + MSS + Fib OTE sanitized & consistent)
-----------------------------------------------------------------------
Analysis-only crypto futures signal scanner (NO order execution).
Combines multi-timeframe structure (5m/15m/1H/4H), LIT (Inducement + Sweep),
MSS displacement, S/R levels, Market Phase, and Fibonacci OTE (0.5-0.786).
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
from typing import Any, Dict, List, Optional, Set, Tuple

from pro_trader_engine import (
    compute_fib_levels,
    detect_key_sr_levels,
    detect_lit_setup,
    detect_market_phase,
)

try:
    from report_sanitizer import (
        dedup_support_ssl,
        normalize_bias_label,
        sanitize_fib_ote,
        split_telegram_blocks,
        valid_tp1,
    )
except ImportError:
    def sanitize_fib_ote(side: str, price: float, swing_low: Optional[float], swing_high: Optional[float]) -> Optional[Tuple[float, float]]:
        if price <= 0 or swing_low is None or swing_high is None or swing_high <= swing_low:
            return None
        span = swing_high - swing_low
        s = str(side).upper()
        if s == "LONG":
            lo, hi = swing_high - 0.786 * span, swing_high - 0.500 * span
            return (lo, hi) if hi < price else None
        if s == "SHORT":
            lo, hi = swing_low + 0.500 * span, swing_low + 0.786 * span
            return (lo, hi) if lo > price else None
        return None

    def valid_tp1(side: str, price: float, tp1: Optional[float], fee_rt_pct: float = 0.12, min_dist_pct: float = 0.50) -> Optional[float]:
        if tp1 is None or price <= 0:
            return None
        if abs(tp1 - price) / price * 100.0 < max(min_dist_pct, fee_rt_pct * 2.5):
            return None
        if str(side).upper() == "LONG" and tp1 <= price:
            return None
        if str(side).upper() == "SHORT" and tp1 >= price:
            return None
        return tp1

    def dedup_support_ssl(price: float, support: Optional[float], ssl: Optional[float]) -> Tuple[Optional[float], Optional[float]]:
        if support is not None and ssl is not None and price > 0 and abs(support - ssl) / price < 0.0015:
            return support, None
        return support, ssl

    def normalize_bias_label(side: str, status_reason: str) -> str:
        if any(k in status_reason for k in ("خلاف روند", "ستاپ ندارد", "باطل", "ممنوع")):
            return "NO_BIAS"
        s = str(side).upper()
        return s if s in ("LONG", "SHORT") else "NO_BIAS"

    def split_telegram_blocks(blocks: List[str], limit: int = 3800) -> List[str]:
        out, cur, cur_len = [], [], 0
        for blk in blocks:
            b = blk.strip()
            if not b:
                continue
            add = len(b) + (2 if cur else 0)
            if cur and cur_len + add > limit:
                out.append("\n\n".join(cur))
                cur, cur_len = [b], len(b)
            else:
                cur.append(b)
                cur_len += add
        if cur:
            out.append("\n\n".join(cur))
        return out

log = logging.getLogger("signal_scanner")

LBANK_BASE = os.getenv("LBANK_BASE_URL", "https://api.lbkex.com").rstrip("/")
DEFAULT_SYMBOLS = (
    "BTC_USDT,ETH_USDT,SOL_USDT,BNB_USDT,XRP_USDT,"
    "DOGE_USDT,ADA_USDT,AVAX_USDT,LINK_USDT,"
    "DOT_USDT,LTC_USDT,ATOM_USDT,NEAR_USDT,BCH_USDT,"
    "TRX_USDT,HBAR_USDT,ICP_USDT,FIL_USDT,ETC_USDT,XLM_USDT,ALGO_USDT"
)


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


RISK_PCT = _env_float("RISK_PCT", 0.5)
TARGET_LEVERAGE = _env_float("TARGET_LEVERAGE", _env_float("DEFAULT_LEVERAGE", 5.0))
MAX_LEVERAGE = _env_float("MAX_LEVERAGE", 10.0)
REQUEST_INTERVAL = _env_float("REQUEST_INTERVAL", 0.18)

SEND_EVERY_HOURS = _env_float("SEND_EVERY_HOURS", 2.0)
SEND_TOLERANCE_SEC = _env_float("SEND_TOLERANCE_SEC", 30.0)
MIN_SEND_INTERVAL_SEC = _env_float(
    "MIN_SEND_INTERVAL_SEC", max(0.0, SEND_EVERY_HOURS * 3600.0 - SEND_TOLERANCE_SEC)
)
SEND_STATE_FILE = os.getenv("SEND_STATE_FILE", ".last_send_state.json")

ALLOW_DIRECT_TELEGRAM = os.getenv("TELEGRAM_SEND_FROM_SCANNER", "1").strip().lower() in (
    "1", "true", "yes",
)

MAX_ENTRY_DIST_PCT = _env_float("MAX_ENTRY_DIST_PCT", 1.35)
MAX_STOP_PCT = _env_float("MAX_STOP_PCT", 2.2)
MIN_STOP_PCT = _env_float("MIN_STOP_PCT", 0.45)
MIN_CANDLES = 80
MIN_AVG_VOL_15M = _env_float("MIN_AVG_VOL_15M", 0.0)
MIN_SCORE = _env_float("MIN_SCORE", 70.0)
MIN_REPORT_SCORE = _env_float("MIN_REPORT_SCORE", max(MIN_SCORE, 75.0))
MIN_FLOW_FOR_TOP = _env_float("MIN_FLOW_FOR_TOP", 10.0)
MIN_MOMENTUM_ABS = _env_float("MIN_MOMENTUM_ABS", 0.85)

FEE_PCT = _env_float("FEE_PCT", 0.06)
MIN_RR1_NET = _env_float("MIN_RR1_NET", 1.65)
MAX_TP_RR = _env_float("MAX_TP_RR", 12.0)
MSS_MAX_DELAY = 8
MSS_MIN_BODY = 0.70
ACTIVE_SWING_BARS = int(_env_float("ACTIVE_SWING_BARS", 120))
MAX_SETUPS_IN_REPORT = int(_env_float("MAX_SETUPS_IN_REPORT", 3))

CAPITAL_USDT = _env_float("ACCOUNT_EQUITY_USDT", 1000.0)
NEWS_PAUSE = os.getenv("NEWS_PAUSE", "").strip().lower() in ("1", "true", "yes")
FUNDAMENTAL_WATCH_SYMBOLS: Set[str] = {
    s.strip().upper()
    for s in os.getenv("FUNDAMENTAL_WATCH_SYMBOLS", "").split(",")
    if s.strip()
}

TF_MAP: Dict[str, Tuple[str, int]] = {
    "5m": ("minute5", 300),
    "15m": ("minute15", 900),
    "1h": ("hour1", 3600),
    "4h": ("hour4", 14400),
}

TREND_FA = {"UP": "صعودی", "DOWN": "نزولی", "RANGE": "رنج"}


def _finite(val: Any) -> bool:
    try:
        return math.isfinite(float(val))
    except (TypeError, ValueError):
        return False


def _clamp(x: float, lo: float = 0.0, hi: float = 20.0) -> float:
    return max(lo, min(hi, x))


def _is_weekend_utc() -> bool:
    return datetime.now(timezone.utc).weekday() in (5, 6)


class ScanError(Exception):
    """Recoverable error for a single symbol / request."""


_last_req = 0.0


def _throttle() -> None:
    global _last_req
    wait = REQUEST_INTERVAL - (time.monotonic() - _last_req)
    if wait > 0:
        time.sleep(wait)
    _last_req = time.monotonic()


def http_json(
    url: str,
    params: Optional[Dict[str, Any]] = None,
    body: Optional[Dict[str, Any]] = None,
    retries: int = 3,
    timeout: float = 8.0,
) -> Any:
    if params:
        url = url + "?" + urllib.parse.urlencode(params)
    data = None
    headers = {"User-Agent": "signal-scanner-lit-ote/11.4", "Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    last_err = "unknown"
    for attempt in range(1, retries + 1):
        _throttle()
        try:
            req = urllib.request.Request(url, data=data, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
            return json.loads(raw)
        except urllib.error.HTTPError as e:
            last_err = "HTTP %s" % e.code
            if e.code == 429 or e.code >= 500:
                time.sleep(min(float(1.5 * attempt), 6.0))
                continue
            raise ScanError(last_err)
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            last_err = "network: %s" % (getattr(e, "reason", None) or e)
            time.sleep(min(1.5 * attempt, 5.0))
        except (json.JSONDecodeError, ValueError):
            last_err = "invalid JSON"
            time.sleep(min(1.5 * attempt, 5.0))
    raise ScanError("request failed (%s)" % last_err)


def normalize_symbol(raw: str) -> str:
    s = raw.strip().upper().replace("-", "_").replace("/", "_")
    if "_" not in s and s.endswith("USDT") and len(s) > 4:
        s = s[:-4] + "_USDT"
    return s


class Candles:
    def __init__(self, rows: List[Tuple[float, float, float, float, float, float]]):
        self.t = [r[0] for r in rows]
        self.o = [r[1] for r in rows]
        self.h = [r[2] for r in rows]
        self.l = [r[3] for r in rows]
        self.c = [r[4] for r in rows]
        self.v = [r[5] for r in rows]

    def __len__(self) -> int:
        return len(self.c)


def fetch_klines(symbol: str, tf: str, size: int = 160) -> Candles:
    typ, sec = TF_MAP[tf]
    now = int(time.time())
    start = now - size * sec
    data = http_json(
        LBANK_BASE + "/v2/kline.do",
        {"symbol": symbol.lower(), "size": size, "type": typ, "time": start},
    )
    if not isinstance(data, dict) or str(data.get("result", "")).lower() != "true":
        raise ScanError("kline %s %s: bad response" % (symbol, tf))
    rows_raw = data.get("data")
    if not isinstance(rows_raw, list):
        raise ScanError("kline %s %s: no data" % (symbol, tf))
    parsed: Dict[int, Tuple[float, float, float, float, float, float]] = {}
    for r in rows_raw:
        try:
            ts = int(float(r[0]))
            if ts > 10 ** 11:
                ts //= 1000
            o, h, l, c, v = (float(x) for x in r[1:6])
        except (ValueError, TypeError, IndexError):
            continue
        if min(o, h, l, c) <= 0 or h < l or v < 0:
            continue
        parsed[ts] = (ts, o, h, l, c, v)
    rows = [parsed[k] for k in sorted(parsed)]
    if rows and rows[-1][0] + sec > time.time():
        rows.pop()
    if len(rows) < MIN_CANDLES:
        raise ScanError("kline %s %s: only %d candles" % (symbol, tf, len(rows)))
    return Candles(rows)


def fetch_price(symbol: str) -> Optional[float]:
    try:
        data = http_json(LBANK_BASE + "/v2/ticker/24hr.do", {"symbol": symbol.lower()}, retries=2, timeout=6.0)
        items = data.get("data") if isinstance(data, dict) else None
        if isinstance(items, list) and items:
            tk = items[0].get("ticker", {})
            p = float(tk.get("latest"))
            if p > 0:
                return p
    except (ScanError, TypeError, ValueError, AttributeError):
        pass
    return None


def fetch_book_ratio(symbol: str, price: float) -> Optional[float]:
    try:
        data = http_json(
            LBANK_BASE + "/v2/depth.do",
            {"symbol": symbol.lower(), "size": 60, "merge": 0},
            retries=2,
            timeout=6.0,
        )
        d = data.get("data") if isinstance(data, dict) else None
        if not isinstance(d, dict):
            return None
        lo, hi = price * 0.99, price * 1.01
        bid_v = sum(float(p) * float(q) for p, q in d.get("bids", []) if float(p) >= lo)
        ask_v = sum(float(p) * float(q) for p, q in d.get("asks", []) if float(p) <= hi)
        if bid_v <= 0 or ask_v <= 0:
            return None
        return bid_v / ask_v
    except (ScanError, TypeError, ValueError, AttributeError, IndexError, KeyError):
        return None


def fetch_pairs() -> Optional[set]:
    try:
        data = http_json(LBANK_BASE + "/v2/currencyPairs.do", retries=2, timeout=6.0)
    except ScanError:
        return None
    items = data.get("data") if isinstance(data, dict) else data
    if not isinstance(items, list):
        return None
    pairs = {str(x).lower() for x in items if isinstance(x, str)}
    return pairs if "btc_usdt" in pairs else None


def atr(h: List[float], l: List[float], c: List[float], n: int = 14) -> List[float]:
    trs = [h[0] - l[0]]
    for i in range(1, len(c)):
        trs.append(max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])))
    out: List[float] = []
    a = 0.0
    for i, tr in enumerate(trs):
        if i < n - 1:
            out.append(sum(trs[:i + 1]) / (i + 1))
        elif i == n - 1:
            a = sum(trs[:n]) / n
            out.append(a)
        else:
            a = (a * (n - 1) + tr) / n
            out.append(a)
    return out


def find_swings(
    h: List[float], l: List[float], n: int = 2
) -> Tuple[List[Tuple[int, float]], List[Tuple[int, float]]]:
    highs: List[Tuple[int, float]] = []
    lows: List[Tuple[int, float]] = []
    for i in range(n, len(h) - n):
        if all(h[i] >= h[i - k] for k in range(1, n + 1)) and all(
            h[i] >= h[i + k] for k in range(1, n + 1)
        ):
            if not highs or abs(h[i] - highs[-1][1]) > 0 or i - highs[-1][0] > n:
                highs.append((i, h[i]))
        if all(l[i] <= l[i - k] for k in range(1, n + 1)) and all(
            l[i] <= l[i + k] for k in range(1, n + 1)
        ):
            if not lows or abs(l[i] - lows[-1][1]) > 0 or i - lows[-1][0] > n:
                lows.append((i, l[i]))
    return highs, lows


def structure_dir(highs: List[Tuple[int, float]], lows: List[Tuple[int, float]]) -> int:
    if len(highs) < 2 or len(lows) < 2:
        return 0
    hh = highs[-1][1] > highs[-2][1]
    hl = lows[-1][1] > lows[-2][1]
    lh = highs[-1][1] < highs[-2][1]
    ll = lows[-1][1] < lows[-2][1]
    if hh and hl:
        return 1
    if lh and ll:
        return -1
    return 0


def structure_trend(
    c: List[float],
    highs: List[Tuple[int, float]],
    lows: List[Tuple[int, float]],
    atr_v: float = 0.0,
) -> str:
    last = c[-1]
    recent_shift = 0.0
    if len(c) >= 6 and c[-6] > 0:
        recent_shift = (last - c[-6]) / c[-6]

    last_hi = highs[-1][1] if highs else None
    last_lo = lows[-1][1] if lows else None
    buf = 0.05 * atr_v if atr_v > 0 else 0.0

    if last_hi is not None and last > last_hi + buf and recent_shift >= -0.002:
        return "UP"
    if last_lo is not None and last < last_lo - buf and recent_shift <= 0.002:
        return "DOWN"

    if not highs or not lows:
        if recent_shift > 0.006:
            return "UP"
        if recent_shift < -0.006:
            return "DOWN"
        return "RANGE"

    st = structure_dir(highs, lows)
    if st == 1:
        if last < last_lo and recent_shift < -0.003:
            return "DOWN"
        return "RANGE" if last < last_lo else "UP"
    if st == -1:
        if last > last_hi and recent_shift > 0.003:
            return "UP"
        return "RANGE" if last > last_hi else "DOWN"

    if recent_shift > 0.005:
        return "UP"
    if recent_shift < -0.005:
        return "DOWN"
    return "RANGE"


def build_tf(cs: Candles, name: str) -> Dict[str, Any]:
    c, h, l = cs.c, cs.h, cs.l
    at = atr(h, l, c)
    cur_atr = max(at[-1], c[-1] * 1e-6)
    n_swing = 3 if name in ("4h", "1h") else 2
    highs, lows = find_swings(h, l, n_swing)
    st = structure_dir(highs, lows)
    trend = structure_trend(c, highs, lows, cur_atr)
    return {
        "name": name, "cs": cs, "close": c[-1], "atr": cur_atr,
        "highs": highs, "lows": lows, "struct": st, "trend": trend, "atr_list": at,
    }


def market_context() -> Dict[str, Any]:
    ctx: Dict[str, Any] = {"ok": False, "btc_4h": "RANGE", "btc_1h": "RANGE", "btc_dumping": False}
    try:
        d4 = build_tf(fetch_klines("BTC_USDT", "4h"), "4h")
        d1 = build_tf(fetch_klines("BTC_USDT", "1h"), "1h")
        d15 = build_tf(fetch_klines("BTC_USDT", "15m"), "15m")
        c15 = d15["cs"].c
        btc_dumping = (
            d1["trend"] == "DOWN"
            and len(c15) >= 4
            and c15[-1] < c15[-2] < c15[-3] < c15[-4]
        )
        ctx.update(ok=True, btc_4h=d4["trend"], btc_1h=d1["trend"], btc_dumping=btc_dumping)
    except ScanError as e:
        log.warning("BTC context unavailable: %s", e)
    return ctx


def btc_alignment(ctx: Dict[str, Any], side: str, symbol: str) -> int:
    if not ctx.get("ok") or symbol.upper().startswith("BTC_"):
        return 0
    want, opp = ("UP", "DOWN") if side == "LONG" else ("DOWN", "UP")
    t4, t1 = ctx["btc_4h"], ctx["btc_1h"]
    if t1 == want and t4 != opp:
        return 1
    if t1 == opp and t4 != want:
        return -1
    return 0


def coin_volatility_profile(D: Dict[str, Dict[str, Any]], price: float) -> Dict[str, Any]:
    atr15_pct = (D["15m"]["atr"] / price) * 100.0 if price > 0 else 0.0
    vols = D["15m"]["cs"].v[-30:]
    avg_vol = sum(vols) / len(vols) if vols else 0.0
    high_vol = atr15_pct >= 0.85
    return {
        "atr15_pct": atr15_pct,
        "avg_vol_15m": avg_vol,
        "high_vol": high_vol,
        "sweep_pen_atr": 0.08 if high_vol else 0.05,
        "sl_buf_atr": 0.45 if high_vol else 0.35,
    }


def ict_liquidity_pools(d: Dict[str, Any], price: float) -> Dict[str, Any]:
    tol = 0.2 * d["atr"]
    above = [p for _, p in d["highs"] if p > price]
    below = [p for _, p in d["lows"] if p < price]
    bsl = min(above) if above else None
    ssl = max(below) if below else None
    eqh = bool(bsl is not None and sum(1 for _, p in d["highs"] if abs(p - bsl) <= tol) >= 2)
    eql = bool(ssl is not None and sum(1 for _, p in d["lows"] if abs(p - ssl) <= tol) >= 2)
    return {"bsl": bsl, "ssl": ssl, "eqh": eqh, "eql": eql, "tf": d["name"]}


def detect_sweep(
    d: Dict[str, Any], side: str, lookback: int = 8, pen_atr: float = 0.05
) -> Optional[Dict[str, Any]]:
    cs: Candles = d["cs"]
    n = len(cs)
    a = d["atr"]
    long = side == "LONG"
    pts = [p for p in (d["lows"] if long else d["highs"]) if p[0] >= n - 120]
    for j in range(n - 1, max(n - 1 - lookback, 2), -1):
        for si, lvl in reversed(pts):
            if si >= j - 1:
                continue
            if long:
                ok = (
                    cs.l[j] < lvl - pen_atr * a
                    and cs.c[j] >= lvl - 0.02 * a
                    and all(x >= lvl - pen_atr * a for x in cs.c[si + 1:j])
                )
                ext = min(cs.l[j:]) if ok else 0.0
            else:
                ok = (
                    cs.h[j] > lvl + pen_atr * a
                    and cs.c[j] <= lvl + 0.02 * a
                    and all(x <= lvl + pen_atr * a for x in cs.c[si + 1:j])
                )
                ext = max(cs.h[j:]) if ok else 0.0
            if ok:
                is_eq = sum(1 for _, p in pts if abs(p - lvl) <= 0.2 * a) >= 2
                return {
                    "idx": j, "level": lvl, "extreme": ext, "age": n - 1 - j, "tf": d["name"],
                    "pool_type": ("SSL" if long else "BSL") + ("+EQ" if is_eq else ""),
                }
    return None


def detect_displacement_mss(
    d: Dict[str, Any], side: str, sweep: Optional[Dict[str, Any]]
) -> Optional[Dict[str, Any]]:
    cs: Candles = d["cs"]
    a = d["atr"]
    start_idx = sweep["idx"] if sweep else max(2, len(cs) - 10)
    end = min(len(cs), start_idx + MSS_MAX_DELAY + 1)
    if side == "LONG":
        prior = [p for p in d["highs"] if p[0] < start_idx]
        if not prior:
            return None
        lvl = prior[-1][1]
        for k in range(start_idx, end):
            body = cs.c[k] - cs.o[k]
            if cs.c[k] > lvl and body >= MSS_MIN_BODY * a:
                return {"idx": k, "level": lvl, "tf": d["name"], "disp_atr": max(0.7, body / a)}
    else:
        prior = [p for p in d["lows"] if p[0] < start_idx]
        if not prior:
            return None
        lvl = prior[-1][1]
        for k in range(start_idx, end):
            body = cs.o[k] - cs.c[k]
            if cs.c[k] < lvl and body >= MSS_MIN_BODY * a:
                return {"idx": k, "level": lvl, "tf": d["name"], "disp_atr": max(0.7, body / a)}
    return None


def find_fvgs(cs: Candles, atr_v: float, side: str, lookback: int = 50) -> List[Dict[str, float]]:
    n = len(cs)
    out: List[Dict[str, float]] = []
    for i in range(max(2, n - lookback), n):
        if side == "LONG":
            lo, hi = cs.h[i - 2], cs.l[i]
            if hi > lo and (hi - lo) >= 0.14 * atr_v:
                later = min(cs.l[i + 1:]) if i + 1 < n else float("inf")
                if later > lo:
                    out.append({"bottom": lo, "top": hi})
        else:
            hi, lo = cs.l[i - 2], cs.h[i]
            if hi > lo and (hi - lo) >= 0.14 * atr_v:
                later = max(cs.h[i + 1:]) if i + 1 < n else float("-inf")
                if later < hi:
                    out.append({"bottom": lo, "top": hi})
    return out


def find_obs(cs: Candles, atr_v: float, side: str, lookback: int = 60) -> List[Dict[str, float]]:
    n = len(cs)
    out: List[Dict[str, float]] = []
    for i in range(max(1, n - lookback), n - 2):
        if side == "LONG" and cs.c[i] < cs.o[i]:
            move = max(cs.h[i + 1:min(n, i + 5)]) - cs.h[i]
            if move >= 0.75 * atr_v and min(cs.c[i + 1:]) >= cs.l[i]:
                out.append({"bottom": cs.l[i], "top": max(cs.o[i], cs.c[i])})
        elif side == "SHORT" and cs.c[i] > cs.o[i]:
            move = cs.l[i] - min(cs.l[i + 1:min(n, i + 5)])
            if move >= 0.75 * atr_v and max(cs.c[i + 1:]) <= cs.h[i]:
                out.append({"bottom": min(cs.o[i], cs.c[i]), "top": cs.h[i]})
    return out


def _zones_for(d: Dict[str, Any], side: str) -> List[Dict[str, Any]]:
    zs: List[Dict[str, Any]] = []
    for z in find_fvgs(d["cs"], d["atr"], side):
        zs.append({"bottom": z["bottom"], "top": z["top"], "kind": "FVG", "tf": d["name"]})
    for z in find_obs(d["cs"], d["atr"], side):
        zs.append({"bottom": z["bottom"], "top": z["top"], "kind": "OB", "tf": d["name"]})
    return zs


def pick_ict_zone(
    ds: List[Dict[str, Any]], side: str, price: float
) -> Optional[Dict[str, Any]]:
    long = side == "LONG"
    allz: List[Dict[str, Any]] = []
    for d in ds:
        allz.extend(_zones_for(d, side))

    def dist(z: Dict[str, Any]) -> float:
        if z["bottom"] <= price <= z["top"]:
            return 0.0
        return max(0.0, price - z["top"]) if long else max(0.0, z["bottom"] - price)

    def valid(z: Dict[str, Any]) -> bool:
        if z["top"] <= z["bottom"]:
            return False
        dist_pct = dist(z) / price * 100.0 if price > 0 else 999.0
        if long:
            return z["bottom"] <= price * 1.001 and dist_pct <= MAX_ENTRY_DIST_PCT
        return z["top"] >= price * 0.999 and dist_pct <= MAX_ENTRY_DIST_PCT

    cands: List[Tuple[int, float, Dict[str, Any]]] = []
    fvgs = [z for z in allz if z["kind"] == "FVG"]
    obs = [z for z in allz if z["kind"] == "OB"]
    for f in fvgs:
        for o in obs:
            lo, hi = max(f["bottom"], o["bottom"]), min(f["top"], o["top"])
            if hi > lo:
                z = {"bottom": lo, "top": hi, "kind": "OB+FVG", "tf": f["tf"]}
                if valid(z):
                    cands.append((0, dist(z), z))
    for z in allz:
        if valid(z):
            cands.append((1 if z["kind"] == "FVG" else 2, dist(z), z))
    if not cands:
        return None
    cands.sort(key=lambda x: (x[0], x[1]))
    return cands[0][2]


def ltf_micro_liquidity(layer: Dict[str, Any], side: str, ref_price: float) -> Optional[float]:
    if not layer:
        return None
    pts = [p for _, p in (layer["lows"] if side == "LONG" else layer["highs"])]
    if not pts:
        return None
    if side == "LONG":
        below = [p for p in pts if p < ref_price]
        return max(below) if below else None
    above = [p for p in pts if p > ref_price]
    return min(above) if above else None


def ltf_refine_entry(
    D: Dict[str, Dict[str, Any]],
    side: str,
    base_entry: float,
    base_sl: float,
    price: float,
    prof: Dict[str, Any],
) -> Tuple[float, float, Optional[str]]:
    layer = D.get("5m")
    if not layer:
        return base_entry, base_sl, None

    micro_sw = detect_sweep(layer, side, lookback=8, pen_atr=prof["sweep_pen_atr"])
    zones = _zones_for(layer, side)
    band = max(abs(base_entry - base_sl) * 1.1, 0.8 * layer["atr"])

    if zones:
        near_zones = [
            z for z in zones
            if abs(((z["bottom"] + z["top"]) / 2.0) - base_entry) <= band
            and abs(((z["bottom"] + z["top"]) / 2.0) - price) / price * 100.0 <= MAX_ENTRY_DIST_PCT
        ]
        if near_zones:
            near_zones.sort(key=lambda z: abs(((z["bottom"] + z["top"]) / 2.0) - base_entry))
            best = near_zones[0]
            refined_entry = (
                min(price, best["top"] - 0.25 * (best["top"] - best["bottom"]))
                if side == "LONG"
                else max(price, best["bottom"] + 0.25 * (best["top"] - best["bottom"]))
            )
            buf = prof["sl_buf_atr"] * layer["atr"]
            micro_lvl = ltf_micro_liquidity(layer, side, refined_entry)
            if side == "LONG":
                anchor_low = min(best["bottom"], micro_sw["extreme"]) if micro_sw else best["bottom"]
                if micro_lvl is not None and abs(micro_lvl - anchor_low) <= 1.2 * layer["atr"]:
                    anchor_low = min(anchor_low, micro_lvl)
                cand_sl = min(base_sl, anchor_low - buf)
                if cand_sl < refined_entry * (1.0 - MIN_STOP_PCT / 100.0) and price > cand_sl:
                    sw_note = " + Sweep لایه۳" if micro_sw else ""
                    return refined_entry, cand_sl, "لایه ۳ (5m %s%s)" % (best["kind"], sw_note)
            else:
                anchor_high = max(best["top"], micro_sw["extreme"]) if micro_sw else best["top"]
                if micro_lvl is not None and abs(micro_lvl - anchor_high) <= 1.2 * layer["atr"]:
                    anchor_high = max(anchor_high, micro_lvl)
                cand_sl = max(base_sl, anchor_high + buf)
                if cand_sl > refined_entry * (1.0 + MIN_STOP_PCT / 100.0) and price < cand_sl:
                    sw_note = " + Sweep لایه۳" if micro_sw else ""
                    return refined_entry, cand_sl, "لایه ۳ (5m %s%s)" % (best["kind"], sw_note)

    return base_entry, base_sl, None


def active_chart_leg(d: Dict[str, Any], bars: int = ACTIVE_SWING_BARS) -> Optional[Dict[str, Any]]:
    cs: Candles = d["cs"]
    n = len(cs)
    start = max(0, n - bars)
    hs = [p for p in d["highs"] if p[0] >= start]
    ls = [p for p in d["lows"] if p[0] >= start]
    if not hs or not ls:
        return None
    hi_i, hi_v = max(hs, key=lambda x: x[1])
    lo_i, lo_v = min(ls, key=lambda x: x[1])
    diff = hi_v - lo_v
    if diff < 0.6 * d["atr"]:
        return None
    if lo_i < hi_i:
        return {"dir": "UP", "A": lo_v, "B": hi_v, "diff": diff, "tf": d["name"]}
    return {"dir": "DOWN", "A": hi_v, "B": lo_v, "diff": diff, "tf": d["name"]}


def _fib_sniper_entry(
    D: Dict[str, Dict[str, Any]],
    side: str,
    price: float,
    zone: Optional[Dict[str, Any]],
) -> Optional[Tuple[float, str, bool]]:
    if price <= 0:
        return None

    legs: List[Dict[str, Any]] = []
    for tf_name, bars in (("1h", 120), ("4h", 120), ("15m", 80)):
        lg = active_chart_leg(D[tf_name], bars)
        if lg:
            legs.append(lg)

    ratios = [
        ("Fib 0.618 (OTE)", 0.618),
        ("Fib 0.705 (OTE)", 0.705),
        ("Fib 0.5", 0.500),
        ("Fib 0.786", 0.786),
    ]

    best_confluent: Optional[Tuple[float, float, str]] = None
    best_proximal: Optional[Tuple[float, float, str]] = None

    for lg in legs:
        hi = max(lg["A"], lg["B"])
        lo = min(lg["A"], lg["B"])
        span = hi - lo
        if span <= 0:
            continue

        for r_lbl, r_val in ratios:
            lvl = lo + r_val * span
            if side == "LONG" and lvl > price * 1.001:
                continue
            if side == "SHORT" and lvl < price * 0.999:
                continue
            dist_pct = abs(lvl - price) / price * 100.0
            if dist_pct > MAX_ENTRY_DIST_PCT:
                continue

            full_lbl = "%s [%s]" % (r_lbl, lg["tf"])
            confluent = False
            if zone and zone["bottom"] <= lvl <= zone["top"]:
                confluent = True
            elif zone:
                z_span = max(zone["top"] - zone["bottom"], price * 0.001)
                if min(abs(lvl - zone["bottom"]), abs(lvl - zone["top"])) <= 0.35 * z_span:
                    confluent = True

            if confluent:
                if best_confluent is None or dist_pct < best_confluent[0]:
                    best_confluent = (dist_pct, lvl, full_lbl)
            else:
                if best_proximal is None or dist_pct < best_proximal[0]:
                    best_proximal = (dist_pct, lvl, full_lbl)

    if best_confluent:
        return best_confluent[1], best_confluent[2], True
    if best_proximal:
        return best_proximal[1], best_proximal[2], False
    return None


def premium_discount(D: Dict[str, Dict[str, Any]], price: float) -> Optional[Dict[str, Any]]:
    leg = active_chart_leg(D["4h"], 120) or active_chart_leg(D["1h"], 120) or active_chart_leg(D["15m"], 80)
    if not leg:
        return None
    hi = max(leg["A"], leg["B"])
    lo = min(leg["A"], leg["B"])
    if hi <= lo:
        return None
    pos = max(0.0, min(100.0, (price - lo) / (hi - lo) * 100.0))
    zone = "پریمیوم (بالا)" if pos > 50 else "دیسکانت (پایین)"
    return {"pos": pos, "zone": zone, "eq": (hi + lo) / 2.0}


def current_session_fa() -> str:
    wk = " (آخر هفته)" if _is_weekend_utc() else ""
    utc_h = datetime.now(timezone.utc).hour
    if 0 <= utc_h < 7:
        return "سشن آسیا" + wk
    if 7 <= utc_h < 12:
        return "سشن لندن" + wk
    if 12 <= utc_h < 17:
        return "هم‌پوشانی لندن/نیویورک" + wk
    return "سشن نیویورک" + wk


def _session_bonus() -> float:
    utc_h = datetime.now(timezone.utc).hour
    base = 1.5 if (7 <= utc_h < 17) else (-1.0 if utc_h < 7 else 0.5)
    return base - (1.0 if _is_weekend_utc() else 0.0)


def _recent_momentum(D: Dict[str, Dict[str, Any]]) -> float:
    score = 0.0
    for tf_name, weight in (("5m", 1.4), ("15m", 1.8)):
        d = D.get(tf_name)
        if not d:
            continue
        cs: Candles = d["cs"]
        a = max(d["atr"], 1e-12)
        n = len(cs)
        if n < 6:
            continue
        for i in range(n - 5, n):
            recency_mult = 1.6 if i >= n - 2 else 0.75
            body = cs.c[i] - cs.o[i]
            rng = max(cs.h[i] - cs.l[i], 1e-12)
            strength = max(-1.5, min(1.5, body / a))
            close_pos = (cs.c[i] - cs.l[i]) / rng
            bias_c = (close_pos - 0.5) * 2.0
            score += weight * recency_mult * (0.65 * strength + 0.35 * bias_c)

        shift_pct = ((cs.c[-1] - cs.c[-4]) / max(cs.c[-4], 1e-12)) * 100.0
        score += weight * max(-2.2, min(2.2, shift_pct * 1.8))

    return score


def _last_closed_candle_aligned(D: Dict[str, Dict[str, Any]], side: str) -> bool:
    d15 = D.get("15m")
    d5 = D.get("5m")
    if not d15 or not d5 or len(d15["cs"]) < 1 or len(d5["cs"]) < 1:
        return False

    c15, o15, a15 = d15["cs"].c[-1], d15["cs"].o[-1], max(d15["atr"], 1e-12)
    c5, o5 = d5["cs"].c[-1], d5["cs"].o[-1]

    if side == "SHORT":
        if (c15 - o15) >= 0.45 * a15:
            return False
        return (c15 < o15) or (c5 < o5)

    if (o15 - c15) >= 0.45 * a15:
        return False
    return (c15 > o15) or (c5 > o5)


def _counter_pressure_5m(D: Dict[str, Dict[str, Any]], side: str) -> bool:
    d5 = D.get("5m")
    if not d5 or len(d5["cs"]) < 3:
        return False
    c5, o5 = d5["cs"].c, d5["cs"].o
    if side == "LONG":
        return c5[-1] < o5[-1] and c5[-2] < o5[-2] and c5[-3] < o5[-3]
    return c5[-1] > o5[-1] and c5[-2] > o5[-2] and c5[-3] > o5[-3]


def _flow_metrics(D: Dict[str, Dict[str, Any]], side: str) -> Tuple[float, int]:
    ratios: List[float] = []
    aligned_hits = 0
    for tf_name in ("15m", "5m"):
        d = D.get(tf_name)
        if not d:
            continue
        cs: Candles = d["cs"]
        if len(cs.v) < 25:
            continue
        base_vols = [x for x in cs.v[-25:-3] if x > 0]
        recent_vols = [x for x in cs.v[-3:] if x > 0]
        if not base_vols or not recent_vols:
            continue
        avg_base = sum(base_vols) / len(base_vols)
        avg_rec = sum(recent_vols) / len(recent_vols)
        ratios.append(avg_rec / max(avg_base, 1e-12))
        for idx in range(len(cs.c) - 3, len(cs.c)):
            is_bull = cs.c[idx] > cs.o[idx]
            if (side == "LONG" and is_bull) or (side == "SHORT" and not is_bull):
                if cs.v[idx] >= 1.25 * avg_base:
                    aligned_hits += 1
    vol_ratio = sum(ratios) / len(ratios) if ratios else 1.0
    return vol_ratio, aligned_hits


def _is_aligned(trend: str, side: str) -> bool:
    return (side == "LONG" and trend == "UP") or (side == "SHORT" and trend == "DOWN")


def _is_opposed(trend: str, side: str) -> bool:
    return (side == "LONG" and trend == "DOWN") or (side == "SHORT" and trend == "UP")


def _build_chart_intel(D: Dict[str, Dict[str, Any]], price: float) -> Dict[str, Any]:
    d15 = D["15m"]
    d1 = D["1h"]
    sr15 = detect_key_sr_levels(d15["highs"], d15["lows"], d15["cs"].c, d15["atr"], price)
    sr1h = detect_key_sr_levels(d1["highs"], d1["lows"], d1["cs"].c, d1["atr"], price)
    phase15 = detect_market_phase(d15["cs"], d15["atr"], d15["highs"], d15["lows"])
    phase1h = detect_market_phase(d1["cs"], d1["atr"], d1["highs"], d1["lows"])
    lit_long = (
        detect_lit_setup(d15["cs"], d15["atr"], "LONG")
        or detect_lit_setup(D["5m"]["cs"], D["5m"]["atr"], "LONG")
    )
    lit_short = (
        detect_lit_setup(d15["cs"], d15["atr"], "SHORT")
        or detect_lit_setup(D["5m"]["cs"], D["5m"]["atr"], "SHORT")
    )
    fib1h = compute_fib_levels(d1["highs"], d1["lows"], d1["cs"], d1["atr"], price)
    fib15 = compute_fib_levels(d15["highs"], d15["lows"], d15["cs"], d15["atr"], price)

    supports = sr15["supports"] or sr1h["supports"]
    resistances = sr15["resistances"] or sr1h["resistances"]
    return {
        "supports": supports,
        "resistances": resistances,
        "phase15": phase15,
        "phase1h": phase1h,
        "lit_long": lit_long,
        "lit_short": lit_short,
        "fib1h": fib1h,
        "fib15": fib15,
    }


def _phase_label_consistent(intel: Dict[str, Any], pd_: Optional[Dict[str, Any]]) -> str:
    ph = (intel.get("phase15") or {}).get("phase", "")
    lbl = (intel.get("phase15") or {}).get("label") or "-"
    pos = pd_["pos"] if pd_ else 50.0
    if ph == "ACCUMULATION" and pos > 70.0:
        return "انباشت در پریمیوم (نیاز به احتیاط)"
    if ph == "DISTRIBUTION" and pos < 30.0:
        return "توزیع در دیسکانت (نیاز به احتیاط)"
    return lbl


def evaluate_five_pillars(
    symbol: str,
    D: Dict[str, Dict[str, Any]],
    side: str,
    prof: Dict[str, Any],
    ctx: Dict[str, Any],
    sweep_obj: Optional[Dict[str, Any]],
    mss_obj: Optional[Dict[str, Any]],
    lit_obj: Optional[Dict[str, Any]],
    fib_tag: Optional[str],
    fib_conf: bool,
    pd_aligned: bool,
    dist_pct: float,
    risk_pct: float,
    rr1: float,
    rr2: Optional[float],
    book: Optional[float],
) -> Dict[str, Any]:
    d4, d1, d15 = D["4h"], D["1h"], D["15m"]

    tech = 4.0
    tech += 4.0 if _is_aligned(d4["trend"], side) else (-2.0 if _is_opposed(d4["trend"], side) else 0.0)
    tech += 3.5 if _is_aligned(d1["trend"], side) else (-2.0 if _is_opposed(d1["trend"], side) else 0.0)
    tech += 2.0 if _is_aligned(d15["trend"], side) else 0.0
    tech += 2.5 if sweep_obj else 0.0
    tech += 2.0 if lit_obj else 0.0
    tech += 2.5 if mss_obj else 0.0
    tech += 2.0 if fib_conf else (1.0 if fib_tag else 0.0)
    tech += 1.5 if pd_aligned else 0.0
    tech = _clamp(tech)

    fund = 10.0
    notes: List[str] = []
    ba = btc_alignment(ctx, side, symbol)
    if symbol.upper().startswith("BTC_"):
        fund += 3.0
        notes.append("BTC پیشرو بازار")
    elif ba == 1:
        fund += 6.0
        notes.append("هم‌جهت با BTC")
    elif ba == -1:
        fund -= 6.0
        notes.append("خلاف BTC")
    elif ctx.get("ok"):
        notes.append("BTC خنثی")
    else:
        notes.append("داده BTC نامشخص")
    if symbol.upper() in FUNDAMENTAL_WATCH_SYMBOLS:
        fund -= 6.0
        notes.append("رویداد/توکنومیک")
    if NEWS_PAUSE:
        fund -= 7.0
        notes.append("هشدار اخبار کلان")
    fund += _session_bonus()
    fund = _clamp(fund)

    opp = 6.0
    if abs(dist_pct) <= 0.3:
        opp += 6.0
    elif abs(dist_pct) <= 1.0:
        opp += 4.0
    elif abs(dist_pct) <= MAX_ENTRY_DIST_PCT:
        opp += 2.0
    a15 = prof.get("atr15_pct", 0.0)
    if 0.15 <= a15 <= 0.9:
        opp += 3.0
    elif a15 > 1.2:
        opp -= 2.0
    if prof.get("avg_vol_15m", 0.0) > 0:
        opp += 2.0
    if rr1 >= 2.0:
        opp += 3.0
    opp = _clamp(opp)

    vol_ratio, hits = _flow_metrics(D, side)
    flow = 6.0
    if vol_ratio >= 1.8:
        flow += 7.0
    elif vol_ratio >= 1.4:
        flow += 5.0
    elif vol_ratio >= 1.1:
        flow += 3.0
    elif vol_ratio < 0.7:
        flow -= 3.0
    elif vol_ratio < 0.9:
        flow -= 1.5
    flow += min(3.0, 1.5 * hits)
    book_txt = ""
    if book is not None:
        favour = book if side == "LONG" else (1.0 / book if book > 0 else 1.0)
        if favour >= 1.3:
            flow += 4.0
            book_txt = " | عمق سفارش هم‌جهت (%.2f)" % favour
        elif favour <= 0.77:
            flow -= 3.0
            book_txt = " | عمق سفارش مخالف (%.2f)" % favour
        else:
            book_txt = " | عمق سفارش متعادل"
    flow = _clamp(flow)
    flow_txt = "حجم %.1fx%s" % (vol_ratio, book_txt)

    risk = 4.0
    if rr1 >= 2.0:
        risk += 7.0
    elif rr1 >= 1.65:
        risk += 5.0
    elif rr1 >= MIN_RR1_NET:
        risk += 3.0
    if 0.45 <= risk_pct <= 1.8:
        risk += 5.0
    elif MIN_STOP_PCT <= risk_pct <= MAX_STOP_PCT:
        risk += 2.0
    if rr2 is not None and rr2 >= 2.5:
        risk += 2.0
    if _is_opposed(d4["trend"], side):
        risk -= 2.0
    risk = _clamp(risk)

    raw_total = tech + fund + opp + flow + risk
    if sweep_obj and mss_obj:
        raw_total += 2.0
    if _counter_pressure_5m(D, side):
        raw_total -= 3.0

    total = int(max(0, min(100, round(raw_total))))
    grade = "A+" if total >= 85 else "A" if total >= 75 else "B" if total >= 65 else "C"
    return {
        "total_score": total, "grade": grade,
        "tech": tech, "fund": fund, "opp": opp, "flow": flow, "risk": risk,
        "fund_txt": " / ".join(notes), "flow_txt": flow_txt, "vol_ratio": vol_ratio,
    }


def _build_targets(
    D: Dict[str, Dict[str, Any]],
    side: str,
    entry: float,
    sl: float,
    leg: Dict[str, Any],
) -> List[Tuple[str, float, float]]:
    risk_pct = abs(sl - entry) / entry * 100.0
    cost = 2.0 * FEE_PCT
    if risk_pct <= 0:
        return []

    def net_rr(t: float) -> float:
        if side == "LONG" and t <= entry:
            return 0.0
        if side == "SHORT" and t >= entry:
            return 0.0
        dist_pct = abs(t - entry) / entry * 100.0
        return (dist_pct - cost) / (risk_pct + cost)

    A, B, diff = leg["A"], leg["B"], leg["diff"]
    cands: List[Tuple[str, float]] = []

    if side == "LONG":
        if leg["dir"] == "UP":
            cands.append(("سقف موج (1.0)", B))
            cands.append(("فیبو 1.272", A + 1.272 * diff))
            cands.append(("فیبو 1.618", A + 1.618 * diff))
        for tf_name, lbl in (("15m", "BSL 15m"), ("1h", "BSL 1H"), ("4h", "BSL 4H")):
            for _, p in D[tf_name]["highs"]:
                if p > entry:
                    cands.append((lbl, p))
        cands.append(("هدف گام ۱", entry * (1.0 + max(0.85, 1.65 * risk_pct) / 100.0)))
        cands.append(("هدف گام ۲", entry * (1.0 + max(1.35, 2.50 * risk_pct) / 100.0)))
        cands.append(("هدف گام ۳", entry * (1.0 + max(2.05, 3.70 * risk_pct) / 100.0)))
    else:
        if leg["dir"] == "DOWN":
            cands.append(("کف موج (1.0)", B))
            cands.append(("فیبو 1.272", A - 1.272 * diff))
            cands.append(("فیبو 1.618", A - 1.618 * diff))
        for tf_name, lbl in (("15m", "SSL 15m"), ("1h", "SSL 1H"), ("4h", "SSL 4H")):
            for _, p in D[tf_name]["lows"]:
                if p < entry:
                    cands.append((lbl, p))
        cands.append(("هدف گام ۱", entry * (1.0 - max(0.85, 1.65 * risk_pct) / 100.0)))
        cands.append(("هدف گام ۲", entry * (1.0 - max(1.35, 2.50 * risk_pct) / 100.0)))
        cands.append(("هدف گام ۳", entry * (1.0 - max(2.05, 3.70 * risk_pct) / 100.0)))

    cands.sort(key=lambda x: abs(x[1] - entry))
    min_step_pct = max(0.30, 0.45 * risk_pct)
    selected: List[Tuple[str, float, float]] = []
    last_dist = 0.0
    used_labels = set()

    for lbl, lvl in cands:
        if valid_tp1(side, entry, lvl, fee_rt_pct=cost, min_dist_pct=0.50) is None:
            continue
        ratio = net_rr(lvl)
        if ratio < MIN_RR1_NET or ratio > MAX_TP_RR:
            continue
        dist_pct = abs(lvl - entry) / entry * 100.0
        if dist_pct < last_dist + min_step_pct:
            continue
        if lbl in used_labels:
            continue
        selected.append((lbl, lvl, ratio))
        used_labels.add(lbl)
        last_dist = dist_pct
        if len(selected) == 3:
            break

    return selected


def _candidate_side(
    D: Dict[str, Dict[str, Any]],
    pd_: Optional[Dict[str, Any]],
    intel: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    d4, d1, d15 = D["4h"], D["1h"], D["15m"]
    mom = _recent_momentum(D)
    if abs(mom) < MIN_MOMENTUM_ABS:
        return None
    pos = pd_["pos"] if pd_ else 50.0
    ph15 = (intel or {}).get("phase15", {}).get("phase", "")
    ph1h = (intel or {}).get("phase1h", {}).get("phase", "")

    if mom <= -MIN_MOMENTUM_ABS:
        if d4["trend"] == "UP" and d1["trend"] == "UP":
            return None
        if pos < 25.0 or ph15 == "ACCUMULATION" or ph1h == "ACCUMULATION":
            if not (d4["trend"] == "DOWN" and d1["trend"] == "DOWN" and ph15 != "ACCUMULATION" and pos >= 18.0):
                return None
        if d15["trend"] == "DOWN" or d1["trend"] == "DOWN" or d4["trend"] == "DOWN":
            return "SHORT"
        return None

    if d4["trend"] == "DOWN" and d1["trend"] == "DOWN":
        return None
    if pos > 75.0 or ph15 == "DISTRIBUTION" or ph1h == "DISTRIBUTION":
        if not (d4["trend"] == "UP" and d1["trend"] == "UP" and ph15 != "DISTRIBUTION" and pos <= 82.0):
            return None
    if d15["trend"] == "UP" or d1["trend"] == "UP" or d4["trend"] == "UP":
        return "LONG"
    return None


def _entry_mode_label(side: str, price: float, entry: float) -> str:
    diff_pct = (entry - price) / price * 100.0 if price > 0 else 0.0
    if abs(diff_pct) <= 0.15:
        return "بازار"
    if side == "SHORT" and diff_pct > 0:
        return "لیمیت بالا"
    if side == "LONG" and diff_pct < 0:
        return "لیمیت پایین"
    return "لیمیت"


def _build_analysis_lines(
    D: Dict[str, Dict[str, Any]],
    side: str,
    price: float,
    entry: float,
    sl: float,
    entry_src: str,
    sweep_obj: Optional[Dict[str, Any]],
    mss_obj: Optional[Dict[str, Any]],
    lit_obj: Optional[Dict[str, Any]],
    intel: Dict[str, Any],
    pd_: Optional[Dict[str, Any]],
    counter: bool,
    btc_align: int,
    ltf_tag: Optional[str],
    tp1_lbl: str,
    tp1: float,
    counter_5m: bool,
) -> List[str]:
    d4, d1, d15 = D["4h"], D["1h"], D["15m"]
    long = side == "LONG"
    htf = "4H %s / 1H %s / 15m %s" % (TREND_FA[d4["trend"]], TREND_FA[d1["trend"]], TREND_FA[d15["trend"]])
    if pd_:
        htf += " | قیمت در %s (%.0f%%)" % (pd_["zone"], pd_["pos"])
    ph_lbl = _phase_label_consistent(intel, pd_)
    if ph_lbl and ph_lbl != "-":
        htf += " | فاز 15m: %s" % ph_lbl

    if counter:
        mode = "خلاف روند HTF (فقط با Sweep+MSS؛ ریسک نصف شده)"
    elif _is_aligned(d4["trend"], side) and _is_aligned(d1["trend"], side):
        mode = "هم‌راستا با 4H و 1H"
    else:
        mode = "بدون مخالفت ساختار بالاتر"

    trig_parts: List[str] = []
    if lit_obj:
        trig_parts.append("LIT (طعمه %s و بازگشت)" % fmt_price(float(lit_obj["inducement_level"])))
    if sweep_obj:
        trig_parts.append("سوئیپ %s در %s" % (sweep_obj["pool_type"], sweep_obj["tf"]))
    if mss_obj:
        trig_parts.append("MSS در %s" % mss_obj["tf"])
    trig = " + ".join(trig_parts) if trig_parts else "همگرایی زون، S/R و فیبوناچی OTE"

    sup_list = intel.get("supports") or []
    res_list = intel.get("resistances") or []
    sr_txt = ""
    if sup_list or res_list:
        s_val = sup_list[0]["price"] if sup_list else None
        r_val = res_list[0]["price"] if res_list else None
        s_val, _ = dedup_support_ssl(price, s_val, None)
        s_str = fmt_price(s_val) if s_val is not None else "-"
        r_str = fmt_price(r_val) if r_val is not None else "-"
        sr_txt = " | حمایت نزدیک: %s | مقاومت نزدیک: %s" % (s_str, r_str)

    diff_pct = (entry - price) / price * 100.0 if price > 0 else 0.0
    mode_lbl = _entry_mode_label(side, price, entry)
    if counter_5m:
        how = "فشار کندل‌های مخالف در 5m دیده می‌شود؛ قبل از پر شدن %s (%s، %+.2f%%) واکنش/تایید 5m را چک کنید." % (
            mode_lbl, fmt_price(entry), diff_pct)
    elif mode_lbl == "بازار":
        how = "قیمت روی محدوده OTE/زون است؛ ورود با کندل تایید 5m."
    else:
        how = "سفارش %s روی %s (%+.2f%%)؛ اگر قیمت قبل از رسیدن به ورود، TP1 را لمس کرد ستاپ باطل است." % (
            mode_lbl, fmt_price(entry), diff_pct)

    btc_txt = {1: "هم‌جهت با BTC", -1: "خلاف BTC (فقط به‌خاطر Sweep+MSS مجاز شد)", 0: "BTC خنثی/نامشخص"}[btc_align]
    return [
        "ساختار: %s%s" % (htf, sr_txt),
        "جهت: %s | %s | %s" % ("لانگ" if long else "شورت", mode, btc_txt),
        "محرک: %s" % trig,
        "ورود: %s%s. %s" % (entry_src, (" | " + ltf_tag) if ltf_tag else "", how),
        "ابطال: بسته‌شدن کندل 15m %s %s" % ("زیر" if long else "بالای", fmt_price(sl)),
        "مدیریت: در TP1 (%s: %s) ۵۰٪ ببندید و SL را روی ورود بگذارید؛ ۳۰٪ در TP2؛ بقیه تا TP3." % (
            tp1_lbl, fmt_price(tp1)),
    ]


def build_balanced_plan(
    D: Dict[str, Dict[str, Any]],
    price: float,
    prof: Dict[str, Any],
    symbol: str = "",
    ctx: Optional[Dict[str, Any]] = None,
    why: Optional[List[str]] = None,
    intel: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    ctx = ctx or {}
    intel = intel or _build_chart_intel(D, price)

    def no(msg: str) -> None:
        if why is not None:
            why.append(msg)
        return None

    if MIN_AVG_VOL_15M > 0 and prof.get("avg_vol_15m", 0.0) < MIN_AVG_VOL_15M:
        return no("حجم معاملات کم")
    if not _finite(price) or price <= 0:
        return no("قیمت نامعتبر")

    d15, d1, d4, d5 = D["15m"], D["1h"], D["4h"], D["5m"]
    atr15 = d15["atr"]
    leg = active_chart_leg(d1, 120) or active_chart_leg(d4, 120) or active_chart_leg(d15, 80)
    if not leg:
        hi_v = max(d15["cs"].h[-20:])
        lo_v = min(d15["cs"].l[-20:])
        diff = max(hi_v - lo_v, atr15)
        leg = {"dir": "UP" if price >= (hi_v + lo_v) / 2 else "DOWN", "A": lo_v, "B": hi_v, "diff": diff, "tf": "15m"}

    pd_ = premium_discount(D, price)
    side = _candidate_side(D, pd_, intel)
    if not side:
        return no("ساختار موج یا فاز انباشت/توزیع برای ورود در این جهت آماده نیست")
    if side == "LONG" and ctx.get("btc_dumping"):
        return no("ریزش فعال BTC؛ لانگ روی آلت ممنوع")
    if not _last_closed_candle_aligned(D, side):
        return no("آخرین کندل بسته‌شده با جهت سیگنال هم‌راستا نیست")
    long = side == "LONG"

    pen = prof["sweep_pen_atr"]
    buf_atr = prof["sl_buf_atr"]
    sweep_obj = detect_sweep(d15, side, 8, pen) or detect_sweep(d5, side, 8, pen)
    mss_obj = detect_displacement_mss(d15, side, sweep_obj) or detect_displacement_mss(d5, side, sweep_obj)
    lit_obj = intel.get("lit_long") if long else intel.get("lit_short")
    confluence = bool(sweep_obj and mss_obj)

    counter = _is_opposed(d4["trend"], side) or _is_opposed(d1["trend"], side)
    if counter and not confluence:
        return no("خلاف روند 4H/1H و بدون Sweep+MSS کامل")
    btc_align = btc_alignment(ctx, side, symbol)
    if btc_align == -1 and not confluence:
        return no("خلاف جهت BTC و بدون Sweep+MSS کامل")
    pos = pd_["pos"] if pd_ else 50.0
    pd_aligned = pos <= 50.0 if long else pos >= 50.0
    if ((long and pos > 65.0) or ((not long) and pos < 35.0)) and not confluence:
        return no("قیمت در ناحیه افراطی موج است و Sweep+MSS کامل ندارد")

    zone = pick_ict_zone([d15, d5], side, price)
    fib_pick = _fib_sniper_entry(D, side, price, zone)
    fib_lvl: Optional[float] = None
    fib_lbl: Optional[str] = None
    fib_conf = False
    if fib_pick:
        fib_lvl, fib_lbl, fib_conf = fib_pick

    trigger_ok = confluence or bool(zone and fib_conf) or (
        bool(sweep_obj or mss_obj or lit_obj) and bool(zone or fib_pick)
    )
    if not trigger_ok:
        return no("محرک چارت کامل نیست (LIT/Sweep/MSS یا همگرایی زون+فیبو دیده نشد)")

    entry = price
    entry_src = "قیمت بازار"
    if fib_pick and fib_conf and fib_lvl is not None:
        entry, entry_src = fib_lvl, "%s (همگرا با زون)" % fib_lbl
    elif zone:
        span = zone["top"] - zone["bottom"]
        if zone["bottom"] <= price <= zone["top"]:
            entry, entry_src = price, "داخل زون %s" % zone["kind"]
        else:
            cand = zone["top"] - 0.25 * span if long else zone["bottom"] + 0.25 * span
            if (long and cand <= price) or ((not long) and cand >= price):
                entry, entry_src = cand, "لبه زون %s [%s]" % (zone["kind"], zone["tf"])
    elif lit_obj and _finite(lit_obj.get("inducement_level")):
        lvl_lit = float(lit_obj["inducement_level"])
        if (long and lvl_lit <= price) or ((not long) and lvl_lit >= price):
            entry, entry_src = lvl_lit, "سطح LIT (%s)" % fmt_price(lvl_lit)
    elif fib_pick and fib_lvl is not None:
        entry, entry_src = fib_lvl, str(fib_lbl)
    if (long and entry > price) or ((not long) and entry < price):
        entry, entry_src = price, "قیمت بازار"

    if lit_obj and fib_lbl:
        model_tag = "LIT + %s" % fib_lbl
    elif fib_conf and zone:
        model_tag = "همگرایی %s + %s" % (fib_lbl, zone["kind"])
    elif zone:
        model_tag = "ICT %s" % zone["kind"]
    elif fib_lbl:
        model_tag = "نقطه‌زن فیبو OTE"
    else:
        model_tag = "ساختار"

    min_dist = max(entry * max(MIN_STOP_PCT, 0.85) / 100.0, 0.90 * atr15, buf_atr * atr15)
    sl = entry - min_dist if long else entry + min_dist
    anchors: List[float] = []
    if zone:
        anchors.append(zone["bottom"] - buf_atr * atr15 if long else zone["top"] + buf_atr * atr15)
    if sweep_obj:
        anchors.append(sweep_obj["extreme"] - 0.25 * atr15 if long else sweep_obj["extreme"] + 0.25 * atr15)
    if lit_obj and _finite(lit_obj.get("sweep_extreme")):
        ext_lit = float(lit_obj["sweep_extreme"])
        anchors.append(ext_lit - 0.25 * atr15 if long else ext_lit + 0.25 * atr15)
    for a_ in anchors:
        if long and a_ < entry:
            sl = min(sl, a_)
        elif (not long) and a_ > entry:
            sl = max(sl, a_)

    entry, sl, ltf_tag = ltf_refine_entry(D, side, entry, sl, price, prof)
    if ltf_tag:
        model_tag = "%s | %s" % (model_tag, ltf_tag)

    if long and not (sl < entry and price > sl):
        return no("قیمت از حد ضرر ساختاری عبور کرده")
    if (not long) and not (sl > entry and price < sl):
        return no("قیمت از حد ضرر ساختاری عبور کرده")

    dist_pct = (entry - price) / price * 100.0
    if abs(dist_pct) > MAX_ENTRY_DIST_PCT:
        return no("نقطه ورود از قیمت دورتر از %.1f%% است" % MAX_ENTRY_DIST_PCT)

    raw_risk = abs(sl - entry) / entry * 100.0
    if raw_risk > MAX_STOP_PCT:
        return no("حد ضرر ساختاری %.1f%% و بیش از سقف %.1f%% است" % (raw_risk, MAX_STOP_PCT))
    risk_pct = max(MIN_STOP_PCT, raw_risk)
    sl = entry * (1.0 - risk_pct / 100.0) if long else entry * (1.0 + risk_pct / 100.0)

    cost = 2.0 * FEE_PCT
    targets = _build_targets(D, side, entry, sl, leg)
    if not targets:
        return no("هدف معتبر با فاصله منطقی و RR خالص پیدا نشد")

    tp1_lbl, tp1, rr1 = targets[0]
    if rr1 < MIN_RR1_NET:
        return no("RR خالص TP1 (%.2f) کمتر از حداقل %.2f است" % (rr1, MIN_RR1_NET))
    tp2_lbl, tp2, rr2 = targets[1] if len(targets) > 1 else ("", None, None)
    tp3_lbl, tp3, rr3 = targets[2] if len(targets) > 2 else ("", None, None)

    book = fetch_book_ratio(symbol, price) if symbol else None
    pillars = evaluate_five_pillars(
        symbol, D, side, prof, ctx, sweep_obj, mss_obj, lit_obj, fib_lbl, fib_conf,
        pd_aligned, dist_pct, risk_pct, rr1, rr2, book,
    )
    score = max(0, min(100, pillars["total_score"] - (4 if counter else 0)))
    grade = "A+" if score >= 85 else "A" if score >= 75 else "B" if score >= 65 else "C"

    counter_5m = _counter_pressure_5m(D, side)
    mode_lbl = _entry_mode_label(side, price, entry)
    if counter_5m:
        status = "منتظر تایید 5m (فشار کندل مخالف در محدوده %s)" % ("لانگ" if long else "شورت")
    elif mode_lbl == "بازار":
        status = "ورود در محدوده OTE/زون؛ منتظر کندل تایید 5m"
    else:
        status = "منتظر رسیدن قیمت به %s (%+.2f%%)" % (mode_lbl, dist_pct)

    analysis = _build_analysis_lines(
        D, side, price, entry, sl, entry_src, sweep_obj, mss_obj, lit_obj, intel, pd_,
        counter, btc_align, ltf_tag, tp1_lbl, tp1, counter_5m,
    )

    return {
        "side": side, "entry": entry, "entry_src": entry_src, "model_tag": model_tag,
        "sl": sl, "risk_pct": risk_pct,
        "tp1": tp1, "tp1_lbl": tp1_lbl, "rr1": rr1,
        "tp2": tp2, "tp2_lbl": tp2_lbl, "rr2": rr2,
        "tp3": tp3, "tp3_lbl": tp3_lbl, "rr3": rr3,
        "dist_pct": dist_pct, "status": status, "analysis": analysis,
        "confluence": confluence, "counter": counter, "sweep": sweep_obj,
        "mss": mss_obj, "lit": lit_obj, "pillars": pillars, "score": score, "grade": grade,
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


def _is_top_tradable(p: Dict[str, Any]) -> bool:
    pl = p.get("pillars") or {}
    flow = float(pl.get("flow", 0.0))
    if p.get("score", 0) < MIN_REPORT_SCORE:
        return False
    if flow < MIN_FLOW_FOR_TOP and not p.get("confluence"):
        return False
    return True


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
    if p.get("counter"):
        target_risk_usdt *= 0.5
    effective_stop_pct = max(0.1, risk_pct + cost)
    suggested_notional = target_risk_usdt / (effective_stop_pct / 100.0)
    notional = min(suggested_notional, CAPITAL_USDT * lev)
    margin = notional / lev
    actual_risk_usdt = notional * (effective_stop_pct / 100.0)
    actual_risk_pct = (actual_risk_usdt / CAPITAL_USDT) * 100.0 if CAPITAL_USDT > 0 else 0.0

    how = _entry_mode_label(side, r["price"], entry)
    badge = "⚠️ COUNTER" if p.get("counter") else ("🟢 Sweep + MSS" if p.get("confluence") else "⚪ OTE/زون")
    arrow = "🟩 LONG" if side == "LONG" else "🟥 SHORT"

    pl = p["pillars"]
    lines = [
        "<b>%s</b> | %s (%s) | %s | امتیاز <b>%d/100 [%s]</b>"
        % (html.escape(r["symbol"]), arrow, how, html.escape(badge), p["score"], p["grade"]),
        "• قیمت: <code>%s</code> | ورود: <code>%s</code> (%+.2f%%)"
        % (fmt_price(r["price"]), fmt_price(entry), p["dist_pct"]),
        "• حد ضرر: <code>%s</code> (%.2f%%)" % (fmt_price(sl), risk_pct),
    ]
    for idx, (tp_key, lbl_key, rr_key) in enumerate(
        [("tp1", "tp1_lbl", "rr1"), ("tp2", "tp2_lbl", "rr2"), ("tp3", "tp3_lbl", "rr3")], start=1
    ):
        val, ratio, lbl = p.get(tp_key), p.get(rr_key), p.get(lbl_key) or ""
        if val is not None and ratio is not None:
            lines.append("• TP%d [%s]: <code>%s</code> (RR خالص %.2f)" % (idx, html.escape(lbl), fmt_price(val), ratio))
    lines.append(
        "• اهرم %.0fx | حجم: <b>%.2f USDT</b> (مارجین %.2f) | ریسک: %.2f%% = %.2f USDT"
        % (lev, notional, margin, actual_risk_pct, actual_risk_usdt)
    )
    lines.append(
        "• ۵ محور: تکنیکال %.0f | بازار %.0f (%s) | فرصت %.0f | جریان %.0f (%s) | ریسک %.0f"
        % (pl["tech"], pl["fund"], html.escape(pl["fund_txt"]), pl["opp"], pl["flow"],
           html.escape(pl["flow_txt"]), pl["risk"])
    )
    lines.append("• مدل: %s" % html.escape(p["model_tag"]))
    for ln in p["analysis"]:
        lines.append("   ◦ %s" % html.escape(ln))
    lines.append("• وضعیت: %s" % html.escape(p["status"]))
    return lines


_PILLAR_FA = {"tech": "تکنیکال", "fund": "بازار", "opp": "فرصت", "flow": "جریان", "risk": "ریسک"}


def _format_ote_summary(D: Dict[str, Dict[str, Any]], side: str, price: float) -> str:
    if side not in ("LONG", "SHORT"):
        return "-"
    for tf_name, bars in (("1h", 120), ("4h", 120), ("15m", 80)):
        lg = active_chart_leg(D[tf_name], bars)
        if not lg:
            continue
        ote = sanitize_fib_ote(side, price, min(lg["A"], lg["B"]), max(lg["A"], lg["B"]))
        if ote:
            return "OTE %s-%s [%s]" % (fmt_price(ote[0]), fmt_price(ote[1]), tf_name)
    return "-"


def coin_analysis_fa(r: Dict[str, Any], compact_mode: bool = False) -> List[str]:
    D = r["D"]
    price = r["price"]
    liq = r["liq"]
    prof = r.get("prof", {})
    intel = r.get("intel") or _build_chart_intel(D, price)
    plan = r.get("plan")
    why = r.get("why") or []
    pd_ = premium_discount(D, price)
    pd_txt = "%s %.0f%%" % (pd_["zone"], pd_["pos"]) if pd_ else "نامشخص"
    trend = "4H %s / 1H %s / 15m %s" % (
        TREND_FA[D["4h"]["trend"]], TREND_FA[D["1h"]["trend"]], TREND_FA[D["15m"]["trend"]])

    reason_txt = "؛ ".join(why[:2]) if why else "بدون ستاپ"
    raw_side = plan["side"] if plan else ("LONG" if (D["4h"]["trend"] == "UP" and D["1h"]["trend"] == "UP") else "NO_BIAS")
    side = normalize_bias_label(raw_side, reason_txt if not plan else "")

    sw = None
    if side in ("LONG", "SHORT"):
        pen = prof.get("sweep_pen_atr", 0.05)
        sw = detect_sweep(D["15m"], side, 8, pen) or detect_sweep(D["5m"], side, 8, pen)

    sup_list = intel.get("supports") or []
    res_list = intel.get("resistances") or []
    sup_raw = sup_list[0]["price"] if sup_list else None
    res_raw = res_list[0]["price"] if res_list else None
    sup_clean, ssl_clean = dedup_support_ssl(price, sup_raw, liq.get("ssl"))

    sup_txt = fmt_price(sup_clean) if sup_clean is not None else "-"
    res_txt = fmt_price(res_raw) if res_raw is not None else "-"
    ssl_txt = (fmt_price(ssl_clean) + ("(EQL)" if liq.get("eql") else "")) if ssl_clean is not None else "-"
    bsl_val = liq.get("bsl")
    bsl_txt = (fmt_price(bsl_val) + ("(EQH)" if liq.get("eqh") else "")) if bsl_val else "-"
    ote_txt = _format_ote_summary(D, side, price)

    if plan and _is_top_tradable(plan):
        verdict = "🎯 ستاپ %s | ورود %s | SL %s | TP1 %s | امتیاز %d" % (
            plan["side"], fmt_price(plan["entry"]), fmt_price(plan["sl"]), fmt_price(plan["tp1"]), plan["score"])
    elif plan:
        pl = plan["pillars"]
        weakest = min(_PILLAR_FA, key=lambda k: pl[k])
        verdict = "👀 پایش %s (امتیاز %d، ضعیف‌ترین: %s %.0f/20)" % (
            plan["side"], plan["score"], _PILLAR_FA[weakest], pl[weakest])
    else:
        verdict = "⛔ %s: %s" % (side, reason_txt)

    if compact_mode and not (plan and _is_top_tradable(plan)):
        sw_part = " | Sweep:%db" % sw["age"] if sw else ""
        return [
            "• <b>%s</b> (%s) | %s | %s%s" % (
                html.escape(r["symbol"]), fmt_price(price), html.escape(trend), html.escape(verdict), html.escape(sw_part)
            )
        ]

    sw_txt = " | Sweep:%db (%s)" % (sw["age"], sw["pool_type"]) if sw else ""
    lvl_txt = "S:%s / R:%s" % (sup_txt, res_txt)
    if ssl_txt != "-":
        lvl_txt += " / SSL:%s" % ssl_txt
    if bsl_txt != "-":
        lvl_txt += " / BSL:%s" % bsl_txt
    ote_part = " | %s" % ote_txt if ote_txt != "-" else ""
    return [
        "<b>%s</b> (%s) | %s | %s | %s%s" % (
            html.escape(r["symbol"]), fmt_price(price), side, html.escape(trend), html.escape(pd_txt), html.escape(sw_txt)
        ),
        "• %s | %s%s" % (html.escape(verdict), html.escape(lvl_txt), html.escape(ote_part)),
    ]


def format_report(results: List[Dict[str, Any]], errors: List[Tuple[str, str]], ctx: Dict[str, Any]) -> str:
    lev = max(1.0, min(MAX_LEVERAGE, TARGET_LEVERAGE))
    if ctx.get("ok"):
        btc_line = "BTC: 4H %s / 1H %s" % (TREND_FA[ctx["btc_4h"]], TREND_FA[ctx["btc_1h"]])
        if ctx.get("btc_dumping"):
            btc_line += " (ریزش فعال - لانگ قفل)"
    else:
        btc_line = "BTC: نامشخص"

    setups: List[Tuple[int, int, float, List[str]]] = []
    for r in results:
        p = r.get("plan")
        if p and _is_top_tradable(p):
            block = full_entry_block_fa(r)
            if block:
                aligned_rank = 0 if not p.get("counter") else 1
                setups.append((aligned_rank, -p["score"], -p["rr1"], block))
    setups.sort(key=lambda x: (x[0], x[1], x[2]))
    shown = setups[:MAX_SETUPS_IN_REPORT]
    compact_mode = len(shown) == 0

    header_lines = [
        "📊 <b>تحلیل حرفه‌ای سبک LIT + MSS + فیبو OTE (5m/15m/1H/4H)</b> — %s" % local_now(),
        "%s | %s | اهرم %.0fx | ارسال هر %.0f ساعت | آستانه امتیاز %.0f"
        % (current_session_fa(), btc_line, lev, SEND_EVERY_HOURS, MIN_REPORT_SCORE),
        "ارزهای بررسی‌شده: %d | ستاپ تاییدشده: %d" % (len(results), len(shown)),
    ]
    if shown:
        header_lines.append("\n🎯 <b>برترین ستاپ‌ها</b>")
        for _, _, _, block in shown:
            header_lines.append("\n".join(block))
    else:
        header_lines.append("\n⏸ ستاپ باکیفیت تایید نشد؛ حالت فشرده فعال است.")

    coin_blocks: List[str] = []
    for r in results:
        try:
            coin_blocks.append("\n".join(coin_analysis_fa(r, compact_mode=compact_mode)))
        except Exception:
            coin_blocks.append("• %s: خطا در تحلیل" % html.escape(r["symbol"]))

    err_lines = ["❗ %s: %s" % (html.escape(s), html.escape(e[:120])) for s, e in errors]
    footer = "⚠️ تحلیل آموزشی است، نه توصیه مالی. ریسک هر معامله را به %.1f%% سرمایه محدود کنید." % RISK_PCT

    body = "\n\n".join(header_lines + ["🧭 <b>تحلیل تک‌تک ارزها</b>"] + coin_blocks + err_lines + [footer])
    return body


def analyze_symbol(symbol: str, ctx: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    C = {tf: fetch_klines(symbol, tf) for tf in ("4h", "1h", "15m", "5m")}
    price = fetch_price(symbol) or C["5m"].c[-1]
    D: Dict[str, Any] = {tf: build_tf(C[tf], tf) for tf in ("4h", "1h", "15m", "5m")}

    last_close = D["5m"]["close"]
    if abs(price - last_close) / last_close > 0.02:
        price = last_close
    prof = coin_volatility_profile(D, price)
    intel = _build_chart_intel(D, price)
    why: List[str] = []
    plan = build_balanced_plan(D, price, prof, symbol=symbol, ctx=ctx, why=why, intel=intel)
    liq = ict_liquidity_pools(D["15m"], price)
    return {
        "symbol": symbol, "price": price, "D": D, "plan": plan,
        "liq": liq, "prof": prof, "intel": intel, "why": why,
    }


def to_plain(text: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", text))


def write_report_file(parts: List[str]) -> None:
    path = os.getenv("REPORT_FILE", "report.txt")
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n\n".join(parts).strip() + "\n")
    except OSError as e:
        log.warning("could not write %s: %s", path, e)


def send_telegram(text: str) -> bool:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    blocks = text.split("\n\n")
    chunks = split_telegram_blocks(blocks, limit=3800)
    if not token or not chat:
        log.warning("TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is missing")
        print(text)
        return False
    ok = True
    url = "https://api.telegram.org/bot%s/sendMessage" % token
    for idx, chunk in enumerate(chunks, start=1):
        try:
            resp = http_json(
                url,
                body={"chat_id": chat, "text": chunk, "parse_mode": "HTML", "disable_web_page_preview": True},
            )
            if not isinstance(resp, dict) or not resp.get("ok"):
                log.error("telegram chunk %d failed: %s", idx, resp)
                ok = False
            else:
                log.info("telegram chunk %d sent successfully", idx)
        except ScanError as e:
            log.error("telegram chunk %d error: %s", idx, e)
            ok = False
    return ok


def _seconds_until_next_slot(every_hours: float) -> float:
    period = max(60.0, every_hours * 3600.0)
    now = time.time()
    rem = period - (now % period)
    return rem if rem > 5.0 else period


def run_once(args: argparse.Namespace) -> int:
    symbols = [normalize_symbol(s) for s in args.symbols.split(",") if s.strip()]
    symbols = list(dict.fromkeys(symbols))
    if not symbols:
        return 2

    results: List[Dict[str, Any]] = []
    errors: List[Tuple[str, str]] = []
    pairs = fetch_pairs()
    if pairs:
        for sym in [x for x in symbols if x.lower() not in pairs]:
            errors.append((sym, "جفت‌ارز در LBank پیدا نشد"))
        symbols = [x for x in symbols if x.lower() in pairs]

    ctx = market_context()
    for sym in symbols:
        try:
            results.append(analyze_symbol(sym, ctx))
        except ScanError as e:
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
            log.info("skipping telegram send; %.0fs remaining until next slot", rem_sec)
            return False
        sent = send_telegram(t)
        if sent:
            _write_last_send_ts(time.time())
        return sent

    if not results:
        send(
            "❗ <b>اسکن ناموفق بود</b>\n"
            + "\n".join("%s: %s" % (html.escape(s), html.escape(e[:150])) for s, e in errors)
        )
        write_report_file(outbox)
        return 1

    ok = send(format_report(results, errors, ctx))
    write_report_file(outbox)
    if ALLOW_DIRECT_TELEGRAM and not args.dry_run and can_send and not ok:
        log.error("telegram send failed")
        return 3
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="LIT + MSS + Fib OTE scanner")
    ap.add_argument("--symbols", default=os.getenv("SYMBOLS", DEFAULT_SYMBOLS))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force-send", action="store_true", help="Send immediately and update schedule state")
    ap.add_argument("--loop", action="store_true", help="Align with exact SEND_EVERY_HOURS clock slots")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    if not args.loop:
        return run_once(args)

    first = True
    while True:
        if not first:
            sleep_sec = _seconds_until_next_slot(SEND_EVERY_HOURS)
            log.info("sleeping %.0fs until next scheduled %gh slot", sleep_sec, SEND_EVERY_HOURS)
            time.sleep(sleep_sec)
        first = False
        try:
            run_once(args)
        except Exception:
            log.exception("scan run failed")


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
