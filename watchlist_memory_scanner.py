#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
watchlist_memory_scanner.py  (v5.3 - full v11.1 shim + spot fallback + memory preservation)

Analysis-only stateful watchlist scanner (NO order execution).
"""

from __future__ import annotations

import argparse
import html
import json
import logging
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

import signal_scanner as _ss
from signal_scanner import (
    FEE_PCT,
    MAX_ENTRY_DIST_PCT,
    MAX_STOP_PCT,
    MIN_STOP_PCT,
    Candles,
    detect_displacement_mss,
    detect_sweep,
    fetch_klines,
    fetch_price,
    fmt_price,
    local_now,
    normalize_symbol,
    send_telegram,
)

try:
    from signal_scanner import split_message as _scanner_split_message
except ImportError:
    _scanner_split_message = None

from sniper_filter import evaluate_sniper_gate, is_finite

log = logging.getLogger("watchlist_memory_scanner")

TREND_FA = {
    "BULLISH": "صعودی",
    "UP": "صعودی",
    "BEARISH": "نزولی",
    "DOWN": "نزولی",
    "NEUTRAL": "خنثی",
    "RANGE": "رنج",
    "UNKNOWN": "نامشخص",
}

DEFAULT_MEMORY_FILE = os.getenv("WATCHLIST_MEMORY_FILE", "watchlist_memory.json")
DEFAULT_WATCHLIST = os.getenv(
    "WATCHLIST_SYMBOLS",
    "BTC_USDT,ETH_USDT,SOL_USDT,LTC_USDT,AGT_USDT,HYPE_USDT,XAUT_USDT,PAXG_USDT,ZEC_USDT",
)
LBANK_FUTURES_BASE = os.getenv("LBANK_FUTURES_BASE_URL", "https://fapi.lbkex.com").rstrip("/")
MIN_NET_RR = float(os.getenv("MIN_NET_RR", "1.60"))
MAX_TP_RR = float(os.getenv("MAX_TP_RR", "12.0"))
MAX_SNIPER_ENTRY_DIST_PCT = float(os.getenv("MAX_SNIPER_ENTRY_DIST_PCT", "1.20"))
LIT_MIN_PEN_ATR = float(os.getenv("LIT_MIN_PEN_ATR", "0.20"))
MIN_CHANGE_PCT = float(os.getenv("MIN_CHANGE_PCT", "0.15"))
JOURNAL_EXPIRE_HOURS = float(os.getenv("JOURNAL_EXPIRE_HOURS", "12"))
JOURNAL_MAX_OPEN_HOURS = float(os.getenv("JOURNAL_MAX_OPEN_HOURS", "72"))
JOURNAL_KEEP = int(os.getenv("JOURNAL_KEEP", "300"))

FUTURES_TF_MAP = {
    "5m": ("5m", 300),
    "15m": ("15m", 900),
    "1h": ("1h", 3600),
    "4h": ("4h", 14400),
}

SIDE_FA = {"LONG": "لانگ", "SHORT": "شورت"}


# ============================================================
# v11.1 COMPATIBILITY SHIMS
# ============================================================

def calculate_atr(candles: Candles, period: int = 14) -> float:
    if not candles or len(candles) == 0:
        return 0.0
    vals = _ss.atr(candles.h, candles.l, candles.c, n=period)
    return float(vals[-1]) if vals else 0.0


def build_tf(cs: Candles, name: str) -> Dict[str, Any]:
    d = _ss.build_tf(cs, name)
    swings: List[Dict[str, Any]] = []
    for idx, px in d.get("highs", []):
        swings.append({"index": idx, "price": px, "type": "high"})
    for idx, px in d.get("lows", []):
        swings.append({"index": idx, "price": px, "type": "low"})
    swings.sort(key=lambda x: x["index"])
    d["struct"] = {"dir": d.get("struct", 0), "swings": swings}
    return d


def coin_volatility_profile(symbol: str, d: Any) -> Dict[str, Any]:
    if isinstance(d, dict) and "15m" in d:
        price = float(d["15m"].get("close") or 0.0)
        return _ss.coin_volatility_profile(d, price)
    if isinstance(d, dict) and "cs" in d:
        cs = d["cs"]
        price = float(d.get("close") or (cs.c[-1] if len(cs) else 0.0))
        atr_v = float(d.get("atr") or calculate_atr(cs))
        atr_pct = (atr_v / price * 100.0) if price > 0 else 0.0
        high_vol = atr_pct >= 0.85
        return {
            "atr15_pct": atr_pct,
            "avg_vol_15m": 0.0,
            "high_vol": high_vol,
            "sweep_pen_atr": 0.08 if high_vol else 0.05,
            "sl_buf_atr": 0.45 if high_vol else 0.35,
        }
    return {
        "atr15_pct": 0.0,
        "avg_vol_15m": 0.0,
        "high_vol": False,
        "sweep_pen_atr": 0.05,
        "sl_buf_atr": 0.35,
    }


def premium_discount(d: Any) -> Dict[str, Any]:
    if isinstance(d, dict) and "15m" in d and "4h" in d:
        price = float(d["15m"].get("close") or 0.0)
        res = _ss.premium_discount(d, price) or {}
        return {
            "zone": res.get("zone", "unknown"),
            "range_low": None,
            "range_high": None,
            "pos": res.get("pos"),
        }
    cs = d.get("cs") if isinstance(d, dict) else None
    if not cs or len(cs) < 20:
        return {"zone": "unknown", "range_low": None, "range_high": None}
    win = min(60, len(cs))
    lo, hi = min(cs.l[-win:]), max(cs.h[-win:])
    cur = cs.c[-1]
    zone = "discount" if cur < (lo + hi) / 2 else "premium"
    return {"zone": zone, "range_low": lo, "range_high": hi}


def pick_ict_zone(
    d: Dict[str, Any],
    side: str,
    price: Optional[float] = None,
    mss: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    px = float(price or d.get("close") or 0.0)
    z = _ss.pick_ict_zone([d], side, px)
    if not z:
        return None
    return {"low": z["bottom"], "high": z["top"], "kind": z["kind"], "tf": z["tf"]}


def write_report_file(report: str, path: Optional[str] = None) -> None:
    if path:
        os.environ["REPORT_FILE"] = path
    _ss.write_report_file([report])


def analyze_symbol(symbol: str, drop_stats: Optional[Dict[str, int]] = None) -> Dict[str, Any]:
    try:
        res = _ss.analyze_symbol(symbol)
        if isinstance(res, dict):
            return res
    except Exception as exc:
        log.debug("v11.1 analyze_symbol fallback for %s: %s", symbol, exc)
    return {}


# ============================================================
# CORE SCANNER HELPERS
# ============================================================

def _trend_code(frame: Optional[Dict[str, Any]]) -> str:
    if not isinstance(frame, dict):
        return "UNKNOWN"
    raw = frame.get("trend")
    if isinstance(raw, dict):
        val = str(raw.get("trend", "UNKNOWN")).upper()
    else:
        val = str(raw or "UNKNOWN").upper()
    if val in ("BULLISH", "LONG"):
        return "UP"
    if val in ("BEARISH", "SHORT"):
        return "DOWN"
    return val


def _swing_points(frame: Optional[Dict[str, Any]], kind: str) -> List[Tuple[int, float]]:
    if not isinstance(frame, dict):
        return []
    struct = frame.get("struct") or {}
    swings = struct.get("swings") or []
    pts: List[Tuple[int, float]] = []
    for item in swings:
        if isinstance(item, dict) and item.get("type") == kind:
            try:
                pts.append((int(item["index"]), float(item["price"])))
            except (KeyError, TypeError, ValueError):
                continue
    return pts


def _zone_bounds(zone: Optional[Dict[str, Any]]) -> Optional[Tuple[float, float]]:
    if not isinstance(zone, dict):
        return None
    low = zone.get("low", zone.get("bottom"))
    high = zone.get("high", zone.get("top"))
    if low is None or high is None or not (is_finite(low) and is_finite(high)):
        return None
    lo, hi = float(low), float(high)
    if hi <= lo:
        return None
    return lo, hi


def _pd_summary(frame: Optional[Dict[str, Any]], price: float) -> Optional[Dict[str, Any]]:
    if not isinstance(frame, dict):
        return None
    pd = premium_discount(frame)
    low = pd.get("range_low")
    high = pd.get("range_high")
    if low is None or high is None or not (is_finite(low) and is_finite(high)):
        pos = pd.get("pos")
        if pos is not None and is_finite(pos):
            return {"zone": str(pd.get("zone", "")), "pos": float(pos)}
        return None
    rng = float(high) - float(low)
    if rng <= 0:
        return None
    pos = max(0.0, min(100.0, (price - float(low)) / rng * 100.0))
    return {"zone": str(pd.get("zone", "")), "pos": pos}


def split_message(text: str, limit: int = 3800) -> List[str]:
    if callable(_scanner_split_message):
        return _scanner_split_message(text, limit=limit)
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
            cur = f"{cur}\n{line}" if cur else line
    if cur:
        chunks.append(cur)
    return chunks


def to_plain(text: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", text))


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
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(memory, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, path)


def fetch_futures_klines(symbol: str, tf: str, size: int = 200) -> Optional[Candles]:
    interval, sec = FUTURES_TF_MAP[tf]
    contract = symbol.replace("_", "").lower()
    urls = [
        f"{LBANK_FUTURES_BASE}/fapi/v1/klines?symbol={urllib.parse.quote(contract)}&interval={interval}&limit={size}",
        f"{LBANK_FUTURES_BASE}/fapi/v1/kline?symbol={urllib.parse.quote(contract)}&type={interval}&size={size}",
    ]
    for url in urls:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "watchlist-trader/5.3"})
            with urllib.request.urlopen(req, timeout=10.0) as resp:
                payload = json.loads(resp.read().decode("utf-8", "replace"))
            rows_raw = payload.get("data") if isinstance(payload, dict) else payload
            if not isinstance(rows_raw, list) or not rows_raw:
                continue
            parsed: Dict[int, tuple] = {}
            for r in rows_raw:
                if not isinstance(r, (list, tuple)) or len(r) < 6:
                    continue
                ts = int(float(r[0]))
                if ts > 10**11:
                    ts //= 1000
                o, h, l, c, v = (float(x) for x in r[1:6])
                if min(o, h, l, c) <= 0 or h < l or v < 0:
                    continue
                parsed[ts] = (ts, o, h, l, c, v)
            rows = [parsed[k] for k in sorted(parsed)]
            if rows and rows[-1][0] + sec > time.time():
                rows.pop()
            if len(rows) >= 80:
                return Candles(rows)
        except Exception as exc:
            log.debug("futures kline failed %s %s (%s): %s", symbol, tf, url, exc)
            continue
    return None


def _fallback_from_base_scanner(symbol: str) -> Dict[str, Any]:
    candles_map: Dict[str, Candles] = {}
    for tf in ("4h", "1h", "15m", "5m"):
        try:
            candles_map[tf] = fetch_klines(symbol, tf, size=180)
        except Exception as exc:
            log.debug("spot fallback kline failed %s %s: %s", symbol, tf, exc)

    if len(candles_map) >= 3:
        D = {tf: build_tf(cs, tf) for tf, cs in candles_map.items()}
        price = fetch_price(symbol) or float(D.get("5m", D["15m"])["close"])
        ref = D.get("15m") or next(iter(D.values()))
        prof = coin_volatility_profile(symbol, ref)
        return {
            "symbol": symbol,
            "price": price,
            "D": D,
            "plan": None,
            "prof": prof,
            "source": "اسپات LBank (fallback)",
        }

    base = analyze_symbol(symbol) or {}
    price = float(base.get("price") or 0.0)
    plan = base.get("plan") if isinstance(base.get("plan"), dict) else (base if base.get("side") else None)
    return {
        "symbol": symbol,
        "price": price,
        "D": base.get("D") or {},
        "plan": plan,
        "prof": base.get("prof") or base.get("volatility") or {},
        "source": "اسکنر پایه v11.1 (LBank)",
    }


def _analyze_with_futures_preference(symbol: str) -> Dict[str, Any]:
    f_candles: Dict[str, Optional[Candles]] = {
        tf: fetch_futures_klines(symbol, tf) for tf in ("4h", "1h", "15m", "5m")
    }
    if not all(f_candles.values()):
        log.debug("futures candles incomplete for %s; falling back to spot", symbol)
        return _fallback_from_base_scanner(symbol)

    D = {tf: build_tf(f_candles[tf], tf) for tf in ("4h", "1h", "15m", "5m") if f_candles[tf]}
    price = float(D["5m"]["close"])
    close_15m = float(D["15m"]["close"])

    if not is_finite(price) or price <= 0 or abs(price - close_15m) / max(close_15m, 1e-12) > 0.03:
        return _fallback_from_base_scanner(symbol)

    prof = coin_volatility_profile(symbol, D["15m"])
    return {
        "symbol": symbol,
        "price": price,
        "D": D,
        "plan": None,
        "prof": prof,
        "source": "فیوچرز LBank",
    }


def _ema_slope_bias(closes: List[float], fast: int = 12, slow: int = 34) -> float:
    if len(closes) < slow + 3:
        return 0.0

    def ema(vals: List[float], period: int) -> List[float]:
        k = 2.0 / (period + 1.0)
        out = [vals[0]]
        for x in vals[1:]:
            out.append(x * k + out[-1] * (1.0 - k))
        return out

    e_fast = ema(closes, fast)
    e_slow = ema(closes, slow)
    spread_now = (e_fast[-1] - e_slow[-1]) / max(closes[-1], 1e-12) * 100.0
    spread_prev = (e_fast[-4] - e_slow[-4]) / max(closes[-4], 1e-12) * 100.0
    slope = spread_now - spread_prev
    return max(-2.5, min(2.5, spread_now * 1.5 + slope * 4.0))


def _candle_momentum(D: Dict[str, Any]) -> float:
    score = 0.0
    for tf_name, weight in (("5m", 1.2), ("15m", 1.8)):
        d = D.get(tf_name)
        if not d:
            continue
        cs = d["cs"]
        a = max(float(d.get("atr") or calculate_atr(cs)), 1e-12)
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
        score += 0.6 * _ema_slope_bias(cs.c)
    return score


def detect_lit_inducement(
    d: Dict[str, Any],
    side: str,
    lookback: int = 20,
    pen_atr: float = 0.05,
) -> Optional[Dict[str, Any]]:
    cs: Optional[Candles] = d.get("cs") if isinstance(d, dict) else None
    if not cs or len(cs) < 12:
        return None
    a = max(float(d.get("atr", 0.0)), cs.c[-1] * 1e-4)
    n = len(cs)
    start = max(3, n - lookback)

    if side == "LONG":
        for idx in range(n - 1, start - 1, -1):
            prev_low = min(cs.l[max(0, idx - 6) : idx]) if idx > 0 else cs.l[idx]
            inducement_hit = cs.l[idx] < prev_low - pen_atr * a
            recovered = cs.c[idx] > prev_low and cs.c[idx] >= cs.o[idx]
            post_ok = True if idx == n - 1 else min(cs.l[idx + 1 :]) >= cs.l[idx] - 0.15 * a
            if inducement_hit and recovered and post_ok:
                recent_high = max(cs.h[max(0, idx - 8) : n])
                reclaim_level = min(recent_high, prev_low + 0.6 * a)
                return {
                    "tf": d.get("name", "15m"),
                    "idx": idx,
                    "inducement_level": prev_low,
                    "extreme": cs.l[idx],
                    "reclaim_level": reclaim_level,
                    "tag": f"LIT-Long ({d.get('name', '15m')})",
                }
    else:
        for idx in range(n - 1, start - 1, -1):
            prev_high = max(cs.h[max(0, idx - 6) : idx]) if idx > 0 else cs.h[idx]
            inducement_hit = cs.h[idx] > prev_high + pen_atr * a
            rejected = cs.c[idx] < prev_high and cs.c[idx] <= cs.o[idx]
            post_ok = True if idx == n - 1 else max(cs.h[idx + 1 :]) <= cs.h[idx] + 0.15 * a
            if inducement_hit and rejected and post_ok:
                recent_low = min(cs.l[max(0, idx - 8) : n])
                reclaim_level = max(recent_low, prev_high - 0.6 * a)
                return {
                    "tf": d.get("name", "15m"),
                    "idx": idx,
                    "inducement_level": prev_high,
                    "extreme": cs.h[idx],
                    "reclaim_level": reclaim_level,
                    "tag": f"LIT-Short ({d.get('name', '15m')})",
                }
    return None


def _structural_entry_and_sl(
    side: str,
    price: float,
    atr15: float,
    buf_atr: float,
    zone: Optional[Dict[str, Any]],
    sweep_obj: Optional[Dict[str, Any]],
    lit_obj: Optional[Dict[str, Any]],
) -> Optional[Tuple[float, float, float, str]]:
    entry: Optional[float] = None
    entry_basis = ""
    bounds = _zone_bounds(zone)

    if bounds:
        z_bot, z_top = bounds
        z_kind = zone.get("kind", "ZONE")
        z_tf = zone.get("tf", "15m")
        if z_bot <= price <= z_top:
            entry = price
            entry_basis = f"داخل زون {z_kind} ({z_tf})"
        elif side == "SHORT" and z_bot >= price:
            cand = z_bot + 0.25 * (z_top - z_bot)
            if abs(cand - price) / price * 100.0 <= MAX_SNIPER_ENTRY_DIST_PCT:
                entry = cand
                entry_basis = f"زون عرضه {z_kind} ({z_tf})"
        elif side == "LONG" and z_top <= price:
            cand = z_top - 0.25 * (z_top - z_bot)
            if abs(cand - price) / price * 100.0 <= MAX_SNIPER_ENTRY_DIST_PCT:
                entry = cand
                entry_basis = f"زون تقاضا {z_kind} ({z_tf})"

    if entry is None and lit_obj and is_finite(lit_obj.get("inducement_level")):
        lvl = float(lit_obj["inducement_level"])
        if abs(lvl - price) / price * 100.0 <= MAX_SNIPER_ENTRY_DIST_PCT:
            if (side == "SHORT" and lvl >= price * 0.997) or (side == "LONG" and lvl <= price * 1.003):
                entry = lvl
                entry_basis = f"سطح بازپس‌گیری LIT ({lit_obj['tf']})"

    if entry is None and sweep_obj and is_finite(sweep_obj.get("level")):
        lvl = float(sweep_obj["level"])
        if abs(lvl - price) / price * 100.0 <= MAX_SNIPER_ENTRY_DIST_PCT:
            if (side == "SHORT" and lvl >= price * 0.997) or (side == "LONG" and lvl <= price * 1.003):
                entry = lvl
                entry_basis = f"سطح سوئیپ {sweep_obj['pool_type']} ({sweep_obj['tf']})"

    if entry is None:
        return None

    if side == "SHORT":
        anchors: List[float] = []
        if bounds:
            anchors.append(bounds[1] + buf_atr * atr15)
        if sweep_obj and is_finite(sweep_obj.get("extreme")) and float(sweep_obj["extreme"]) > entry:
            anchors.append(float(sweep_obj["extreme"]) + 0.25 * atr15)
        if lit_obj and is_finite(lit_obj.get("extreme")) and float(lit_obj["extreme"]) > entry:
            anchors.append(float(lit_obj["extreme"]) + 0.25 * atr15)
        if not anchors:
            return None
        sl = max(anchors)
        if sl <= entry:
            return None
        risk_pct = (sl - entry) / entry * 100.0
    else:
        anchors_l: List[float] = []
        if bounds:
            anchors_l.append(bounds[0] - buf_atr * atr15)
        if sweep_obj and is_finite(sweep_obj.get("extreme")) and 0.0 < float(sweep_obj["extreme"]) < entry:
            anchors_l.append(float(sweep_obj["extreme"]) - 0.25 * atr15)
        if lit_obj and is_finite(lit_obj.get("extreme")) and 0.0 < float(lit_obj["extreme"]) < entry:
            anchors_l.append(float(lit_obj["extreme"]) - 0.25 * atr15)
        if not anchors_l:
            return None
        sl = min(anchors_l)
        if sl >= entry or sl <= 0:
            return None
        risk_pct = (entry - sl) / entry * 100.0

    if risk_pct < MIN_STOP_PCT or risk_pct > MAX_STOP_PCT:
        return None

    return entry, sl, risk_pct, entry_basis


def _structural_targets(
    D: Dict[str, Any], side: str, entry: float, risk_pct: float
) -> List[Tuple[str, float, float]]:
    cost = 2.0 * FEE_PCT
    long = side == "LONG"
    cands: List[Tuple[str, float]] = []
    for tf_name, tf_lbl in (("15m", "15m"), ("1h", "1H"), ("4h", "4H")):
        d = D.get(tf_name)
        if not d:
            continue
        pts = _swing_points(d, "high" if long else "low")
        for _, p in pts:
            p = float(p)
            if (long and p > entry) or ((not long) and p < entry):
                cands.append((f"{'BSL' if long else 'SSL'} {tf_lbl}", p))
    cands.sort(key=lambda x: abs(x[1] - entry))

    def net_rr(t: float) -> float:
        dist = abs(t - entry) / entry * 100.0
        return (dist - cost) / (risk_pct + cost)

    min_step = max(0.30, 0.45 * risk_pct)
    out: List[Tuple[str, float, float]] = []
    last_dist = 0.0
    seen = set()
    for lbl, lvl in cands:
        rr = net_rr(lvl)
        if not out and rr < MIN_NET_RR:
            continue
        if rr > MAX_TP_RR:
            continue
        dist = abs(lvl - entry) / entry * 100.0
        if out and dist < last_dist + min_step:
            continue
        key = round(lvl, 10)
        if key in seen:
            continue
        seen.add(key)
        out.append((lbl, lvl, rr))
        last_dist = dist
        if len(out) == 3:
            break
    return out


def _describe_action_status(side: str, price: float, entry: float, entry_basis: str) -> str:
    diff_pct = (entry - price) / price * 100.0
    if abs(diff_pct) <= 0.12:
        return f"قیمت در محدوده {entry_basis} است؛ پس از بسته شدن کندل تایید در جهت {side} بررسی شود."
    if side == "SHORT":
        if diff_pct > 0:
            return f"منتظر بازگشت قیمت به {entry_basis} ({fmt_price(entry)} | +{diff_pct:.2f}%) و رد شدن با کندل نزولی بمانید."
        return f"قیمت {abs(diff_pct):.2f}% پایین‌تر از سطح {fmt_price(entry)} حرکت کرده؛ ورود تعقیبی ممنوع است."
    if diff_pct < 0:
        return f"منتظر اصلاح قیمت به {entry_basis} ({fmt_price(entry)} | {diff_pct:.2f}%) و تایید کندل صعودی بمانید."
    return f"قیمت {diff_pct:.2f}% بالاتر از سطح {fmt_price(entry)} قرار دارد؛ بدون بازگشت و تایید وارد نشوید."


def _btc_context(raw_btc: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    D = (raw_btc or {}).get("D") or {}
    if "4h" not in D or "1h" not in D:
        return {"ok": False, "t4": "RANGE", "t1": "RANGE"}
    return {"ok": True, "t4": _trend_code(D["4h"]), "t1": _trend_code(D["1h"])}


def _btc_alignment(ctx: Optional[Dict[str, Any]], side: str, symbol: str) -> int:
    if not ctx or not ctx.get("ok") or symbol.upper().startswith("BTC"):
        return 0
    want, opp = ("UP", "DOWN") if side == "LONG" else ("DOWN", "UP")
    t4, t1 = ctx["t4"], ctx["t1"]
    if t1 == want and t4 != opp:
        return 1
    if t1 == opp and t4 != want:
        return -1
    return 0


def _build_evidence_analysis(
    side: str,
    t4: str,
    t1: str,
    t15: str,
    mom: float,
    entry: float,
    entry_basis: str,
    sl: float,
    targets: List[Tuple[str, float, float]],
    pd: Optional[Dict[str, Any]],
    sweep_obj: Optional[Dict[str, Any]],
    mss_obj: Optional[Dict[str, Any]],
    lit_obj: Optional[Dict[str, Any]],
    zone: Optional[Dict[str, Any]],
    counter: bool,
    btc_align: int,
    sniper_score: float,
) -> str:
    tr_summary = f"4H:{TREND_FA.get(t4, t4)}، 1H:{TREND_FA.get(t1, t1)}، 15m:{TREND_FA.get(t15, t15)}"
    evidence: List[str] = []
    if sweep_obj:
        evidence.append(f"سوئیپ {sweep_obj['pool_type']} در {sweep_obj['tf']}")
    if lit_obj:
        evidence.append(f"LIT در {lit_obj['tf']} روی {fmt_price(float(lit_obj['inducement_level']))}")
    if mss_obj:
        evidence.append(f"MSS در {mss_obj['tf']}")
    if zone:
        evidence.append(f"زون {zone['kind']} ({zone['tf']})")
    ev_txt = "، ".join(evidence) if evidence else "محرک محدود"
    pd_txt = f"موقعیت موج: {pd.get('zone', '')} ({float(pd['pos']):.0f}%). " if pd and is_finite(pd.get("pos")) else ""
    mode = "خلاف روند HTF؛ ریسک را نصف کنید. " if counter else ""
    btc_txt = {1: "هم‌جهت با BTC. ", -1: "خلاف BTC (فقط به‌خاطر Sweep+MSS کامل). ", 0: ""}[btc_align]
    tps = "، ".join(f"TP{i}={fmt_price(lvl)} [{lbl}] (RR {rr:.2f})" for i, (lbl, lvl, rr) in enumerate(targets, 1))
    return (
        f"جهت {SIDE_FA[side]} با امتیاز {sniper_score:.1f} | روند {tr_summary} | مومنتوم {mom:+.2f} | "
        f"شواهد: {ev_txt}. {pd_txt}{mode}{btc_txt}ورود بر اساس {entry_basis}: {fmt_price(entry)}، "
        f"SL: {fmt_price(sl)}، {tps}. ابطال با کلوز 15m فراتر از SL."
    ).strip()


def _valid_entry_geometry(side: str, price: float, entry: float, sl: float, tp1: float) -> bool:
    if not all(is_finite(x) and float(x) > 0 for x in (price, entry, sl, tp1)):
        return False
    if abs(entry - price) / price * 100.0 > MAX_ENTRY_DIST_PCT:
        return False
    if side == "SHORT":
        return entry >= price * 0.996 and sl > entry and tp1 < entry
    return entry <= price * 1.004 and sl < entry and tp1 > entry


def evaluate_direction_candidate(
    side: str,
    symbol: str,
    D: Dict[str, Any],
    price: float,
    prof: Dict[str, Any],
    mom: float,
    pd: Optional[Dict[str, Any]],
    btc_ctx: Optional[Dict[str, Any]],
) -> Tuple[Optional[Dict[str, Any]], str]:
    t4 = _trend_code(D.get("4h"))
    t1 = _trend_code(D.get("1h"))
    t15 = _trend_code(D.get("15m"))

    if side == "SHORT":
        if mom > -0.65 or (t4 == "UP" and t1 == "UP"):
            return None, "مومنتوم نزولی کافی نیست یا هر دو روند 4H/1H صعودی‌اند"
    else:
        if mom < 0.65 or (t4 == "DOWN" and t1 == "DOWN"):
            return None, "مومنتوم صعودی کافی نیست یا هر دو روند 4H/1H نزولی‌اند"

    pen = float(prof.get("sweep_pen_atr", 0.06))
    lit_pen = max(pen, LIT_MIN_PEN_ATR)
    buf_atr = float(prof.get("sl_buf_atr", 0.40))
    atr15 = max(float(D["15m"].get("atr") or 0.0), price * 1e-4)

    lit_obj = detect_lit_inducement(D["15m"], side, 20, lit_pen) or detect_lit_inducement(D["5m"], side, 20, lit_pen)
    sweep_obj = detect_sweep(D["15m"], side, 24, pen) or detect_sweep(D["5m"], side, 24, pen)
    mss_obj = detect_displacement_mss(D["15m"], side, sweep_obj) or detect_displacement_mss(D["5m"], side, sweep_obj)
    zone = pick_ict_zone(D["15m"], side, price=price, mss=mss_obj) or pick_ict_zone(D["5m"], side, price=price, mss=mss_obj)

    if not (sweep_obj or (lit_obj and zone) or (mss_obj and zone)):
        return None, "محرک معتبر نیست (Sweep یا LIT+زون یا MSS+زون دیده نشد)"

    geom = _structural_entry_and_sl(side, price, atr15, buf_atr, zone, sweep_obj, lit_obj)
    if not geom:
        return None, f"ورود/حد ضرر ساختاری با ریسک {MIN_STOP_PCT:.2f} تا {MAX_STOP_PCT:.1f}% پیدا نشد"
    entry, sl, risk_pct, entry_basis = geom

    targets = _structural_targets(D, side, entry, risk_pct)
    if not targets:
        return None, f"هدف ساختاری (نقدینگی مقابل) با RR خالص حداقل {MIN_NET_RR:.2f} پیدا نشد"
    tp1 = targets[0][1]
    if not _valid_entry_geometry(side, price, entry, sl, tp1):
        return None, "هندسه ورود/SL/TP نامعتبر یا ورود دورتر از حد مجاز"

    gate = evaluate_sniper_gate(
        side=side,
        price=price,
        entry=entry,
        t4=t4,
        t1=t1,
        t15=t15,
        mom=mom,
        d5=D.get("5m"),
        d15=D.get("15m"),
        pd_=pd,
        has_sweep=bool(sweep_obj),
        has_mss=bool(mss_obj),
        has_lit=bool(lit_obj),
        has_zone=bool(zone),
        max_entry_dist_pct=MAX_SNIPER_ENTRY_DIST_PCT,
    )
    if not gate["passed"]:
        return None, str(gate["reason"])

    opp = "DOWN" if side == "LONG" else "UP"
    confluence = bool(sweep_obj and mss_obj)
    counter = (t4 == opp) or (t1 == opp)
    if counter and not confluence:
        return None, "خلاف روند 4H/1H و بدون Sweep+MSS کامل"
    btc_align = _btc_alignment(btc_ctx, side, symbol)
    if btc_align == -1 and not confluence:
        return None, "خلاف جهت BTC و بدون Sweep+MSS کامل"

    score = float(gate["quality_score"]) + (1.0 if btc_align == 1 else 0.0) - (1.5 if counter else 0.0)
    analysis_fa = _build_evidence_analysis(
        side, t4, t1, t15, mom, entry, entry_basis, sl, targets, pd,
        sweep_obj, mss_obj, lit_obj, zone, counter, btc_align, score,
    )
    labels = [t[0] for t in targets] + [None] * (3 - len(targets))
    levels = [t[1] for t in targets] + [None] * (3 - len(targets))
    rrs = [t[2] for t in targets] + [None] * (3 - len(targets))
    return {
        "side": side,
        "entry": entry,
        "sl": sl,
        "risk_pct": risk_pct,
        "tp1": levels[0], "tp2": levels[1], "tp3": levels[2],
        "rr1": rrs[0], "rr2": rrs[1], "rr3": rrs[2],
        "tp_labels": labels,
        "status": _describe_action_status(side, price, entry, entry_basis),
        "sweep": sweep_obj,
        "mss": mss_obj,
        "lit": lit_obj,
        "counter": counter,
        "sniper_score": round(score, 2),
        "analysis_fa": analysis_fa,
    }, ""


def _evaluate_setup(
    raw: Dict[str, Any], btc_ctx: Optional[Dict[str, Any]] = None
) -> Tuple[Optional[Dict[str, Any]], Dict[str, str]]:
    D = raw.get("D") or {}
    price = float(raw.get("price") or 0.0)
    if not is_finite(price) or price <= 0:
        return None, {"LONG": "قیمت نامعتبر", "SHORT": "قیمت نامعتبر"}
    if not all(tf in D for tf in ("4h", "1h", "15m", "5m")):
        existing = raw.get("plan")
        if existing and existing.get("side"):
            return existing, {}
        return None, {"LONG": "داده چندتایم‌فریمی فیوچرز در دسترس نیست", "SHORT": "داده چندتایم‌فریمی فیوچرز در دسترس نیست"}

    symbol = str(raw.get("symbol", ""))
    prof = raw.get("prof", {})
    mom = _candle_momentum(D)
    pd = _pd_summary(D.get("15m"), price)

    candidates: List[Dict[str, Any]] = []
    reasons: Dict[str, str] = {}
    for side in ("LONG", "SHORT"):
        cand, why = evaluate_direction_candidate(side, symbol, D, price, prof, mom, pd, btc_ctx)
        if cand:
            candidates.append(cand)
        else:
            reasons[side] = why

    if not candidates:
        return None, reasons
    candidates.sort(key=lambda c: (float(c.get("sniper_score", 0.0)), float(c.get("rr1") or 0.0)), reverse=True)
    return candidates[0], reasons


def _transparent_watch_note(raw: Dict[str, Any], plan: Optional[Dict[str, Any]], reasons: Dict[str, str]) -> str:
    if plan and plan.get("analysis_fa"):
        return str(plan["analysis_fa"])

    D = raw.get("D") or {}
    if not all(tf in D for tf in ("4h", "1h", "15m", "5m")):
        return "داده فیوچرز کامل نیست؛ وضعیت بر اساس اسکنر پایه بررسی شد."

    price = float(raw.get("price", 0.0))
    t4, t1, t15 = _trend_code(D["4h"]), _trend_code(D["1h"]), _trend_code(D["15m"])
    mom = _candle_momentum(D)
    pd = _pd_summary(D.get("15m"), price)
    prof = raw.get("prof", {})
    pen = float(prof.get("sweep_pen_atr", 0.06))

    found: List[str] = []
    for s_name in ("LONG", "SHORT"):
        sw = detect_sweep(D["15m"], s_name, 24, pen) or detect_sweep(D["5m"], s_name, 24, pen)
        ms = detect_displacement_mss(D["15m"], s_name, sw) or detect_displacement_mss(D["5m"], s_name, sw)
        parts = []
        if sw:
            parts.append(f"Sweep {sw['pool_type']}({sw['tf']})")
        if ms:
            parts.append(f"MSS({ms['tf']})")
        if parts:
            found.append(f"{SIDE_FA[s_name]}: " + "+".join(parts))

    tr_txt = f"4H:{TREND_FA.get(t4, t4)} / 1H:{TREND_FA.get(t1, t1)} / 15m:{TREND_FA.get(t15, t15)}"
    pd_part = f" | ناحیه موج: {pd.get('zone', '')} ({float(pd['pos']):.0f}%)" if pd and is_finite(pd.get("pos")) else ""
    ev = f"شواهد: {' ; '.join(found)}." if found else "Sweep/MSS فعال دیده نشد."
    why = "؛ ".join(f"{SIDE_FA[s]} — {r}" for s, r in reasons.items() if s in SIDE_FA)
    return f"روند {tr_txt} | مومنتوم {mom:+.2f}{pd_part}. {ev} دلیل رد: {why}."


def _journal(memory: Dict[str, Any]) -> Dict[str, Any]:
    j = memory.setdefault("journal", {})
    if not isinstance(j.get("open"), list):
        j["open"] = []
    if not isinstance(j.get("closed"), list):
        j["closed"] = []
    return j


def _weights(e: Dict[str, Any]) -> List[float]:
    if e.get("tp2") is None:
        return [1.0]
    if e.get("tp3") is None:
        return [0.6, 0.4]
    return [0.5, 0.3, 0.2]


def _close(e: Dict[str, Any], outcome: str, r: float) -> Dict[str, Any]:
    rec = {k: e[k] for k in ("id", "symbol", "side", "entry", "sl", "created_ts") if k in e}
    rec.update(outcome=outcome, r=round(float(r), 3), closed_ts=int(time.time()))
    return rec


def _pick_series(D: Dict[str, Any], start_ts: float) -> Optional[Candles]:
    for tf in ("5m", "15m"):
        d = D.get(tf)
        if d and len(d["cs"]) and d["cs"].t[0] <= start_ts + 1:
            return d["cs"]
    return None


def _advance_entry(e: Dict[str, Any], cs: Candles) -> Optional[Dict[str, Any]]:
    long = e["side"] == "LONG"
    w = _weights(e)
    entry, sl = float(e["entry"]), float(e["sl"])
    created = float(e["created_ts"])
    for i in range(len(cs)):
        t = float(cs.t[i])
        if t <= float(e.get("last_eval_ts", created - 1)):
            continue
        hi, lo = float(cs.h[i]), float(cs.l[i])
        e["last_eval_ts"] = t

        if e["status"] == "pending":
            touched = lo <= entry <= hi
            if not touched:
                tp1 = float(e["tp1"])
                if (long and hi >= tp1) or ((not long) and lo <= tp1):
                    return _close(e, "MISSED", 0.0)
                if t - created > JOURNAL_EXPIRE_HOURS * 3600.0:
                    return _close(e, "EXPIRED", 0.0)
                continue
            e["status"] = "open"
            e["entered_ts"] = t
            if (long and lo <= sl) or ((not long) and hi >= sl):
                return _close(e, "SL", -1.0)
            continue

        stage = int(e.get("stage", 0))
        stop = entry if stage >= 1 else sl
        stop_hit = (lo <= stop) if long else (hi >= stop)
        if stop_hit:
            if stage == 0:
                return _close(e, "SL", -1.0)
            rem = 1.0 - sum(w[:stage])
            return _close(e, f"TP{stage}+BE", float(e["realized"]) + rem * float(e["be_r"]))

        while stage < len(w):
            tp = float(e[f"tp{stage + 1}"])
            rr = float(e[f"rr{stage + 1}"])
            hit = (hi >= tp) if long else (lo <= tp)
            if not hit:
                break
            e["realized"] = float(e["realized"]) + w[stage] * rr
            stage += 1
            e["stage"] = stage
        if stage >= len(w):
            return _close(e, f"TP{len(w)}", float(e["realized"]))

        if t - float(e.get("entered_ts", t)) > JOURNAL_MAX_OPEN_HOURS * 3600.0:
            return _close(e, "TIMEOUT", float(e["realized"]))
    return None


def _journal_update_symbol(journal: Dict[str, Any], sym: str, D: Dict[str, Any]) -> None:
    if not D:
        return
    still: List[Dict[str, Any]] = []
    for e in journal["open"]:
        if e.get("symbol") != sym:
            still.append(e)
            continue
        cs = _pick_series(D, float(e.get("last_eval_ts", e["created_ts"])))
        if cs is None:
            still.append(e)
            continue
        rec = _advance_entry(e, cs)
        if rec:
            journal["closed"].append(rec)
        else:
            still.append(e)
    journal["open"] = still
    journal["closed"] = journal["closed"][-JOURNAL_KEEP:]


def _journal_register(journal: Dict[str, Any], curr: Dict[str, Any]) -> None:
    if not curr.get("has_setup"):
        return
    sym = curr["symbol"]
    if any(e.get("symbol") == sym for e in journal["open"]):
        return
    risk = float(curr.get("risk_pct") or 0.0)
    cost = 2.0 * FEE_PCT
    now = int(time.time())
    journal["open"].append(
        {
            "id": f"{sym}-{now}",
            "symbol": sym,
            "side": curr["side"],
            "entry": curr["entry"],
            "sl": curr["sl"],
            "tp1": curr["tp1"],
            "tp2": curr.get("tp2"),
            "tp3": curr.get("tp3"),
            "rr1": curr["rr1"],
            "rr2": curr.get("rr2"),
            "rr3": curr.get("rr3"),
            "be_r": -cost / max(0.1, risk + cost),
            "created_ts": now,
            "last_eval_ts": now - 1,
            "status": "pending",
            "stage": 0,
            "realized": 0.0,
        }
    )


def _journal_stats(journal: Dict[str, Any]) -> Dict[str, Any]:
    closed = journal.get("closed", [])
    traded = [c for c in closed if c.get("outcome") not in ("EXPIRED", "MISSED")]
    n = len(traded)
    wins = sum(1 for c in traded if float(c.get("r", 0.0)) > 0)
    total = sum(float(c.get("r", 0.0)) for c in traded)
    return {
        "n": n,
        "wins": wins,
        "winrate": (wins / n * 100.0) if n else 0.0,
        "avg_r": (total / n) if n else 0.0,
        "total_r": total,
        "skipped": len(closed) - n,
        "open": len(journal.get("open", [])),
    }


def _r(x: Any, nd: int = 8) -> Optional[float]:
    return round(float(x), nd) if x is not None and is_finite(x) else None


def _compact_snapshot(r: Dict[str, Any], btc_ctx: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    D = r.get("D") or {}
    plan, reasons = _evaluate_setup(r, btc_ctx)
    sweep = (plan or {}).get("sweep") or {}
    lit = (plan or {}).get("lit") or {}
    trends = (
        {"4h": _trend_code(D["4h"]), "1h": _trend_code(D["1h"]), "15m": _trend_code(D["15m"])}
        if all(tf in D for tf in ("4h", "1h", "15m"))
        else {"4h": "-", "1h": "-", "15m": "-"}
    )
    price = float(r.get("price") or 0.0)
    has_setup = bool(plan) and price > 0
    return {
        "symbol": r["symbol"],
        "price": round(price, 8),
        "source": r.get("source", "LBank"),
        "trends": trends,
        "has_setup": has_setup,
        "side": plan.get("side") if has_setup else None,
        "entry": _r(plan.get("entry")) if has_setup else None,
        "sl": _r(plan.get("sl")) if has_setup else None,
        "risk_pct": _r(plan.get("risk_pct"), 4) if has_setup else None,
        "tp1": _r(plan.get("tp1")) if has_setup else None,
        "tp2": _r(plan.get("tp2")) if has_setup else None,
        "tp3": _r(plan.get("tp3")) if has_setup else None,
        "rr1": _r(plan.get("rr1"), 2) if has_setup else None,
        "rr2": _r(plan.get("rr2"), 2) if has_setup else None,
        "rr3": _r(plan.get("rr3"), 2) if has_setup else None,
        "tp_labels": plan.get("tp_labels") if has_setup else None,
        "status": plan.get("status") if has_setup else None,
        "counter": bool(plan.get("counter")) if has_setup else False,
        "sweep_pool": sweep.get("pool_type"),
        "sweep_tf": sweep.get("tf"),
        "lit_tag": lit.get("tag"),
        "sniper_score": plan.get("sniper_score", 0.0) if has_setup else 0.0,
        "analysis_fa": _transparent_watch_note(r, plan, reasons),
        "last_seen_ts": int(time.time()),
    }


def _moved(a: Optional[float], b: Optional[float], tol: float = MIN_CHANGE_PCT) -> bool:
    if a is None or b is None:
        return a != b
    return abs(float(a) - float(b)) / max(abs(float(a)), 1e-12) * 100.0 > tol


def _is_new_setup(prev: Optional[Dict[str, Any]], curr: Dict[str, Any]) -> bool:
    if not curr.get("has_setup"):
        return False
    if not prev or not prev.get("has_setup"):
        return True
    return (
        prev.get("side") != curr.get("side")
        or _moved(prev.get("entry"), curr.get("entry"))
        or _moved(prev.get("sl"), curr.get("sl"))
    )


def _diff_with_memory(prev: Optional[Dict[str, Any]], curr: Dict[str, Any]) -> List[str]:
    if not prev:
        return ["ثبت اولیه در حافظه"]

    changes: List[str] = []
    t_old, t_new = prev.get("trends") or {}, curr.get("trends") or {}
    if prev.get("trends") != curr.get("trends") and any(t_new.get(k) not in (None, "-", "UNKNOWN") for k in ("4h", "1h", "15m")):
        changes.append(
            "روند (4h/1h/15m): "
            f"{t_old.get('4h')}/{t_old.get('1h')}/{t_old.get('15m')} → "
            f"{t_new.get('4h')}/{t_new.get('1h')}/{t_new.get('15m')}"
        )

    if prev.get("has_setup") and not curr.get("has_setup"):
        changes.append("ستاپ قبلی دیگر معتبر نیست")
    elif not prev.get("has_setup") and curr.get("has_setup"):
        changes.append(f"ستاپ تاییدشده جدید {curr.get('side')}")
    elif prev.get("has_setup") and curr.get("has_setup"):
        if prev.get("side") != curr.get("side"):
            changes.append(f"تغییر جهت از {prev.get('side')} به {curr.get('side')}")
        if _moved(prev.get("entry"), curr.get("entry")):
            changes.append(f"ورود: {fmt_price(float(prev['entry']))} → {fmt_price(float(curr['entry']))}")
        if _moved(prev.get("sl"), curr.get("sl")):
            changes.append(f"حد ضرر: {fmt_price(float(prev['sl']))} → {fmt_price(float(curr['sl']))}")

    if curr.get("sweep_pool") and (prev.get("sweep_pool"), prev.get("sweep_tf")) != (curr.get("sweep_pool"), curr.get("sweep_tf")):
        changes.append(f"سوئیپ جدید: {curr.get('sweep_pool')} ({curr.get('sweep_tf')})")
    return changes


def _trend_txt(tr: Dict[str, Any]) -> str:
    return f"4H {TREND_FA.get(tr['4h'], tr['4h'])} | 1H {TREND_FA.get(tr['1h'], tr['1h'])} | 15m {TREND_FA.get(tr['15m'], tr['15m'])}"


def _setup_block(curr: Dict[str, Any], changes: List[str]) -> List[str]:
    sym = html.escape(curr["symbol"])
    px = fmt_price(float(curr["price"]))
    side_badge = "🟢 LONG" if curr.get("side") == "LONG" else "🔴 SHORT"
    lit_badge = f" | ⚡ {html.escape(str(curr['lit_tag']))}" if curr.get("lit_tag") else ""
    counter = " | ⚠️ خلاف روند HTF (ریسک نصف)" if curr.get("counter") else ""
    lines = [
        "",
        f"📌 <b>{sym}</b> | قیمت: <code>{px}</code> | {html.escape(_trend_txt(curr['trends']))}",
    ]
    if changes:
        lines.append("• تغییر: " + html.escape(" | ".join(changes)))
    risk = f" (ریسک {float(curr['risk_pct']):.2f}%)" if curr.get("risk_pct") is not None else ""
    lines.append(
        f"• <b>{side_badge}</b>{lit_badge}{html.escape(counter)} | ورود: <code>{fmt_price(float(curr['entry']))}</code> | "
        f"SL: <code>{fmt_price(float(curr['sl']))}</code>{risk}"
    )
    labels = curr.get("tp_labels") or [None, None, None]
    for i in (1, 2, 3):
        tp = curr.get(f"tp{i}")
        if tp is None:
            continue
        rr = curr.get(f"rr{i}")
        rr_txt = f" (RR {float(rr):.2f})" if rr is not None else ""
        lbl = html.escape(str(labels[i - 1])) if labels[i - 1] else ""
        lines.append(f"• TP{i} [{lbl}]: <code>{fmt_price(float(tp))}</code>{rr_txt}")
    if curr.get("tp2") is None:
        mgmt = "مدیریت: کل حجم در TP1 بسته شود."
    elif curr.get("tp3") is None:
        mgmt = "مدیریت: ۶۰٪ در TP1 و SL روی ورود؛ ۴۰٪ در TP2."
    else:
        mgmt = "مدیریت: ۵۰٪ در TP1 و SL روی ورود؛ ۳۰٪ در TP2؛ ۲۰٪ در TP3."
    lines.append("• " + mgmt)
    lines.append(f"• وضعیت اقدام: {html.escape(str(curr['status']))}")
    lines.append(f"• تحلیل: {html.escape(str(curr['analysis_fa']))}")
    return lines


def format_memory_report(
    items: List[Dict[str, Any]],
    only_changed: bool = False,
    stats: Optional[Dict[str, Any]] = None,
    btc_ctx: Optional[Dict[str, Any]] = None,
) -> str:
    active_count = sum(1 for x in items if x["curr"].get("has_setup"))
    btc_line = ""
    if btc_ctx and btc_ctx.get("ok"):
        btc_line = f" | BTC: 4H {TREND_FA.get(btc_ctx['t4'], btc_ctx['t4'])} / 1H {TREND_FA.get(btc_ctx['t1'], btc_ctx['t1'])}"
    lines: List[str] = [
        f"🎯 <b>گزارش تحلیلی واچ‌لیست (5m/15m/1H/4H)</b> — {local_now()}",
        f"تحت نظر: <b>{len(items)}</b> | ستاپ تاییدشده: <b>{active_count}</b> | حداقل RR خالص: <b>{MIN_NET_RR:.2f}</b>{btc_line}",
    ]
    if stats is not None:
        if stats["n"] > 0:
            lines.append(
                f"📈 ژورنال (شبیه‌سازی روی کندل): {stats['n']} سیگنال بسته | برد {stats['winrate']:.0f}% | "
                f"میانگین {stats['avg_r']:+.2f}R | مجموع {stats['total_r']:+.2f}R | باز/در انتظار: {stats['open']}"
            )
        else:
            lines.append(f"📈 ژورنال: هنوز سیگنالی بسته نشده | باز/در انتظار: {stats['open']}")

    shown = 0
    for item in items:
        curr, changes = item["curr"], item["changes"]
        if curr.get("has_setup") and item.get("is_new"):
            lines.extend(_setup_block(curr, changes))
            shown += 1
        elif curr.get("has_setup"):
            if only_changed and not changes:
                continue
            lines.append("")
            lines.append(
                f"🔁 <b>{html.escape(curr['symbol'])}</b> ({fmt_price(float(curr['price']))}): ادامه ستاپ {html.escape(str(curr['side']))} "
                f"بدون تغییر مهم | ورود {fmt_price(float(curr['entry']))} | SL {fmt_price(float(curr['sl']))} | TP1 {fmt_price(float(curr['tp1']))}"
            )
            shown += 1
        else:
            if only_changed and not changes:
                continue
            lines.append("")
            lines.append(
                f"⏸ <b>{html.escape(curr['symbol'])}</b> ({fmt_price(float(curr.get('price', 0.0)))}) | "
                f"{html.escape(_trend_txt(curr['trends']))}"
            )
            if changes:
                lines.append("• تغییر: " + html.escape(" | ".join(changes)))
            lines.append("• " + html.escape(str(curr.get("analysis_fa", ""))))
            shown += 1

    if shown == 0:
        lines.append("")
        lines.append("⏸ در این نوبت تغییر جدیدی در ارزهای حافظه ثبت نشد.")
    lines.append("")
    lines.append("⚠️ تحلیل آموزشی است، نه توصیه مالی. نتایج ژورنال شبیه‌سازی است (اگر SL و TP در یک کندل باشند، SL حساب می‌شود) و تضمینی برای سود آینده نیست.")
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Evidence-driven watchlist scanner with JSON memory and outcome journal")
    ap.add_argument("--symbols", default="", help="Comma-separated symbols to add/scan")
    ap.add_argument("--memory-file", default=DEFAULT_MEMORY_FILE)
    ap.add_argument("--only-changed", action="store_true", help="Report only symbols with changes")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )

    memory = load_memory(args.memory_file)
    stored_symbols: Dict[str, Any] = memory.setdefault("symbols", {})
    journal = _journal(memory)

    cli_symbols = [normalize_symbol(s) for s in args.symbols.split(",") if s.strip()]
    if cli_symbols:
        symbols = list(dict.fromkeys(cli_symbols))
    elif stored_symbols:
        symbols = list(stored_symbols.keys())
    else:
        symbols = [normalize_symbol(s) for s in DEFAULT_WATCHLIST.split(",") if s.strip()]

    btc_raw: Optional[Dict[str, Any]] = None
    try:
        btc_raw = _analyze_with_futures_preference("BTC_USDT")
    except Exception as exc:
        log.warning("BTC context unavailable: %s", exc)
    btc_ctx = _btc_context(btc_raw)

    analyzed_items: List[Dict[str, Any]] = []
    for sym in symbols:
        prev = stored_symbols.get(sym)
        try:
            raw = btc_raw if (sym == "BTC_USDT" and btc_raw) else _analyze_with_futures_preference(sym)
            _journal_update_symbol(journal, sym, raw.get("D") or {})
            curr = _compact_snapshot(raw, btc_ctx)
            if float(curr.get("price") or 0.0) <= 0.0 and isinstance(prev, dict):
                curr["price"] = float(prev.get("price") or 0.0)
                if isinstance(prev.get("trends"), dict):
                    curr["trends"] = prev["trends"]
            changes = _diff_with_memory(prev, curr)
            is_new = _is_new_setup(prev, curr)
            _journal_register(journal, curr)
            analyzed_items.append({"prev": prev, "curr": curr, "changes": changes, "is_new": is_new})
            stored_symbols[sym] = curr
        except Exception as exc:
            log.exception("failed analyzing %s", sym)
            prev_dict = prev if isinstance(prev, dict) else {}
            prev_trends = prev_dict.get("trends") if isinstance(prev_dict.get("trends"), dict) else {"4h": "-", "1h": "-", "15m": "-"}
            prev_price = float(prev_dict.get("price") or 0.0)
            analyzed_items.append(
                {
                    "prev": prev,
                    "curr": {
                        "symbol": sym,
                        "price": prev_price,
                        "trends": prev_trends,
                        "has_setup": False,
                        "analysis_fa": f"خطا در دریافت داده (حفظ آخرین روند ثبت‌شده): {exc}",
                    },
                    "changes": [f"خطا: {exc}"],
                    "is_new": False,
                }
            )

    memory["updated_at"] = int(time.time())
    save_memory(args.memory_file, memory)

    report = format_memory_report(
        analyzed_items, only_changed=args.only_changed, stats=_journal_stats(journal), btc_ctx=btc_ctx
    )
    outbox: List[str] = [to_plain(chunk) for chunk in split_message(report)]
    write_report_file("\n\n---\n\n".join(outbox))

    if args.dry_run:
        for chunk in split_message(report):
            print(chunk)
        return 0

    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat:
        log.warning("TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is missing; skipping direct send")
        return 0

    sent = send_telegram(report)
    if not sent:
        log.error("send_telegram returned False")
        return 1

    log.info("Telegram memory report sent successfully")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
