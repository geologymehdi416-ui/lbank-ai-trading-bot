#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
signal_scanner.py
-----------------
Analysis-only crypto futures signal scanner (NO order execution).
Sniper Fibonacci + ICT Liquidity/OB/FVG scanner on 5m/15m/1H/4H with 1-hour send pacing
and 5-pillar scoring (Technical, Fundamental/News, Opportunity, Whales, Risk).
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

log = logging.getLogger("signal_scanner")

LBANK_BASE = os.getenv("LBANK_BASE_URL", "https://api.lbkex.com").rstrip("/")
LBANK_HOSTS = list(
    dict.fromkeys(
        [
            LBANK_BASE,
            "https://api.lbkex.com",
            "https://api.lbank.info",
            "https://lbkperp.lbank.com",
        ]
    )
)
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

MIN_SEND_INTERVAL_SEC = _env_float("MIN_SEND_INTERVAL_SEC", 3600.0)
SEND_STATE_FILE = os.getenv("SEND_STATE_FILE", ".last_send_state.json")

ALLOW_DIRECT_TELEGRAM = os.getenv("TELEGRAM_SEND_FROM_SCANNER", "0").strip().lower() in (
    "1",
    "true",
    "yes",
)

MAX_ENTRY_DIST_PCT = _env_float("MAX_ENTRY_DIST_PCT", 2.5)
MAX_STOP_PCT = _env_float("MAX_STOP_PCT", 3.0)
MIN_STOP_PCT = _env_float("MIN_STOP_PCT", 0.30)
MIN_CANDLES = 80
MIN_AVG_VOL_15M = _env_float("MIN_AVG_VOL_15M", 0.0)
MIN_QUALITY_SCORE = _env_float("MIN_QUALITY_SCORE", 0.0)

FEE_PCT = _env_float("FEE_PCT", 0.06)
MIN_RR1_NET = _env_float("MIN_RR1_NET", 1.20)
MAX_TP_RR = _env_float("MAX_TP_RR", 12.0)
MSS_MAX_DELAY = 10
MSS_MIN_BODY = 0.65
ACTIVE_SWING_BARS = int(_env_float("ACTIVE_SWING_BARS", 120))
MAX_SETUPS_IN_REPORT = int(_env_float("MAX_SETUPS_IN_REPORT", 8))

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
TREND_ARROW = {"UP": "↑", "DOWN": "↓", "RANGE": "↔"}


def _finite(val: Any) -> bool:
    try:
        return math.isfinite(float(val))
    except (TypeError, ValueError):
        return False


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
    timeout: float = 10.0,
) -> Any:
    if params:
        url = url + "?" + urllib.parse.urlencode(params)
    data = None
    headers = {"User-Agent": "signal-scanner-fib-sniper/6.5", "Accept": "application/json"}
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


def _parse_candle_rows(rows_raw: Any, sec: int) -> Optional[Candles]:
    if not isinstance(rows_raw, list):
        return None
    parsed: Dict[int, Tuple[float, float, float, float, float, float]] = {}
    for r in rows_raw:
        if not isinstance(r, (list, tuple)) or len(r) < 6:
            continue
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
        return None
    return Candles(rows)


def fetch_klines(symbol: str, tf: str, size: int = 160) -> Candles:
    typ, sec = TF_MAP[tf]
    now = int(time.time())
    start = now - size * sec
    last_err = "no response"

    for host in LBANK_HOSTS:
        try:
            data = http_json(
                host + "/v2/kline.do",
                {"symbol": symbol.lower(), "size": size, "type": typ, "time": start},
                retries=2,
            )
            if isinstance(data, dict) and str(data.get("result", "")).lower() == "true":
                cs = _parse_candle_rows(data.get("data"), sec)
                if cs is not None:
                    return cs
                last_err = "too few candles"
            else:
                last_err = "bad /v2/kline.do response"
        except ScanError as e:
            last_err = str(e)

        try:
            contract = symbol.replace("_", "").lower()
            fdata = http_json(
                host + "/fapi/v1/klines",
                {"symbol": contract, "interval": tf, "limit": size},
                retries=2,
            )
            rows_raw = fdata.get("data") if isinstance(fdata, dict) else fdata
            cs = _parse_candle_rows(rows_raw, sec)
            if cs is not None:
                return cs
        except ScanError as e:
            last_err = str(e)

    raise ScanError("kline %s %s: %s" % (symbol, tf, last_err))


def fetch_price(symbol: str) -> Optional[float]:
    for host in LBANK_HOSTS:
        try:
            data = http_json(host + "/v2/ticker/24hr.do", {"symbol": symbol.lower()}, retries=2, timeout=6.0)
            items = data.get("data") if isinstance(data, dict) else None
            if isinstance(items, list) and items:
                tk = items[0].get("ticker", {})
                p = float(tk.get("latest"))
                if p > 0:
                    return p
        except (ScanError, TypeError, ValueError, AttributeError):
            pass

        try:
            contract = symbol.replace("_", "").lower()
            fdata = http_json(host + "/fapi/v1/ticker/price", {"symbol": contract}, retries=2, timeout=6.0)
            obj = fdata.get("data", fdata) if isinstance(fdata, dict) else fdata
            if isinstance(obj, list) and obj:
                obj = obj[0]
            if isinstance(obj, dict) and obj.get("price") is not None:
                p = float(obj["price"])
                if p > 0:
                    return p
        except (ScanError, TypeError, ValueError):
            pass
    return None


def fetch_pairs() -> Optional[set]:
    for host in LBANK_HOSTS:
        try:
            data = http_json(host + "/v2/currencyPairs.do", retries=2, timeout=6.0)
            items = data.get("data") if isinstance(data, dict) else data
            if isinstance(items, list):
                pairs = set()
                for x in items:
                    if isinstance(x, str) and x.strip():
                        xl = x.strip().lower()
                        pairs.add(xl)
                        pairs.add(xl.replace("_", ""))
                if "btc_usdt" in pairs or "btcusdt" in pairs:
                    return pairs
        except ScanError:
            continue
    return None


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
        "name": name,
        "cs": cs,
        "close": c[-1],
        "atr": cur_atr,
        "highs": highs,
        "lows": lows,
        "struct": st,
        "trend": trend,
        "atr_list": at,
    }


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
    d: Dict[str, Any], side: str, lookback: int = 24, pen_atr: float = 0.05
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
                    "idx": j,
                    "level": lvl,
                    "extreme": ext,
                    "age": n - 1 - j,
                    "tf": d["name"],
                    "pool_type": ("SSL" if long else "BSL") + ("+EQ" if is_eq else ""),
                }
    return None


def detect_displacement_mss(
    d: Dict[str, Any], side: str, sweep: Optional[Dict[str, Any]]
) -> Optional[Dict[str, Any]]:
    cs: Candles = d["cs"]
    a = d["atr"]
    start_idx = sweep["idx"] if sweep else max(2, len(cs) - 12)
    end = min(len(cs), start_idx + MSS_MAX_DELAY + 1)
    if side == "LONG":
        prior = [p for p in d["highs"] if p[0] < start_idx]
        if not prior:
            return None
        lvl = prior[-1][1]
        for k in range(start_idx, end):
            body = cs.c[k] - cs.o[k]
            if cs.c[k] > lvl and body >= MSS_MIN_BODY * a:
                return {"idx": k, "level": lvl, "tf": d["name"], "disp_atr": max(0.6, body / a)}
    else:
        prior = [p for p in d["lows"] if p[0] < start_idx]
        if not prior:
            return None
        lvl = prior[-1][1]
        for k in range(start_idx, end):
            body = cs.o[k] - cs.c[k]
            if cs.c[k] < lvl and body >= MSS_MIN_BODY * a:
                return {"idx": k, "level": lvl, "tf": d["name"], "disp_atr": max(0.6, body / a)}
    return None


def find_fvgs(cs: Candles, atr_v: float, side: str, lookback: int = 50) -> List[Dict[str, float]]:
    n = len(cs)
    out: List[Dict[str, float]] = []
    for i in range(max(2, n - lookback), n):
        if side == "LONG":
            lo, hi = cs.h[i - 2], cs.l[i]
            if hi > lo and (hi - lo) >= 0.12 * atr_v:
                later = min(cs.l[i + 1:]) if i + 1 < n else float("inf")
                if later > lo:
                    out.append({"bottom": lo, "top": hi})
        else:
            hi, lo = cs.l[i - 2], cs.h[i]
            if hi > lo and (hi - lo) >= 0.12 * atr_v:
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
            if move >= 0.70 * atr_v:
                out.append({"bottom": cs.l[i], "top": max(cs.o[i], cs.c[i])})
        elif side == "SHORT" and cs.c[i] > cs.o[i]:
            move = cs.l[i] - min(cs.l[i + 1:min(n, i + 5)])
            if move >= 0.70 * atr_v:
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

    micro_sw = detect_sweep(layer, side, lookback=16, pen_atr=prof["sweep_pen_atr"])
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
    utc_h = datetime.now(timezone.utc).hour
    if 0 <= utc_h < 7:
        return "سشن آسیا"
    if 7 <= utc_h < 12:
        return "سشن لندن"
    if 12 <= utc_h < 17:
        return "هم‌پوشانی لندن/نیویورک"
    return "سشن نیویورک"


def _recent_momentum(D: Dict[str, Dict[str, Any]]) -> float:
    score = 0.0
    for tf_name, weight in (("5m", 1.3), ("15m", 1.7)):
        d = D.get(tf_name)
        if not d:
            continue
        cs: Candles = d["cs"]
        a = max(d["atr"], 1e-12)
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


def _whale_flow_metrics(D: Dict[str, Dict[str, Any]], side: str) -> Tuple[float, str]:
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
        ratio = avg_rec / max(avg_base, 1e-12)
        ratios.append(ratio)

        for idx in range(len(cs.c) - 3, len(cs.c)):
            is_bull = cs.c[idx] > cs.o[idx]
            if (side == "LONG" and is_bull) or (side == "SHORT" and not is_bull):
                if cs.v[idx] >= 1.25 * avg_base:
                    aligned_hits += 1

    vol_ratio = sum(ratios) / len(ratios) if ratios else 1.0
    if vol_ratio >= 1.6 and aligned_hits >= 1:
        label = "ورود/فشار نهنگ قوی (%.1fx)" % vol_ratio
    elif vol_ratio >= 1.2:
        label = "جریان حجم فعال (%.1fx)" % vol_ratio
    else:
        label = "حجم عادی (%.1fx)" % vol_ratio
    return vol_ratio, label


def evaluate_five_pillars(
    symbol: str,
    D: Dict[str, Dict[str, Any]],
    price: float,
    prof: Dict[str, Any],
    side: str,
    sweep_obj: Optional[Dict[str, Any]],
    mss_obj: Optional[Dict[str, Any]],
    fib_tag: Optional[str],
    fib_confluent: bool,
    dist_pct: float,
    risk_pct: float,
    rr1: float,
) -> Dict[str, Any]:
    d4, d1, d15 = D["4h"], D["1h"], D["15m"]

    tech = 6.0
    if (side == "LONG" and d4["trend"] == "UP") or (side == "SHORT" and d4["trend"] == "DOWN"):
        tech += 3.5
    if (side == "LONG" and d1["trend"] == "UP") or (side == "SHORT" and d1["trend"] == "DOWN"):
        tech += 3.0
    if (side == "LONG" and d15["trend"] == "UP") or (side == "SHORT" and d15["trend"] == "DOWN"):
        tech += 2.0
    if sweep_obj:
        tech += 2.5
    if mss_obj:
        tech += 2.0
    if fib_confluent:
        tech += 2.0
    elif fib_tag:
        tech += 1.0
    tech = max(0.0, min(20.0, tech))

    fund = 17.0
    fund_notes: List[str] = []
    if symbol.upper() in FUNDAMENTAL_WATCH_SYMBOLS:
        fund -= 6.0
        fund_notes.append("ارز تحت پایش رویداد/توکنومیک")
    if NEWS_PAUSE:
        fund -= 7.0
        fund_notes.append("هشدار اخبار کلان فعال")
    fund = max(0.0, min(20.0, fund))
    fund_txt = " / ".join(fund_notes) if fund_notes else "پایدار"

    opp = 8.0
    if prof.get("avg_vol_15m", 0.0) > 0:
        opp += 4.0
    if abs(dist_pct) <= 1.0:
        opp += 5.0
    elif abs(dist_pct) <= MAX_ENTRY_DIST_PCT:
        opp += 2.5
    if d15["trend"] != "RANGE" or sweep_obj:
        opp += 3.0
    opp = max(0.0, min(20.0, opp))

    vol_ratio, whale_lbl = _whale_flow_metrics(D, side)
    if vol_ratio >= 1.8:
        whale = 19.0
    elif vol_ratio >= 1.4:
        whale = 16.0
    elif vol_ratio >= 1.1:
        whale = 13.0
    else:
        whale = 9.0

    risk_score = 6.0
    if rr1 >= 1.5:
        risk_score += 7.0
    elif rr1 >= 1.25:
        risk_score += 5.0
    elif rr1 >= MIN_RR1_NET:
        risk_score += 3.0
    if 0.45 <= risk_pct <= 2.40:
        risk_score += 7.0
    elif MIN_STOP_PCT <= risk_pct <= MAX_STOP_PCT:
        risk_score += 4.0
    risk_score = max(0.0, min(20.0, risk_score))

    total = int(round(tech + fund + opp + whale + risk_score))
    summary_fa = (
        "کل %d/100 (تکنیکال %.0f | فاندامنتال %.0f [%s] | فرصت %.0f | نهنگ %.0f [%s] | ریسک %.0f)"
        % (total, tech, fund, fund_txt, opp, whale, whale_lbl, risk_score)
    )
    return {
        "total_score": total,
        "tech": tech,
        "fund": fund,
        "opp": opp,
        "whale": whale,
        "risk": risk_score,
        "vol_ratio": vol_ratio,
        "summary_fa": summary_fa,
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
        cands.append(("هدف گام ۱", entry * (1.0 + max(0.75, 1.45 * risk_pct) / 100.0)))
        cands.append(("هدف گام ۲", entry * (1.0 + max(1.25, 2.30 * risk_pct) / 100.0)))
        cands.append(("هدف گام ۳", entry * (1.0 + max(1.90, 3.50 * risk_pct) / 100.0)))
    else:
        if leg["dir"] == "DOWN":
            cands.append(("کف موج (1.0)", B))
            cands.append(("فیبو 1.272", A - 1.272 * diff))
            cands.append(("فیبو 1.618", A - 1.618 * diff))
        for tf_name, lbl in (("15m", "SSL 15m"), ("1h", "SSL 1H"), ("4h", "SSL 4H")):
            for _, p in D[tf_name]["lows"]:
                if p < entry:
                    cands.append((lbl, p))
        cands.append(("هدف گام ۱", entry * (1.0 - max(0.75, 1.45 * risk_pct) / 100.0)))
        cands.append(("هدف گام ۲", entry * (1.0 - max(1.25, 2.30 * risk_pct) / 100.0)))
        cands.append(("هدف گام ۳", entry * (1.0 - max(1.90, 3.50 * risk_pct) / 100.0)))

    cands.sort(key=lambda x: abs(x[1] - entry))
    min_step_pct = max(0.30, 0.45 * risk_pct)
    selected: List[Tuple[str, float, float]] = []
    last_dist = 0.0
    used_labels = set()

    for lbl, lvl in cands:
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


def _overview_bias(D: Dict[str, Dict[str, Any]], price: float) -> Tuple[str, str, int]:
    score = 0
    for tf, w in (("4h", 2), ("1h", 2), ("15m", 1)):
        t = D[tf]["trend"]
        score += w if t == "UP" else -w if t == "DOWN" else 0
    pd_ = premium_discount(D, price)
    if pd_:
        score += 1 if pd_["pos"] < 50 else -1 if pd_["pos"] > 50 else 0
    bias = "لانگ" if score > 0 else "شورت" if score < 0 else "خنثی"
    strength = "قوی" if abs(score) >= 3 else "ضعیف" if abs(score) >= 1 else "خنثی"
    return bias, strength, score


def _candidate_side(
    D: Dict[str, Dict[str, Any]],
    pd_: Optional[Dict[str, Any]],
    price: float = 0.0,
) -> Optional[str]:
    d4, d1, d15 = D["4h"], D["1h"], D["15m"]
    mom = _recent_momentum(D)

    if abs(mom) >= 1.8:
        return "LONG" if mom > 0 else "SHORT"

    bull = (
        (3.0 if d4["trend"] == "UP" else -3.0 if d4["trend"] == "DOWN" else 0.0)
        + (2.5 if d1["trend"] == "UP" else -2.5 if d1["trend"] == "DOWN" else 0.0)
        + (2.0 if d15["trend"] == "UP" else -2.0 if d15["trend"] == "DOWN" else 0.0)
        + (1.2 * max(-3.0, min(3.0, mom)))
    )
    if pd_:
        bull += 0.8 if pd_["pos"] <= 50 else -0.8

    if bull >= 0.5:
        return "LONG"
    if bull <= -0.5:
        return "SHORT"
    return "LONG" if mom >= 0 else "SHORT"


def _build_analysis_note(
    D: Dict[str, Dict[str, Any]],
    side: str,
    price: float,
    entry: float,
    sl: float,
    tp1: float,
    model_tag: str,
    sweep_obj: Optional[Dict[str, Any]],
    mss_obj: Optional[Dict[str, Any]],
    pd_: Optional[Dict[str, Any]],
    fib_tag: Optional[str],
    fib_confluent: bool,
    ltf_tag: Optional[str],
    tp1_lbl: str,
) -> str:
    d4, d1, d15 = D["4h"], D["1h"], D["15m"]
    dir_fa = "لانگ (خرید)" if side == "LONG" else "شورت (فروش)"
    htf_counter = (
        (side == "LONG" and d4["trend"] == "DOWN" and d1["trend"] == "DOWN")
        or (side == "SHORT" and d4["trend"] == "UP" and d1["trend"] == "UP")
    )
    mode_fa = "اصلاحی / خلاف 4H&1H" if htf_counter else "هم‌راستا/پشتیبانی‌شده"
    trend_summary = "4H %s / 1H %s / 15m %s" % (
        TREND_FA[d4["trend"]],
        TREND_FA[d1["trend"]],
        TREND_FA[d15["trend"]],
    )
    zone_txt = " (%s)" % pd_["zone"] if pd_ else ""

    if sweep_obj and mss_obj:
        trig_txt = "سوئیپ %s (%s) + MSS و حرکت پرقدرت" % (sweep_obj["pool_type"], sweep_obj["tf"])
    elif sweep_obj:
        trig_txt = "سوئیپ %s (%s) و واکنش به سطح" % (sweep_obj["pool_type"], sweep_obj["tf"])
    elif mss_obj:
        trig_txt = "شکست ساختار (MSS) در %s" % mss_obj["tf"]
    else:
        trig_txt = "حرکت ساختاری و مومنتوم 5m/15m"

    if fib_tag:
        fib_txt = "همگرایی نقطه‌زن %s" % fib_tag if fib_confluent else "تراز %s" % fib_tag
    else:
        fib_txt = "ساختار و مومنتوم"

    diff_pct = (entry - price) / price * 100.0 if price > 0 else 0.0
    if abs(diff_pct) <= 0.15:
        action_txt = "قیمت روی محدوده ورود (%s) است؛ با کندل تایید وارد شوید." % fmt_price(entry)
    elif side == "SHORT" and diff_pct > 0:
        action_txt = "ورود شورت روی %s (%+.2f%% بالاتر) در محدوده عرضه/اصلاح چیده شده." % (
            fmt_price(entry), diff_pct
        )
    elif side == "LONG" and diff_pct < 0:
        action_txt = "ورود لانگ روی %s (%.2f%% پایین‌تر) در محدوده تقاضا/اصلاح چیده شده." % (
            fmt_price(entry), abs(diff_pct)
        )
    else:
        action_txt = "ورود روی %s تنظیم شده؛ وضعیت کندل 5m/15m بررسی شود." % fmt_price(entry)

    ltf_txt = " | پالایش: %s" % ltf_tag if ltf_tag else ""
    return (
        "%s [%s] | روند: %s%s | محرک: %s | فیبو: %s (%s)%s. %s تارگت ۱: %s (%s) | ابطال: تثبیت فراتر از SL (%s)."
        % (
            dir_fa,
            mode_fa,
            trend_summary,
            zone_txt,
            trig_txt,
            fib_txt,
            model_tag,
            ltf_txt,
            action_txt,
            fmt_price(tp1),
            tp1_lbl,
            fmt_price(sl),
        )
    )


def build_balanced_plan(
    D: Dict[str, Dict[str, Any]],
    price: float,
    prof: Dict[str, Any],
    symbol: str = "",
) -> Optional[Dict[str, Any]]:
    if MIN_AVG_VOL_15M > 0 and prof.get("avg_vol_15m", 0.0) < MIN_AVG_VOL_15M:
        return None
    if not _finite(price) or price <= 0:
        return None

    d15, d1, d4 = D["15m"], D["1h"], D["4h"]
    atr15 = d15["atr"]
    mom = _recent_momentum(D)
    leg = active_chart_leg(d1, 120) or active_chart_leg(d4, 120) or active_chart_leg(d15, 80)
    if not leg:
        hi_v = max(d15["cs"].h[-20:])
        lo_v = min(d15["cs"].l[-20:])
        diff = max(hi_v - lo_v, atr15)
        leg = {"dir": "UP" if price >= (hi_v + lo_v) / 2 else "DOWN", "A": lo_v, "B": hi_v, "diff": diff, "tf": "15m"}

    pd_ = premium_discount(D, price)
    side = _candidate_side(D, pd_, price)
    if not side:
        side = "LONG" if mom >= 0 else "SHORT"

    if side == "SHORT" and mom >= 2.5:
        return None
    if side == "LONG" and mom <= -2.5:
        return None

    pen = prof["sweep_pen_atr"]
    buf_atr = prof["sl_buf_atr"]
    sweep_obj = detect_sweep(d15, side, 24, pen) or detect_sweep(D["5m"], side, 24, pen)
    mss_obj = detect_displacement_mss(d15, side, sweep_obj) or detect_displacement_mss(
        D["5m"], side, sweep_obj
    )

    zone = pick_ict_zone([d15, D["5m"]], side, price)
    fib_pick = _fib_sniper_entry(D, side, price, zone)
    fib_tag: Optional[str] = None
    fib_confluent = False

    if side == "SHORT":
        entry = price
        sl = max(entry * (1.0 + max(MIN_STOP_PCT, 0.85) / 100.0), entry + max(0.85 * atr15, buf_atr * atr15))
        if zone:
            prox_edge = zone["bottom"] + 0.25 * (zone["top"] - zone["bottom"])
            z_mid = (zone["bottom"] + zone["top"]) / 2.0
            chosen_z = prox_edge if abs(prox_edge - price) < abs(z_mid - price) else z_mid
            if chosen_z >= price * 0.999 and abs(chosen_z - price) / price * 100.0 <= MAX_ENTRY_DIST_PCT:
                w_zone = 0.25 if mom <= -1.2 else 0.50
                entry = (1.0 - w_zone) * entry + w_zone * chosen_z
            sl = max(sl, zone["top"] + buf_atr * atr15)
            model_tag = "ICT %s + فیبو" % zone["kind"]
        else:
            model_tag = "نقطه‌زن فیبو"
        if fib_pick:
            fib_lvl, fib_lbl, fib_confluent = fib_pick
            fib_tag = fib_lbl
            w_fib = 0.65 if fib_confluent else 0.40
            entry = (1.0 - w_fib) * entry + w_fib * fib_lvl
            if fib_confluent:
                model_tag = "همگرایی %s + %s" % (fib_lbl, zone["kind"] if zone else "ساختار")
        if sweep_obj and sweep_obj["extreme"] > entry:
            sl = max(sl, sweep_obj["extreme"] + 0.25 * atr15)
        max_sl = entry * (1.0 + MAX_STOP_PCT / 100.0)
        if sl > max_sl:
            sl = max_sl
        if price >= sl:
            sl = entry * (1.0 + max(MIN_STOP_PCT, 0.7) / 100.0)
    else:
        entry = price
        sl = min(entry * (1.0 - max(MIN_STOP_PCT, 0.85) / 100.0), entry - max(0.85 * atr15, buf_atr * atr15))
        if zone:
            prox_edge = zone["top"] - 0.25 * (zone["top"] - zone["bottom"])
            z_mid = (zone["bottom"] + zone["top"]) / 2.0
            chosen_z = prox_edge if abs(prox_edge - price) < abs(z_mid - price) else z_mid
            if chosen_z <= price * 1.001 and abs(chosen_z - price) / price * 100.0 <= MAX_ENTRY_DIST_PCT:
                w_zone = 0.25 if mom >= 1.2 else 0.50
                entry = (1.0 - w_zone) * entry + w_zone * chosen_z
            sl = min(sl, zone["bottom"] - buf_atr * atr15)
            model_tag = "ICT %s + فیبو" % zone["kind"]
        else:
            model_tag = "نقطه‌زن فیبو"
        if fib_pick:
            fib_lvl, fib_lbl, fib_confluent = fib_pick
            fib_tag = fib_lbl
            w_fib = 0.65 if fib_confluent else 0.40
            entry = (1.0 - w_fib) * entry + w_fib * fib_lvl
            if fib_confluent:
                model_tag = "همگرایی %s + %s" % (fib_lbl, zone["kind"] if zone else "ساختار")
        if sweep_obj and sweep_obj["extreme"] < entry:
            sl = min(sl, sweep_obj["extreme"] - 0.25 * atr15)
        min_sl = entry * (1.0 - MAX_STOP_PCT / 100.0)
        if sl < min_sl:
            sl = min_sl
        if price <= sl:
            sl = entry * (1.0 - max(MIN_STOP_PCT, 0.7) / 100.0)

    entry, sl, ltf_tag = ltf_refine_entry(D, side, entry, sl, price, prof)
    if ltf_tag:
        model_tag = "%s | %s" % (model_tag, ltf_tag)

    dist_pct = (entry - price) / price * 100.0
    if abs(dist_pct) > MAX_ENTRY_DIST_PCT:
        entry = price
        dist_pct = 0.0

    risk_pct = max(MIN_STOP_PCT, min(MAX_STOP_PCT, abs(sl - entry) / entry * 100.0))
    if side == "SHORT":
        sl = entry * (1.0 + risk_pct / 100.0)
    else:
        sl = entry * (1.0 - risk_pct / 100.0)

    targets = _build_targets(D, side, entry, sl, leg)
    if not targets:
        if side == "LONG":
            t1 = entry * (1.0 + max(0.85, 1.55 * risk_pct) / 100.0)
            t2 = entry * (1.0 + max(1.40, 2.45 * risk_pct) / 100.0)
            t3 = entry * (1.0 + max(2.10, 3.65 * risk_pct) / 100.0)
        else:
            t1 = entry * (1.0 - max(0.85, 1.55 * risk_pct) / 100.0)
            t2 = entry * (1.0 - max(1.40, 2.45 * risk_pct) / 100.0)
            t3 = entry * (1.0 - max(2.10, 3.65 * risk_pct) / 100.0)
        cost = 2.0 * FEE_PCT
        targets = [
            ("هدف گام ۱", t1, (abs(t1 - entry) / entry * 100.0 - cost) / (risk_pct + cost)),
            ("هدف گام ۲", t2, (abs(t2 - entry) / entry * 100.0 - cost) / (risk_pct + cost)),
            ("هدف گام ۳", t3, (abs(t3 - entry) / entry * 100.0 - cost) / (risk_pct + cost)),
        ]

    tp1_lbl, tp1, rr1 = targets[0]
    tp2_lbl, tp2, rr2 = targets[1] if len(targets) > 1 else ("", None, None)
    tp3_lbl, tp3, rr3 = targets[2] if len(targets) > 2 else ("", None, None)

    pillars = evaluate_five_pillars(
        symbol, D, price, prof, side, sweep_obj, mss_obj, fib_tag, fib_confluent, dist_pct, risk_pct, rr1
    )

    confluence = bool(sweep_obj and mss_obj)
    if abs(dist_pct) <= 0.15:
        status = "ورود در محدوده؛ با کندل تایید در جهت معامله بررسی شود"
    elif side == "SHORT":
        status = "منتظر رسیدن قیمت به محدوده شورت (%+.2f%%)" % dist_pct
    else:
        status = "منتظر رسیدن قیمت به محدوده لانگ (%+.2f%%)" % dist_pct

    analysis_fa = _build_analysis_note(
        D,
        side,
        price,
        entry,
        sl,
        tp1,
        model_tag,
        sweep_obj,
        mss_obj,
        pd_,
        fib_tag,
        fib_confluent,
        ltf_tag,
        tp1_lbl,
    )
    quality_score = (
        (4 if confluence else 2 if sweep_obj else 1) * 100
        + pillars["total_score"] * 2
        + (25 if fib_confluent else 12 if fib_tag else 0)
        + (20 if ltf_tag else 0)
        + int(round(rr1 * 10))
    )

    if MIN_QUALITY_SCORE > 0 and quality_score < MIN_QUALITY_SCORE:
        return None

    return {
        "side": side,
        "entry": entry,
        "model_tag": model_tag,
        "sl": sl,
        "risk_pct": risk_pct,
        "tp1": tp1,
        "tp1_lbl": tp1_lbl,
        "rr1": rr1,
        "tp2": tp2,
        "tp2_lbl": tp2_lbl,
        "rr2": rr2,
        "tp3": tp3,
        "tp3_lbl": tp3_lbl,
        "rr3": rr3,
        "dist_pct": dist_pct,
        "status": status,
        "analysis_fa": analysis_fa,
        "confluence": confluence,
        "sweep": sweep_obj,
        "mss": mss_obj,
        "pillars": pillars,
        "quality_score": quality_score,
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
    if force or os.getenv("FORCE_SEND", "").strip() in ("1", "true", "yes"):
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
        lines.append("❗ %s: %s" % (html.escape(sym), html.escape(err[:120])))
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
        print(text)
        return False
    ok = True
    url = "https://api.telegram.org/bot%s/sendMessage" % token
    for chunk in split_message(text):
        sent_chunk = False
        for mode in ("HTML", None):
            body: Dict[str, Any] = {
                "chat_id": chat,
                "text": chunk if mode == "HTML" else to_plain(chunk),
                "disable_web_page_preview": True,
            }
            if mode:
                body["parse_mode"] = mode
            try:
                resp = http_json(url, body=body, retries=4, timeout=30.0)
                if isinstance(resp, dict) and resp.get("ok"):
                    sent_chunk = True
                    break
            except ScanError as e:
                log.warning("telegram send error (mode=%s): %s", mode, e)
        if not sent_chunk:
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
        return 2

    results: List[Dict[str, Any]] = []
    errors: List[Tuple[str, str]] = []
    pairs = fetch_pairs()
    if pairs:
        matched = [x for x in symbols if x.lower() in pairs or x.lower().replace("_", "") in pairs]
        if matched:
            symbols = matched

    for sym in symbols:
        try:
            results.append(analyze_symbol(sym))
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
            log.info("skipping telegram send; %.0fs remaining until next 1h slot", rem_sec)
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

    rep = format_report(results, errors)
    send(rep)
    write_report_file(outbox)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
