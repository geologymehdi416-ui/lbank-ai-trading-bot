#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
signal_scanner.py
-----------------
Analysis-only crypto futures signal scanner (NO order execution).
"""
from __future__ import annotations

import argparse
import csv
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

from sniper_filter import evaluate_sniper_gate

log = logging.getLogger("signal_scanner")

LBANK_BASE = os.getenv("LBANK_BASE_URL", "https://api.lbkex.com").rstrip("/")
DEFAULT_SYMBOLS = (
    "BTC_USDT,ETH_USDT,SOL_USDT,BNB_USDT,XRP_USDT,"
    "DOGE_USDT,ADA_USDT,AVAX_USDT,LINK_USDT,TON_USDT,"
    "DOT_USDT,LTC_USDT,ATOM_USDT,NEAR_USDT,BCH_USDT,"
    "TRX_USDT,HBAR_USDT,ICP_USDT,FIL_USDT,ETC_USDT,XLM_USDT,ALGO_USDT"
)


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


MIN_SCORE = _env_float("MIN_SCORE", 75.0)
RISK_PCT = _env_float("RISK_PCT", 0.5)
MAX_LEVERAGE = _env_float("MAX_LEVERAGE", 5.0)
REQUEST_INTERVAL = _env_float("REQUEST_INTERVAL", 0.25)
COOLDOWN_H = _env_float("SIGNAL_COOLDOWN_H", 4.0)
STATE_FILE = os.getenv("STATE_FILE", "signal_state.json")
SCAN_LOG_FILE = os.getenv("SCAN_LOG_FILE", "scan_log.csv")
DIAG_FILE = os.getenv("DIAG_FILE", "diag_report.txt")

INDICATOR_FILTER = os.getenv("INDICATOR_FILTER", "0").strip() == "1"
FIB_CONFIRM = os.getenv("FIB_CONFIRM", "0").strip() == "1"
SWING_MIN_AMP = _env_float("SWING_MIN_AMP", 0.0)
FIB_EXT_LEVELS = (1.272, 1.618)
FIB_PTS_OVERLAP = 5
FIB_PTS_ZONE = 2

MAX_STOP_PCT = 3.0
MAX_STOP_ATR = 3.0
MIN_STOP_ATR = 0.5
MIN_ATR_PCT = 0.0004
MAX_ATR_PCT = 0.03
MIN_VOL_RATIO = 0.5
MIN_CANDLES = 100

MIN_STOP_PCT = 0.25
FEE_PCT = _env_float("FEE_PCT", 0.06)
CONFIRM_VOL = _env_float("CONFIRM_VOL", 1.2)
CONFIRM_BODY = _env_float("CONFIRM_BODY", 0.5)
MIN_RR2_NET = 1.5
MAX_TP_RR = _env_float("MAX_TP_RR", 5.0)
CONDITIONAL_MIN_RR = _env_float("CONDITIONAL_MIN_RR", 1.0)
EXPIRY_H = _env_float("EXPIRY_H", 4.0)
TP_MIN_RR_NET = _env_float("TP_MIN_RR_NET", 0.5)
WATCH_MIN = 60
CARD_MIN_RR = _env_float("CARD_MIN_RR", 0.0)
STRUCT_CAP = 60
MAX_SAME_DIR = 2
MSS_MAX_DELAY = 8
MSS_MIN_BODY = 0.8
MIN_ATR_RANK = 0.10
QUIET_RANGE_RANK = 0.10
BREAKOUT_WINDOW = 20
BREAKOUT_MAX_RANK = 0.30
BREAKOUT_MIN_VOL = 1.2

TF_MAP: Dict[str, Tuple[str, int]] = {
    "1m": ("minute1", 60),
    "5m": ("minute5", 300),
    "15m": ("minute15", 900),
    "1h": ("hour1", 3600),
    "4h": ("hour4", 14400),
}

TREND_FA = {"UP": "صعودی", "DOWN": "نزولی", "RANGE": "رنج"}
TREND_ARROW = {"UP": "↑", "DOWN": "↓", "RANGE": "↔"}
DECISION_FA = {"ENTER": "ورود", "CONDITIONAL": "شرطی (هنوز ورود نکن)", "NO_ENTRY": "ورود نکن"}
REGIME_FA = {"DEAD": "مرده", "QUIET": "فشرده", "NORMAL": "عادی", "WILD": "پرنوسان"}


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
    retries: int = 4,
    timeout: float = 15.0,
) -> Any:
    if params:
        url = url + "?" + urllib.parse.urlencode(params)
    data = None
    headers = {"User-Agent": "signal-scanner/1.1", "Accept": "application/json"}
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
                delay = float(2 ** attempt)
                ra = e.headers.get("Retry-After") if e.headers else None
                if ra:
                    try:
                        delay = max(delay, float(ra))
                    except ValueError:
                        pass
                time.sleep(min(delay, 30))
                continue
            raise ScanError("%s" % last_err)
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            last_err = "network: %s" % (getattr(e, "reason", None) or e)
            time.sleep(min(2 ** attempt, 20))
        except (json.JSONDecodeError, ValueError):
            last_err = "invalid JSON response"
            time.sleep(min(2 ** attempt, 20))
    raise ScanError("request failed after %d tries (%s)" % (retries, last_err))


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


def fetch_klines(symbol: str, tf: str, size: int = 300) -> Candles:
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
    age = time.time() - (rows[-1][0] + sec)
    if age > 2 * sec + 120:
        raise ScanError("kline %s %s: stale data" % (symbol, tf))
    return Candles(rows)


def fetch_price(symbol: str) -> Optional[float]:
    try:
        data = http_json(LBANK_BASE + "/v2/ticker/24hr.do", {"symbol": symbol.lower()})
        items = data.get("data") if isinstance(data, dict) else None
        if isinstance(items, list) and items:
            tk = items[0].get("ticker", {})
            p = float(tk.get("latest"))
            if p > 0:
                return p
    except (ScanError, TypeError, ValueError, AttributeError):
        pass
    return None


def fetch_pairs() -> Optional[set]:
    try:
        data = http_json(LBANK_BASE + "/v2/currencyPairs.do")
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


def volume_ratio(v: List[float]) -> float:
    if len(v) < 24:
        return 1.0
    recent = sum(v[-3:]) / 3.0
    base = sum(v[-23:-3]) / 20.0
    if base <= 0:
        return 1.0
    return recent / base


def find_swings(
    h: List[float], l: List[float], n: int = 3
) -> Tuple[List[Tuple[int, float]], List[Tuple[int, float]]]:
    highs: List[Tuple[int, float]] = []
    lows: List[Tuple[int, float]] = []
    for i in range(n, len(h) - n):
        if all(h[i] > h[i - k] for k in range(1, n + 1)) and all(
            h[i] >= h[i + k] for k in range(1, n + 1)
        ):
            highs.append((i, h[i]))
        if all(l[i] < l[i - k] for k in range(1, n + 1)) and all(
            l[i] <= l[i + k] for k in range(1, n + 1)
        ):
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
    c: List[float], highs: List[Tuple[int, float]], lows: List[Tuple[int, float]]
) -> str:
    if not highs or not lows:
        return "RANGE"
    st = structure_dir(highs, lows)
    last = c[-1]
    if st == 1:
        return "RANGE" if last < lows[-1][1] * 0.995 else "UP"
    if st == -1:
        return "RANGE" if last > highs[-1][1] * 1.005 else "DOWN"
    if last > highs[-1][1]:
        return "UP"
    if last < lows[-1][1]:
        return "DOWN"
    return "RANGE"


def filter_swings_amp(h: List[float], l: List[float], highs, lows, at: List[float], min_amp: float):
    if min_amp <= 0:
        return highs, lows

    def amp_ok(i: int, price: float, is_high: bool) -> bool:
        a = at[i] if i < len(at) else at[-1]
        for j in range(i + 1, min(len(h), i + 11)):
            if is_high and price - min(l[i:j + 1]) >= min_amp * a:
                return True
            if (not is_high) and max(h[i:j + 1]) - price >= min_amp * a:
                return True
        return False

    return (
        [p for p in highs if amp_ok(p[0], p[1], True)],
        [p for p in lows if amp_ok(p[0], p[1], False)],
    )


def build_tf(cs: Candles, name: str) -> Dict[str, Any]:
    c, h, l = cs.c, cs.h, cs.l
    at = atr(h, l, c)
    highs, lows = find_swings(h, l, 2 if name == "4h" else 3)
    highs, lows = filter_swings_amp(h, l, highs, lows, at, SWING_MIN_AMP)
    st = structure_dir(highs, lows)
    recent_atr = at[-100:]
    atr_rank = sum(1 for x in recent_atr if x <= at[-1]) / float(len(recent_atr))
    trend = structure_trend(c, highs, lows)
    return {
        "name": name,
        "cs": cs,
        "close": c[-1],
        "atr": max(at[-1], c[-1] * 1e-6),
        "vol_ratio": volume_ratio(cs.v),
        "highs": highs,
        "lows": lows,
        "struct": st,
        "trend": trend,
        "atr_rank": atr_rank,
        "atr_list": at,
    }


def detect_sweep(d: Dict[str, Any], side: str, lookback: int) -> Optional[Dict[str, Any]]:
    cs: Candles = d["cs"]
    n = len(cs)
    a = d["atr"]
    long = side == "LONG"
    pts = [p for p in (d["lows"] if long else d["highs"]) if p[0] >= n - 150]
    for j in range(n - 1, max(n - 1 - lookback, 2), -1):
        for si, lvl in reversed(pts):
            if si >= j - 1:
                continue
            if long:
                ok = (
                    cs.l[j] < lvl - 0.03 * a
                    and cs.c[j] > lvl
                    and all(x >= lvl for x in cs.c[si + 1:j])
                )
                ext = min(cs.l[j:]) if ok else 0.0
            else:
                ok = (
                    cs.h[j] > lvl + 0.03 * a
                    and cs.c[j] < lvl
                    and all(x <= lvl for x in cs.c[si + 1:j])
                )
                ext = max(cs.h[j:]) if ok else 0.0
            if ok:
                return {"idx": j, "level": lvl, "extreme": ext, "age": n - 1 - j, "tf": d["name"]}
    return None


def detect_mss(d: Dict[str, Any], side: str, sweep: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    cs: Candles = d["cs"]
    a = d["atr"]
    j = sweep["idx"]
    end = min(len(cs), j + MSS_MAX_DELAY + 1)
    if side == "LONG":
        prior = [p for p in d["highs"] if p[0] < j]
        if not prior:
            return None
        lvl = prior[-1][1]
        for k in range(j, end):
            if cs.c[k] > lvl and (cs.c[k] - cs.o[k]) >= MSS_MIN_BODY * a:
                return {"idx": k, "level": lvl, "tf": d["name"]}
    else:
        prior = [p for p in d["lows"] if p[0] < j]
        if not prior:
            return None
        lvl = prior[-1][1]
        for k in range(j, end):
            if cs.c[k] < lvl and (cs.o[k] - cs.c[k]) >= MSS_MIN_BODY * a:
                return {"idx": k, "level": lvl, "tf": d["name"]}
    return None


def detect_bos(d: Dict[str, Any], side: str, within: int = 6) -> Optional[Dict[str, Any]]:
    cs: Candles = d["cs"]
    n = len(cs)
    if side == "LONG":
        prior = [p for p in d["highs"] if p[0] < n - within]
        if prior and max(cs.c[-within:]) > prior[-1][1]:
            return {"level": prior[-1][1], "tf": d["name"]}
    else:
        prior = [p for p in d["lows"] if p[0] < n - within]
        if prior and min(cs.c[-within:]) < prior[-1][1]:
            return {"level": prior[-1][1], "tf": d["name"]}
    return None


def find_fvgs(cs: Candles, atr_v: float, side: str, lookback: int = 50) -> List[Dict[str, float]]:
    n = len(cs)
    out: List[Dict[str, float]] = []
    for i in range(max(2, n - lookback), n):
        if side == "LONG":
            lo, hi = cs.h[i - 2], cs.l[i]
            if hi > lo and hi - lo >= 0.1 * atr_v:
                later = min(cs.l[i + 1:]) if i + 1 < n else float("inf")
                if later > lo:
                    out.append({"bottom": lo, "top": hi})
        else:
            hi, lo = cs.l[i - 2], cs.h[i]
            if hi > lo and hi - lo >= 0.1 * atr_v:
                later = max(cs.h[i + 1:]) if i + 1 < n else float("-inf")
                if later < hi:
                    out.append({"bottom": lo, "top": hi})
    return out


def find_obs(cs: Candles, atr_v: float, side: str, lookback: int = 60) -> List[Dict[str, float]]:
    n = len(cs)
    out: List[Dict[str, float]] = []
    for i in range(max(1, n - lookback), n - 3):
        if side == "LONG" and cs.c[i] < cs.o[i]:
            move = max(cs.h[i + 1:i + 4]) - cs.h[i]
            if move >= 0.8 * atr_v and min(cs.c[i + 1:]) > cs.l[i]:
                out.append({"bottom": cs.l[i], "top": cs.o[i]})
        elif side == "SHORT" and cs.c[i] > cs.o[i]:
            move = cs.l[i] - min(cs.l[i + 1:i + 4])
            if move >= 0.8 * atr_v and max(cs.c[i + 1:]) < cs.h[i]:
                out.append({"bottom": cs.o[i], "top": cs.h[i]})
    return out


def _zones_for(d: Dict[str, Any], side: str) -> List[Dict[str, Any]]:
    zs: List[Dict[str, Any]] = []
    for z in find_fvgs(d["cs"], d["atr"], side):
        zs.append({"bottom": z["bottom"], "top": z["top"], "kind": "FVG", "tf": d["name"]})
    for z in find_obs(d["cs"], d["atr"], side):
        zs.append({"bottom": z["bottom"], "top": z["top"], "kind": "OB", "tf": d["name"]})
    return zs


def pick_zone(
    ds: List[Dict[str, Any]], side: str, price: float, atr15: float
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
        if long:
            return z["bottom"] <= price * 1.002 and dist(z) <= 2.0 * atr15
        return z["top"] >= price * 0.998 and dist(z) <= 2.0 * atr15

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
            cands.append((1, dist(z), z))
    if not cands:
        return None
    cands.sort(key=lambda x: (x[0], x[1]))
    return cands[0][2]


def collect_levels(D: Dict[str, Dict[str, Any]], htf_only: bool = False) -> List[float]:
    names = ("1h", "4h") if htf_only else ("15m", "1h", "4h")
    lv: List[float] = []
    for nm in names:
        d = D[nm]
        lv.extend(p for _, p in d["highs"])
        lv.extend(p for _, p in d["lows"])
    return sorted(set(lv))


def liquidity_map(d: Dict[str, Any], price: float) -> Dict[str, Any]:
    tol = 0.15 * d["atr"]
    above = [p for _, p in d["highs"] if p > price]
    below = [p for _, p in d["lows"] if p < price]
    out: Dict[str, Any] = {"bsl": None, "bsl_eq": False, "ssl": None, "ssl_eq": False}
    if above:
        b = min(above)
        out["bsl"] = b
        out["bsl_eq"] = sum(1 for _, p in d["highs"] if abs(p - b) <= tol) >= 2
    if below:
        s = max(below)
        out["ssl"] = s
        out["ssl_eq"] = sum(1 for _, p in d["lows"] if abs(p - s) <= tol) >= 2
    return out


def squeeze_info(d: Dict[str, Any], n: int = BREAKOUT_WINDOW) -> Dict[str, float]:
    cs: Candles = d["cs"]
    total = len(cs)
    hi, lo = max(cs.h[-n:]), min(cs.l[-n:])
    cur = hi - lo
    start = max(n, total - 200)
    ranges = [max(cs.h[i - n:i]) - min(cs.l[i - n:i]) for i in range(start, total + 1)]
    rank = sum(1 for x in ranges if x <= cur) / float(len(ranges))
    return {"hi": hi, "lo": lo, "range_atr": cur / d["atr"], "range_rank": rank}


def detect_breakout(d: Dict[str, Any], within: int = 3) -> Optional[Dict[str, Any]]:
    cs: Candles = d["cs"]
    at: List[float] = d["atr_list"]
    n = len(cs)
    w = BREAKOUT_WINDOW
    ranges: Dict[int, float] = {}
    for j in range(max(w, n - 1 - within - 200), n):
        ranges[j] = max(cs.h[j - w:j]) - min(cs.l[j - w:j])
    for k in range(n - 1, n - 1 - within, -1):
        if k - w < 1 or k not in ranges:
            break
        hi, lo = max(cs.h[k - w:k]), min(cs.l[k - w:k])
        a = at[k - 1]
        if a <= 0:
            continue
        hist = [v for j, v in ranges.items() if j <= k]
        rank = sum(1 for v in hist if v <= ranges[k]) / float(len(hist))
        if rank > BREAKOUT_MAX_RANK:
            continue
        vmean = sum(cs.v[k - w:k]) / float(w)
        if vmean <= 0 or cs.v[k] < BREAKOUT_MIN_VOL * vmean:
            continue
        body = cs.c[k] - cs.o[k]
        if cs.c[k] > hi and body >= MSS_MIN_BODY * a and cs.c[-1] > hi:
            return {"dir": "UP", "idx": k, "level": hi, "range_hi": hi, "range_lo": lo}
        if cs.c[k] < lo and -body >= MSS_MIN_BODY * a and cs.c[-1] < lo:
            return {"dir": "DOWN", "idx": k, "level": lo, "range_hi": hi, "range_lo": lo}
    return None


def classify_regime(D: Dict[str, Dict[str, Any]], price: float) -> Dict[str, Any]:
    d15 = D["15m"]
    atr_pct = d15["atr"] / price
    sq = squeeze_info(d15)
    bo = detect_breakout(d15)
    quiet = d15["atr_rank"] < MIN_ATR_RANK or sq["range_rank"] < QUIET_RANGE_RANK
    if atr_pct < MIN_ATR_PCT:
        name = "DEAD"
    elif atr_pct > MAX_ATR_PCT:
        name = "WILD"
    elif quiet:
        name = "QUIET"
    else:
        name = "NORMAL"
    return {"name": name, "breakout": bo, "squeeze": sq, "atr_pct": atr_pct}


def global_blockers(D: Dict[str, Dict[str, Any]], price: float, regime: Dict[str, Any]) -> List[str]:
    out: List[str] = []
    d15, d5 = D["15m"], D["5m"]
    if regime["name"] == "DEAD":
        out.append("نوسان بازار خیلی کم است (بازار مرده)")
    elif regime["name"] == "WILD":
        out.append("نوسان بازار بیش‌ازحد زیاد است")
    if d15["vol_ratio"] < MIN_VOL_RATIO and not regime["breakout"]:
        out.append("حجم معاملات ضعیف است")
    cs5, cs15 = d5["cs"], d15["cs"]
    if (cs5.h[-1] - cs5.l[-1]) > 4.0 * d5["atr"] or (cs15.h[-1] - cs15.l[-1]) > 4.0 * d15["atr"]:
        out.append("کندل اسپایک اخیر؛ صبر برای آرام‌شدن بازار")
    return out


def _ema(values: List[float], n: int) -> List[float]:
    if not values:
        return []
    k = 2.0 / (n + 1)
    out = [values[0]]
    for x in values[1:]:
        out.append(x * k + out[-1] * (1 - k))
    return out


def _rsi_last(closes: List[float], n: int = 14) -> float:
    if len(closes) <= n:
        return 50.0
    gains = losses = 0.0
    for i in range(1, n + 1):
        d = closes[i] - closes[i - 1]
        gains += max(d, 0.0)
        losses += max(-d, 0.0)
    ag, al = gains / n, losses / n
    for i in range(n + 1, len(closes)):
        d = closes[i] - closes[i - 1]
        ag = (ag * (n - 1) + max(d, 0.0)) / n
        al = (al * (n - 1) + max(-d, 0.0)) / n
    if al == 0:
        return 100.0 if ag > 0 else 50.0
    return 100.0 - 100.0 / (1.0 + ag / al)


def _macd_hist_pair(closes: List[float]) -> Tuple[float, float]:
    ef, es = _ema(closes, 12), _ema(closes, 26)
    line = [a - b for a, b in zip(ef, es)]
    sig = _ema(line, 9)
    hist = [a - b for a, b in zip(line, sig)]
    return hist[-1], hist[-2] if len(hist) > 1 else hist[-1]


def indicator_info(D: Dict[str, Dict[str, Any]], side: str) -> Dict[str, Any]:
    long = side == "LONG"
    c15 = D["15m"]["cs"].c
    c1 = D["1h"]["cs"].c
    e20 = _ema(c15, 20)[-1]
    e50 = _ema(c15, 50)[-1]
    rsi = _rsi_last(c15)
    h_now, h_prev = _macd_hist_pair(c15)
    e1_50 = _ema(c1, 50)[-1]
    checks = {
        "EMA15": (c15[-1] > e50 and e20 > e50) if long else (c15[-1] < e50 and e20 < e50),
        "RSI": (45 <= rsi <= 70) if long else (30 <= rsi <= 55),
        "MACD": (h_now > 0 and h_now >= h_prev) if long else (h_now < 0 and h_now <= h_prev),
        "EMA1H": (c1[-1] > e1_50) if long else (c1[-1] < e1_50),
    }
    passed = sum(1 for v in checks.values() if v)
    failed = [k for k, v in checks.items() if not v]
    return {
        "checks": checks, "passed": passed, "total": len(checks), "failed": failed,
        "ok": passed >= 3, "rsi": rsi, "ema20": e20, "ema50": e50,
    }


def fib_info(D: Dict[str, Dict[str, Any]], side: str, price: float) -> Dict[str, Any]:
    long = side == "LONG"
    out: Dict[str, Any] = {
        "valid": False, "retr": None, "zone": None, "targets": [],
        "overlap": False, "in_zone": False, "pts": 0,
    }
    d1, d15, d5 = D["1h"], D["15m"], D["5m"]
    if long:
        if not d1["highs"] or not d1["lows"]:
            return out
        bi, bp = d1["highs"][-1]
        prev = [p for p in d1["lows"] if p[0] < bi]
        after = [p for p in d1["lows"] if p[0] > bi]
        if not prev or not after:
            return out
        ap, cp = prev[-1][1], after[-1][1]
        diff = bp - ap
        if diff <= 0:
            return out
        retr = (bp - cp) / diff
        zone = (bp - 0.786 * diff, bp - 0.618 * diff)
        targets = [(k, cp + k * diff) for k in FIB_EXT_LEVELS if cp + k * diff > price]
    else:
        if not d1["lows"] or not d1["highs"]:
            return out
        bi, bp = d1["lows"][-1]
        prev = [p for p in d1["highs"] if p[0] < bi]
        after = [p for p in d1["highs"] if p[0] > bi]
        if not prev or not after:
            return out
        ap, cp = prev[-1][1], after[-1][1]
        diff = ap - bp
        if diff <= 0:
            return out
        retr = (cp - bp) / diff
        zone = (bp + 0.618 * diff, bp + 0.786 * diff)
        targets = [(k, cp - k * diff) for k in FIB_EXT_LEVELS if cp - k * diff < price]
    zlo, zhi = zone
    valid = 0.3 <= retr <= 0.9
    atr15 = d15["atr"]
    overlap = any(
        max(z["bottom"], zlo) < min(z["top"], zhi)
        for z in _zones_for(d15, side) + _zones_for(d5, side)
    )
    in_zone = (zlo - 0.25 * atr15) <= price <= (zhi + 0.25 * atr15)
    pts = (FIB_PTS_OVERLAP if overlap else FIB_PTS_ZONE) if (valid and in_zone) else 0
    out.update({
        "valid": valid, "retr": retr, "zone": zone, "targets": targets,
        "overlap": overlap, "in_zone": in_zone, "pts": pts,
        "impulse": (ap, bp, cp, diff),
    })
    return out


def fib_plan(D: Dict[str, Dict[str, Any]], side: str, price: float) -> Optional[Dict[str, Any]]:
    f = fib_info(D, side, price)
    if not f.get("impulse") or not f["valid"]:
        return None
    long = side == "LONG"
    a, b, _, diff = f["impulse"]
    atr15 = D["15m"]["atr"]
    zlo, zhi = f["zone"]
    if long:
        entry = b - 0.618 * diff
        deep = b - 0.786 * diff
        sl = deep - 0.25 * atr15
        cand = [b, a + 1.272 * diff]
    else:
        entry = b + 0.618 * diff
        deep = b + 0.786 * diff
        sl = deep + 0.25 * atr15
        cand = [b, a - 1.272 * diff]
    if (long and not sl < entry) or ((not long) and not sl > entry):
        return None
    risk_pct = abs(sl - entry) / entry * 100.0
    cost = 2.0 * FEE_PCT
    tps: List[Tuple[Optional[float], Optional[float]]] = []
    for t in cand:
        on_side = t > entry if long else t < entry
        if not on_side:
            tps.append((None, None))
            continue
        rr = (abs(t - entry) / entry * 100.0 - cost) / (risk_pct + cost)
        tps.append((t, rr) if rr >= TP_MIN_RR_NET else (None, None))
    margin = 0.25 * atr15
    if long:
        if price > zhi + margin:
            status = "منتظر پولبک به ۰.۶۱۸ (فاصله %.2f%%)" % ((price - entry) / entry * 100.0)
        elif price >= zlo - margin:
            status = "در ناحیه‌ی ۰.۶۱۸ تا ۰.۷۸۶: منتظر تأیید 5m"
        else:
            status = "پولبک عمیق‌تر از ۰.۷۸۶: طرح باطل"
    else:
        if price < zlo - margin:
            status = "منتظر پولبک به ۰.۶۱۸ (فاصله %.2f%%)" % ((entry - price) / entry * 100.0)
        elif price <= zhi + margin:
            status = "در ناحیه‌ی ۰.۶۱۸ تا ۰.۷۸۶: منتظر تأیید 5m"
        else:
            status = "پولبک عمیق‌تر از ۰.۷۸۶: طرح باطل"
    return {
        "entry": entry, "sl": sl, "stop_pct": risk_pct,
        "tp1": tps[0][0], "tp1_rr": tps[0][1], "tp2": tps[1][0], "tp2_rr": tps[1][1],
        "zone": (zlo, zhi), "status": status,
    }


def pick_targets(
    levels: List[float], entry: float, risk: float, long: bool, fee_pct: float
) -> List[Tuple[float, float]]:
    cost = 2.0 * fee_pct
    risk_pct = risk / entry * 100.0
    pool = sorted([p for p in levels if (p > entry if long else p < entry)], reverse=not long)
    out: List[Tuple[float, float]] = []
    last = 0.0
    for p in pool:
        dist = abs(p - entry) / entry * 100.0
        rr = (dist - cost) / (risk_pct + cost)
        min_gap = 0.5 * risk_pct if out else 0.0
        if rr < TP_MIN_RR_NET or rr > MAX_TP_RR or dist <= last or dist < last + min_gap:
            continue
        out.append((p, rr))
        last = dist
        if len(out) == 2:
            break
    return out


def _recent_momentum_signed(D: Dict[str, Dict[str, Any]]) -> float:
    d15 = D.get("15m")
    if not d15 or len(d15["cs"]) < 6:
        return 0.0
    cs = d15["cs"]
    a = max(d15["atr"], 1e-12)
    shift_pct = ((cs.c[-1] - cs.c[-4]) / max(cs.c[-4], 1e-12)) * 100.0
    body_sum = sum((cs.c[i] - cs.o[i]) / a for i in range(len(cs) - 4, len(cs)))
    return 0.6 * shift_pct * 3.0 + 0.4 * body_sum


def evaluate_side(side: str, D: Dict[str, Dict[str, Any]], price: float) -> Dict[str, Any]:
    long = side == "LONG"
    want, opp = ("UP", "DOWN") if long else ("DOWN", "UP")
    d4, d1, d15, d5 = D["4h"], D["1h"], D["15m"], D["5m"]
    atr15 = d15["atr"]
    notes: List[str] = []
    blockers: List[str] = []
    soft: List[str] = []
    parts: Dict[str, float] = {}

    s4 = 12 if d4["trend"] == want else 4 if d4["trend"] == "RANGE" else 0
    s1 = 13 if d1["trend"] == want else 5 if d1["trend"] == "RANGE" else 0
    parts["htf"] = s4 + s1
    aligned = (d4["trend"] == want) + (d1["trend"] == want)
    against = (d4["trend"] == opp) + (d1["trend"] == opp)
    if aligned == 0 or against > 0:
        blockers.append("روند 4H/1H با جهت سناریو هم‌راستا نیست")
    else:
        notes.append("روند 4H: %s | 1H: %s" % (TREND_FA[d4["trend"]], TREND_FA[d1["trend"]]))

    pairs = []
    sw15 = detect_sweep(d15, side, 12)
    sw5 = detect_sweep(d5, side, 24)
    if sw15:
        pairs.append((d15, sw15, 15))
    if sw5:
        pairs.append((d5, sw5, 8))
    chosen = None
    chosen_mss = None
    for d, sw, pts in pairs:
        m = detect_mss(d, side, sw)
        if m:
            chosen, chosen_mss = (d, sw, pts), (m, pts)
            break
    if chosen is None and pairs:
        chosen = pairs[0]
    sweep = chosen[1] if chosen else None
    parts["sweep"] = float(chosen[2]) if chosen else 0.0
    parts["mss"] = float(chosen_mss[1]) if chosen_mss else 0.0
    bos = None
    if not chosen_mss and aligned == 2:
        bos = detect_bos(d15, side, 6)
        if bos:
            parts["mss"] = 8.0
    if d15["struct"] == (-1 if long else 1):
        blockers.append("ساختار 15m خلاف جهت سناریو است")
    structure_ok = bool(sweep and chosen_mss) or bool(bos)
    if not structure_ok:
        soft.append("ستاپ ساختاری (Sweep+MSS یا BOS) تأیید نشده")

    fib = fib_info(D, side, price)
    ind = indicator_info(D, side)
    if INDICATOR_FILTER and not ind["ok"]:
        blockers.append("فیلتر اندیکاتور ناموفق")

    zone = pick_zone([d15, d5], side, price, atr15)
    if zone:
        inside = zone["bottom"] <= price <= zone["top"]
        mid = (zone["bottom"] + zone["top"]) / 2.0
        entry = price if inside else mid
        entry = min(entry, price) if long else max(entry, price)
        parts["zone"] = 15.0 if zone["kind"] == "OB+FVG" else 10.0 if zone["kind"] == "OB" else 9.0
    else:
        entry = price
        parts["zone"] = 3.0 if structure_ok else 0.0

    refs: List[float] = []
    if zone:
        refs.append(zone["bottom"] if long else zone["top"])
    if sweep:
        refs.append(sweep["extreme"])
    ref = (min(refs) if long else max(refs)) if refs else (entry - 1.5 * atr15 if long else entry + 1.5 * atr15)
    if (long and ref >= entry) or (not long and ref <= entry):
        ref = entry - 1.5 * atr15 if long else entry + 1.5 * atr15
    sl = ref - 0.25 * atr15 if long else ref + 0.25 * atr15
    risk = abs(entry - sl)
    min_risk = max(MIN_STOP_ATR * atr15, MIN_STOP_PCT / 100.0 * entry, 0.2 * d1["atr"])
    if risk < min_risk:
        risk = min_risk
        sl = entry - risk if long else entry + risk
    draft = {"entry": entry, "sl": sl, "stop_pct": risk / entry * 100.0}
    trade: Optional[Dict[str, Any]] = None
    if risk > MAX_STOP_ATR * atr15 or risk / entry * 100.0 > MAX_STOP_PCT:
        blockers.append("فاصله حد ضرر بیش از حد مجاز است (%.2f%%)" % (risk / entry * 100.0))
    else:
        levels = collect_levels(D)
        if FIB_CONFIRM and fib["valid"]:
            levels = levels + [p for _, p in fib["targets"]]
        targets = pick_targets(levels, entry, risk, long, FEE_PCT)
        risk_pct = risk / entry * 100.0
        cost = 2.0 * FEE_PCT
        total_stop = max(0.001, (risk_pct + cost) / 100.0)
        notional_mult = (RISK_PCT / 100.0) / total_stop
        lev = min(MAX_LEVERAGE, notional_mult)
        eff_risk = lev * total_stop * 100.0
        order_type = "LIMIT" if abs(entry - price) > 0.05 * atr15 else "MARKET"
        if not targets:
            blockers.append("تارگت معتبر با RR خالص مثبت پیدا نشد")
        else:
            tp1, rr1n = targets[0]
            tp2, rr2n = targets[1] if len(targets) > 1 else (None, None)
            trade = {
                "entry": entry, "sl": sl, "tp1": tp1, "tp2": tp2,
                "rr1": abs(tp1 - entry) / risk,
                "rr2": (abs(tp2 - entry) / risk) if tp2 is not None else None,
                "rr1n": rr1n, "rr2n": rr2n, "cost_pct": cost,
                "stop_pct": risk_pct, "order_type": order_type,
                "notional_x": lev, "eff_risk_pct": eff_risk, "capped": notional_mult > MAX_LEVERAGE,
                "tp2_ok": tp2 is not None,
            }
            if tp2 is None or (rr2n is not None and rr2n < MIN_RR2_NET):
                blockers.append("تارگت دوم یا RR خالص کافی نیست")
        htf = collect_levels(D, htf_only=True)
        obst = [p for p in htf if (p > entry if long else p < entry)]
        room_r = (abs((min(obst) if long else max(obst)) - entry) / risk) if obst else 99.0
        parts["room"] = 5.0 if room_r >= 2.0 else 3.0 if room_r >= 1.2 else 0.0
        if room_r < 1.0:
            blockers.append("مانع HTF نزدیک است")
    parts.setdefault("room", 0.0)
    parts["rr"] = (
        10.0 if (trade and (trade["rr2n"] or 0) >= 2.5)
        else 8.0 if (trade and (trade["rr2n"] or 0) >= 2.0)
        else 6.0 if (trade and (trade["rr2n"] or 0) >= 1.5)
        else 0.0
    )

    cs15: Candles = d15["cs"]
    n15 = len(cs15)
    sgn = 1.0 if long else -1.0
    mom = 0.0
    if any(sgn * (cs15.c[k] - cs15.o[k]) >= 0.8 * atr15 for k in range(max(0, n15 - 6), n15)):
        mom += 6
    if sum(sgn * (cs15.c[k] - cs15.o[k]) for k in range(max(0, n15 - 3), n15)) >= 0.3 * atr15:
        mom += 4
    if d5["struct"] == (1 if long else -1):
        mom += 5
    if FIB_CONFIRM:
        mom = min(mom, 10.0)
    parts["momentum"] = mom
    if not (d5["struct"] == (1 if long else -1) and mom >= 10):
        soft.append("تأیید ساختار 5m و مومنتوم کافی نیست")
    parts["fib"] = float(fib["pts"]) if FIB_CONFIRM else 0.0

    score = int(round(sum(parts.values())))
    if not structure_ok:
        score = min(score, STRUCT_CAP)

    gate = evaluate_sniper_gate(
        side=side,
        price=price,
        entry=entry,
        t4=d4["trend"],
        t1=d1["trend"],
        t15=d15["trend"],
        mom=_recent_momentum_signed(D),
        d5=d5,
        d15=d15,
        has_sweep=bool(sweep),
        has_mss=bool(chosen_mss),
        has_zone=bool(zone),
    )
    if not gate["passed"]:
        soft.append(gate["reason"])

    return {
        "side": side, "score": score, "parts": parts, "notes": notes,
        "blockers": blockers, "soft_blockers": soft, "trade": trade,
        "zone": zone, "sweep": sweep, "fib": fib, "ind": ind, "draft": draft,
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


def to_plain(text: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", text))


def send_telegram(text: str) -> bool:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat:
        print(text)
        return False
    url = "https://api.telegram.org/bot%s/sendMessage" % token
    ok = True
    for i in range(0, len(text), 3800):
        chunk = text[i:i + 3800]
        try:
            resp = http_json(url, body={"chat_id": chat, "text": chunk, "parse_mode": "HTML", "disable_web_page_preview": True})
            if not isinstance(resp, dict) or not resp.get("ok"):
                ok = False
        except ScanError:
            ok = False
    return ok


def analyze_symbol(symbol: str, min_score: float) -> Dict[str, Any]:
    C = {tf: fetch_klines(symbol, tf) for tf in ("4h", "1h", "15m", "5m")}
    price = fetch_price(symbol) or C["5m"].c[-1]
    D = {tf: build_tf(C[tf], tf) for tf in ("4h", "1h", "15m", "5m")}
    regime = classify_regime(D, price)
    gb = global_blockers(D, price, regime)
    scenarios = {s: evaluate_side(s, D, price) for s in ("LONG", "SHORT")}
    signal = None
    for s in sorted(scenarios.values(), key=lambda x: -x["score"]):
        if s["score"] >= min_score and not s["blockers"] and not s["soft_blockers"] and not gb and s["trade"]:
            signal = s
            break
    return {
        "symbol": symbol, "price": price, "D": D, "scenarios": scenarios,
        "global_blockers": gb, "signal": signal, "regime": regime,
        "liq": liquidity_map(D["15m"], price),
    }


def format_report(results: List[Dict[str, Any]], errors: List[Tuple[str, str]]) -> str:
    sigs = [r for r in results if r["signal"]]
    lines = [
        "📊 <b>گزارش اسکن</b> — %s" % local_now(),
        "سیگنال قطعی: %d از %d ارز" % (len(sigs), len(results)),
    ]
    for r in sigs:
        t = r["signal"]["trade"]
        lines.append(
            "• <b>%s</b> %s | امتیاز %d | ورود %s | SL %s | TP1 %s | TP2 %s"
            % (r["symbol"], r["signal"]["side"], r["signal"]["score"], fmt_price(t["entry"]),
               fmt_price(t["sl"]), fmt_price(t["tp1"]), fmt_price(t["tp2"]))
        )
    for sym, err in errors:
        lines.append("❗ %s: %s" % (html.escape(sym), html.escape(err[:120])))
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Crypto futures signal scanner")
    ap.add_argument("--symbols", default=os.getenv("SYMBOLS", DEFAULT_SYMBOLS))
    ap.add_argument("--min-score", type=float, default=MIN_SCORE)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    pairs = fetch_pairs()
    errors: List[Tuple[str, str]] = []
    if pairs:
        errors.extend((s, "در اسپات LBank نیست") for s in symbols if s.lower() not in pairs)
        symbols = [s for s in symbols if s.lower() in pairs]
    results: List[Dict[str, Any]] = []
    for sym in symbols:
        try:
            results.append(analyze_symbol(sym, args.min_score))
        except ScanError as e:
            errors.append((sym, str(e)))
    rep = format_report(results, errors)
    if args.dry_run:
        print(to_plain(rep))
    else:
        send_telegram(rep)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
