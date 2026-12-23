#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
watchlist_memory_scanner.py
Watchlist scanner with persistent JSON memory, closed-candle LIT confirmation, and structural risk validation.
Analysis only: this script does not place orders.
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
from typing import Any, Dict, List, Optional

from signal_scanner import (
    FEE_PCT, MAX_ENTRY_DIST_PCT, MAX_STOP_PCT, MIN_STOP_PCT, Candles,
    build_tf, coin_volatility_profile,
    detect_displacement_mss, detect_sweep, fmt_price,
    local_now, normalize_symbol, pick_ict_zone, premium_discount,
    send_telegram, split_telegram_blocks, write_report_file,
)

def split_message(report: str, limit: int = 3800) -> List[str]:
    """Compatibility wrapper around signal_scanner's block-based splitter."""
    return split_telegram_blocks(report.split("\n\n"), limit=limit)


log = logging.getLogger("watchlist_memory_scanner")
DEFAULT_MEMORY_FILE = os.getenv("WATCHLIST_MEMORY_FILE", "watchlist_memory.json")
DEFAULT_WATCHLIST = os.getenv(
    "WATCHLIST_SYMBOLS",
    "BTC_USDT,ETH_USDT,SOL_USDT,LTC_USDT,AGT_USDT,HYPE_USDT,XAUT_USDT,PAXG_USDT,ZEC_USDT",
)
LBANK_FUTURES_BASE = os.getenv("LBANK_FUTURES_BASE_URL", "https://fapi.lbkex.com").rstrip("/")
MIN_NET_RR = float(os.getenv("MIN_NET_RR", "1.50"))
FUTURES_TF_MAP = {"5m": ("5m", 300), "15m": ("15m", 900), "1h": ("1h", 3600), "4h": ("4h", 14400)}


def to_plain(value: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", value))


def finite(value: Any) -> bool:
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def load_memory(path: str) -> Dict[str, Any]:
    if not os.path.exists(path):
        return {"updated_at": None, "symbols": {}}
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        if isinstance(data, dict) and isinstance(data.get("symbols"), dict):
            return data
    except (OSError, json.JSONDecodeError, TypeError):
        log.exception("Could not read memory file; starting with empty memory")
    return {"updated_at": None, "symbols": {}}


def save_memory(path: str, memory: Dict[str, Any]) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(memory, handle, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def fetch_futures_klines(symbol: str, tf: str, size: int = 200) -> Optional[Candles]:
    interval, seconds = FUTURES_TF_MAP[tf]
    contract = symbol.replace("_", "").lower()
    endpoints = (
        f"{LBANK_FUTURES_BASE}/fapi/v1/klines?symbol={urllib.parse.quote(contract)}&interval={interval}&limit={size}",
        f"{LBANK_FUTURES_BASE}/fapi/v1/kline?symbol={urllib.parse.quote(contract)}&type={interval}&size={size}",
    )
    for url in endpoints:
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "watchlist-lit-scanner/3.0"})
            with urllib.request.urlopen(request, timeout=9) as response:
                payload = json.loads(response.read().decode("utf-8", "replace"))
            raw = payload.get("data") if isinstance(payload, dict) else payload
            if not isinstance(raw, list):
                continue
            parsed: Dict[int, tuple] = {}
            for row in raw:
                if not isinstance(row, (list, tuple)) or len(row) < 6:
                    continue
                try:
                    ts = int(float(row[0]))
                    if ts > 10**11:
                        ts //= 1000
                    o, h, low, c, volume = map(float, row[1:6])
                except (TypeError, ValueError):
                    continue
                if (
                    ts <= 0
                    or not all(math.isfinite(v) for v in (o, h, low, c, volume))
                    or min(o, h, low, c) <= 0
                    or volume < 0
                    or h < max(o, c, low)
                    or low > min(o, c, h)
                ):
                    continue
                parsed[ts] = (ts, o, h, low, c, volume)
            rows = [parsed[key] for key in sorted(parsed)]
            if rows and rows[-1][0] + seconds > time.time():
                rows.pop()
            if len(rows) >= 80:
                return Candles(rows)
        except (urllib.error.URLError, TimeoutError, OSError, ValueError, TypeError, KeyError):
            continue
    return None


def analyze_with_futures(symbol: str) -> Dict[str, Any]:
    """Build a futures-only multi-timeframe dataset; never mix spot fallback data."""
    candles = {tf: fetch_futures_klines(symbol, tf) for tf in ("4h", "1h", "15m", "5m")}
    missing = [tf for tf, cs in candles.items() if cs is None]
    if missing:
        raise RuntimeError("داده Futures برای تایم‌فریم‌های " + ", ".join(missing) + " دریافت نشد؛ NO TRADE")

    data = {tf: build_tf(candles[tf], tf) for tf in ("4h", "1h", "15m", "5m")}
    price = float(data["5m"].get("close") or 0.0)
    close15 = float(data["15m"].get("close") or 0.0)
    if not finite(price) or price <= 0 or not finite(close15) or close15 <= 0:
        raise RuntimeError("قیمت Futures نامعتبر است؛ NO TRADE")
    if abs(price - close15) / max(close15, 1e-12) > 0.03:
        raise RuntimeError("اختلاف قیمت 5m و 15m بیش از 3٪ است؛ داده مشکوک و NO TRADE")

    # signal_scanner.coin_volatility_profile signature: (symbol, timeframe_dict)
    profile = coin_volatility_profile(symbol, data["15m"])
    return {
        "symbol": normalize_symbol(symbol), "price": price, "D": data,
        "plan": None, "prof": profile, "source": "LBank Futures (کندل بسته‌شده)",
    }


def ema_bias(closes: List[float], fast: int = 12, slow: int = 34) -> float:
    if len(closes) < slow + 3:
        return 0.0
    def ema(values: List[float], period: int) -> List[float]:
        alpha = 2.0 / (period + 1.0)
        out = [values[0]]
        for value in values[1:]:
            out.append(alpha * value + (1.0 - alpha) * out[-1])
        return out
    ef, es = ema(closes, fast), ema(closes, slow)
    spread = (ef[-1] - es[-1]) / max(closes[-1], 1e-12) * 100
    prior = (ef[-4] - es[-4]) / max(closes[-4], 1e-12) * 100
    return max(-2.5, min(2.5, spread * 1.5 + (spread - prior) * 4))


def trend_code(value: Any) -> str:
    """Normalize signal_scanner trend dictionaries to UP/DOWN/RANGE."""
    if isinstance(value, dict):
        value = value.get("trend", "neutral")
    raw = str(value or "neutral").strip().lower()
    if raw in ("bullish", "bull", "up", "long"):
        return "UP"
    if raw in ("bearish", "bear", "down", "short"):
        return "DOWN"
    return "RANGE"


def candle_momentum(data: Dict[str, Any]) -> float:
    score = 0.0
    for tf, weight in (("5m", 1.2), ("15m", 1.8)):
        item = data.get(tf)
        if not item:
            continue
        cs, atr = item["cs"], max(float(item["atr"]), 1e-12)
        if len(cs) < 6:
            continue
        for i in range(len(cs) - 5, len(cs)):
            body = cs.c[i] - cs.o[i]
            rng = max(cs.h[i] - cs.l[i], 1e-12)
            score += weight * (0.65 * max(-1.5, min(1.5, body / atr))
                               + 0.35 * ((cs.c[i] - cs.l[i]) / rng - 0.5) * 2)
        shift = (cs.c[-1] - cs.c[-6]) / max(cs.c[-6], 1e-12) * 100
        score += weight * max(-2.2, min(2.2, shift * 1.6))
        score += 0.6 * ema_bias(cs.c)
    return score


def detect_lit_inducement(
    data: Dict[str, Any], side: str, lookback: int = 24, pen_atr: float = 0.06
) -> Optional[Dict[str, Any]]:
    """
    LIT sequence:
    1) identifiable local liquidity pool,
    2) wick sweep and close back through the pool,
    3) subsequent displacement candle,
    4) break of the intervening micro swing (MSS),
    5) optional 3-candle FVG for a retracement entry.
    Only closed candles are expected in `data`.
    """
    cs: Optional[Candles] = data.get("cs") if isinstance(data, dict) else None
    if not cs or len(cs) < 30 or side not in ("LONG", "SHORT"):
        return None
    atr = max(float(data.get("atr", 0.0)), cs.c[-1] * 1e-5)
    n = len(cs)
    start = max(8, n - lookback)
    best = None

    for sweep_i in range(n - 5, start - 1, -1):
        left = max(0, sweep_i - 8)
        if sweep_i - left < 5:
            continue
        if side == "LONG":
            pool = min(cs.l[left:sweep_i])
            swept = cs.l[sweep_i] < pool - pen_atr * atr
            reclaimed = cs.c[sweep_i] > pool and cs.c[sweep_i] > cs.o[sweep_i]
            micro_level = max(cs.h[sweep_i - 4:sweep_i])
        else:
            pool = max(cs.h[left:sweep_i])
            swept = cs.h[sweep_i] > pool + pen_atr * atr
            reclaimed = cs.c[sweep_i] < pool and cs.c[sweep_i] < cs.o[sweep_i]
            micro_level = min(cs.l[sweep_i - 4:sweep_i])
        if not (swept and reclaimed):
            continue

        # A confirmed displacement/MSS must occur after the sweep, not on an
        # unfinished candle. Require a real body and close beyond micro structure.
        confirm_i = None
        for j in range(sweep_i + 1, min(n, sweep_i + 5)):
            body = abs(cs.c[j] - cs.o[j])
            directional = cs.c[j] > cs.o[j] if side == "LONG" else cs.c[j] < cs.o[j]
            broke = cs.c[j] > micro_level if side == "LONG" else cs.c[j] < micro_level
            if directional and broke and body >= 0.65 * atr:
                confirm_i = j
                break
        if confirm_i is None:
            continue

        # Reject setups invalidated between sweep and the current candle.
        if side == "LONG" and min(cs.l[sweep_i + 1:]) < cs.l[sweep_i] - 0.10 * atr:
            continue
        if side == "SHORT" and max(cs.h[sweep_i + 1:]) > cs.h[sweep_i] + 0.10 * atr:
            continue

        fvg = None
        for k in range(confirm_i, min(n, confirm_i + 4)):
            if side == "LONG" and k >= 2 and cs.l[k] > cs.h[k - 2]:
                fvg = {"bottom": cs.h[k - 2], "top": cs.l[k], "mid": (cs.h[k - 2] + cs.l[k]) / 2}
                break
            if side == "SHORT" and k >= 2 and cs.h[k] < cs.l[k - 2]:
                fvg = {"bottom": cs.h[k], "top": cs.l[k - 2], "mid": (cs.h[k] + cs.l[k - 2]) / 2}
                break

        score = 3 + min(2, abs(cs.c[confirm_i] - cs.o[confirm_i]) / atr)
        if fvg:
            score += 1
        candidate = {
            "tf": data.get("name", "unknown"), "idx": sweep_i,
            "confirm_idx": confirm_i, "inducement_level": pool,
            "extreme": cs.l[sweep_i] if side == "LONG" else cs.h[sweep_i],
            "reclaim_level": micro_level, "fvg": fvg,
            "quality": "A" if score >= 5 else "B",
            "score": round(score, 2),
            "tag": f"LIT-{side.title()} ({data.get('name', 'TF')}, {('A' if score >= 5 else 'B')})",
        }
        best = candidate
        break
    return best


def describe_status(side: str, price: float, entry: float, lit: Optional[Dict[str, Any]]) -> str:
    prefix = f"[{lit['tag']}] " if lit else ""
    if abs(entry - price) / price * 100 <= 0.15:
        return prefix + ("قیمت در محدوده ورود است؛ منتظر تایید کندلی بمانید" )
    if side == "LONG":
        return prefix + (f"منتظر پول‌بک به {fmt_price(entry)} و تایید حمایت بمانید؛ ورود تعقیبی نزنید")
    return prefix + (f"منتظر پول‌بک به {fmt_price(entry)} و تایید رد قیمت بمانید؛ ورود تعقیبی نزنید")


def structural_stop(side: str, entry: float, raw_sl: float) -> Optional[tuple]:
    """
    Keep the stop beyond the structural invalidation point.
    If structure requires more risk than MAX_STOP_PCT, reject the setup;
    never pull the stop inward just to satisfy a percentage cap.
    """
    if side not in ("LONG", "SHORT") or not all(finite(x) and float(x) > 0 for x in (entry, raw_sl)):
        return None
    if side == "LONG" and raw_sl >= entry:
        return None
    if side == "SHORT" and raw_sl <= entry:
        return None

    structural_risk_pct = abs(entry - raw_sl) / entry * 100.0
    if not finite(structural_risk_pct) or structural_risk_pct > MAX_STOP_PCT:
        return None

    risk_pct = max(MIN_STOP_PCT, structural_risk_pct)
    if risk_pct > MAX_STOP_PCT:
        return None

    sl = entry * (1.0 - risk_pct / 100.0) if side == "LONG" else entry * (1.0 + risk_pct / 100.0)
    return sl, risk_pct


def valid_geometry(side: str, price: float, entry: float, sl: float, tp: float) -> bool:
    if not all(finite(x) and float(x) > 0 for x in (price, entry, sl, tp)):
        return False
    if abs(entry - price) / price * 100 > MAX_ENTRY_DIST_PCT:
        return False
    return sl > entry > tp if side == "SHORT" else sl < entry < tp


def build_analysis(side: str, trends: tuple, mom: float, entry: float, sl: float,
                   tp: float, pd: Any, sweep: Any, mss: Any, lit: Any,
                   zone: Any, rr: float) -> str:
    t4, t1, t15 = trends
    alignment = "هم‌جهت با روند 4H/1H" if (
        (side == "LONG" and t4 == t1 == "UP") or
        (side == "SHORT" and t4 == t1 == "DOWN")
    ) else "ستاپ کوتاه‌مدت/اصلاحی"
    evidence = []
    if lit:
        evidence.append(f"LIT {lit['quality']} در {lit['tf']}، sweep نقدینگی و MSS تاییدشده")
        if lit.get("fvg"):
            evidence.append("FVG پس از displacement")
    if sweep:
        evidence.append(f"Sweep در {sweep.get('tf', '?')}")
    if mss:
        evidence.append(f"MSS در {mss.get('tf', '?')}")
    if zone:
        evidence.append(f"ناحیه {zone.get('kind', 'ICT')} در {zone.get('tf', '?')}")
    if pd:
        evidence.append(f"Premium/Discount: {pd.get('zone', '?')}")
    direction = "لانگ" if side == "LONG" else "شورت"
    return (
        f"ستاپ {direction} ({alignment})؛ روندها 4H/1H/15m: {t4}/{t1}/{t15}؛ "
        f"مومنتوم {mom:+.2f}. شواهد: {'؛ '.join(evidence) or 'ساختار قیمت'}. "
        f"ورود {fmt_price(entry)} | SL {fmt_price(sl)} | TP1 {fmt_price(tp)} | "
        f"RR خالص {rr:.2f}. ابطال: بسته‌شدن معتبر آن‌سوی حد ضرر."
    )


def evaluate_setup(raw: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    data, price = raw["D"], float(raw["price"])
    if not finite(price) or price <= 0:
        return None
    prof = raw.get("prof", {})
    t4, t1, t15 = (trend_code(data[tf].get("trend")) for tf in ("4h", "1h", "15m"))
    mom = candle_momentum(data)
    pd = premium_discount(data["15m"])
    pen = float(prof.get("sweep_pen_atr", 0.06))
    atr15 = max(float(data["15m"]["atr"]), price * 1e-4)
    lit_long = detect_lit_inducement(data["15m"], "LONG", 24, pen) or detect_lit_inducement(data["5m"], "LONG", 24, pen)
    lit_short = detect_lit_inducement(data["15m"], "SHORT", 24, pen) or detect_lit_inducement(data["5m"], "SHORT", 24, pen)

    # Bias follows higher timeframe; countertrend trades require a confirmed LIT.
    score = (1.5 if t4 == "UP" else -1.5 if t4 == "DOWN" else 0)
    score += (1.5 if t1 == "UP" else -1.5 if t1 == "DOWN" else 0)
    score += (1.0 if t15 == "UP" else -1.0 if t15 == "DOWN" else 0)
    score += max(-2.5, min(2.5, mom * 0.55))
    score += 1.4 if lit_long else 0
    score -= 1.4 if lit_short else 0
    side = "LONG" if score >= 2.3 else "SHORT" if score <= -2.3 else None
    if not side:
        return None
    lit = lit_long if side == "LONG" else lit_short
    # In a countertrend direction, do not accept a signal without the matching LIT.
    aligned = (side == "LONG" and t4 == t1 == "UP") or (side == "SHORT" and t4 == t1 == "DOWN")
    if not aligned and not lit:
        return None

    sweep = detect_sweep(data["15m"], side, 24, pen) or detect_sweep(data["5m"], side, 24, pen)
    mss = detect_displacement_mss(data["15m"], side, sweep) or detect_displacement_mss(data["5m"], side, sweep)
    zone_tf = str((mss or {}).get("tf") or "15m")
    zone = pick_ict_zone(data[zone_tf], side, price=price, mss=mss)
    if zone is None:
        other_tf = "5m" if zone_tf == "15m" else "15m"
        zone = pick_ict_zone(data[other_tf], side, price=price)
    if not (lit or sweep or mss or zone):
        return None

    entry = price
    if lit and lit.get("fvg"):
        fvg = lit["fvg"]
        mid = float(fvg["mid"])
        if abs(mid - price) / price * 100 <= MAX_ENTRY_DIST_PCT:
            entry = mid
    elif zone:
        mid = float(zone.get("mid") or ((float(zone["low"]) + float(zone["high"])) / 2))
        if abs(mid - price) / price * 100 <= MAX_ENTRY_DIST_PCT:
            entry = mid

    if side == "LONG":
        extreme = float(lit["extreme"]) if lit else (float(sweep.get("extreme", 0)) if sweep else 0)
        raw_sl = min(entry - 0.9 * atr15, extreme - 0.25 * atr15 if extreme > 0 else entry - 1.0 * atr15)
        stop_result = structural_stop(side, entry, raw_sl)
        if stop_result is None:
            return None
        sl, risk_pct = stop_result
        tp = entry * (1 + max(2.0 * risk_pct, 1.2) / 100)
    else:
        extreme = float(lit["extreme"]) if lit else (float(sweep.get("extreme", 0)) if sweep else 0)
        raw_sl = max(entry + 0.9 * atr15, extreme + 0.25 * atr15 if extreme > 0 else entry + atr15)
        stop_result = structural_stop(side, entry, raw_sl)
        if stop_result is None:
            return None
        sl, risk_pct = stop_result
        tp = entry * (1 - max(2.0 * risk_pct, 1.2) / 100)

    if not valid_geometry(side, price, entry, sl, tp):
        return None
    cost = 2 * FEE_PCT
    rr = (abs(tp - entry) / entry * 100 - cost) / max(0.1, risk_pct + cost)
    if rr < MIN_NET_RR:
        return None
    return {
        "side": side, "entry": entry, "sl": sl, "tp1": tp,
        "status": describe_status(side, price, entry, lit),
        "sweep": sweep, "mss": mss, "lit": lit,
        "analysis_fa": build_analysis(side, (t4, t1, t15), mom, entry, sl, tp, pd, sweep, mss, lit, zone, rr),
    }


def _direction_diagnostics(data: Dict[str, Any], side: str, price: float, pen: float,
                          pd: Any) -> Dict[str, Any]:
    """Explain each ICT/LIT confirmation stage without weakening entry filters."""
    sweep = None
    sweep_tf = None
    for tf in ("15m", "5m"):
        try:
            candidate = detect_sweep(data[tf], side, 24, pen)
        except Exception:
            candidate = None
        if candidate:
            sweep, sweep_tf = candidate, tf
            break
    mss = None
    if sweep:
        for tf in (sweep_tf, "5m" if sweep_tf == "15m" else "15m"):
            try:
                mss = detect_displacement_mss(data[tf], side, sweep)
            except Exception:
                mss = None
            if mss:
                break
    lit = detect_lit_inducement(data["15m"], side, 24, pen) or detect_lit_inducement(data["5m"], side, 24, pen)
    try:
        zone_tf = str((mss or {}).get("tf") or "15m")
        zone = pick_ict_zone(data[zone_tf], side, price=price, mss=mss)
        if zone is None:
            other_tf = "5m" if zone_tf == "15m" else "15m"
            zone = pick_ict_zone(data[other_tf], side, price=price)
    except Exception:
        zone = None
    return {"side": side, "sweep": sweep, "sweep_tf": sweep_tf,
            "mss": mss, "lit": lit, "zone": zone,
            "pd_zone": (pd or {}).get("zone") if isinstance(pd, dict) else None,
            "fvg": (lit or {}).get("fvg")}


def _trend_fa(value: Any) -> str:
    return {"UP": "صعودی", "DOWN": "نزولی", "RANGE": "خنثی/رنج"}.get(trend_code(value), "نامشخص")


def _price_range(obj: Any) -> str:
    if not isinstance(obj, dict):
        return ""
    vals = [obj.get("low", obj.get("bottom")), obj.get("high", obj.get("top"))]
    if all(finite(v) and float(v) > 0 for v in vals):
        return f"{fmt_price(float(vals[0]))} تا {fmt_price(float(vals[1]))}"
    return ""


def build_full_diagnostics(raw: Dict[str, Any]) -> Dict[str, Any]:
    data, price = raw.get("D") or {}, float(raw.get("price") or 0)
    if not data or price <= 0:
        return {"diagnostic_error": "داده چندتایم‌فریمی در دسترس نیست"}
    trends = {tf: trend_code(data.get(tf, {}).get("trend", "-")) for tf in ("4h", "1h", "15m", "5m")}
    mom = candle_momentum(data)
    pd = premium_discount(data["15m"])
    pen = float((raw.get("prof") or {}).get("sweep_pen_atr", 0.06))
    dirs = {side: _direction_diagnostics(data, side, price, pen, pd) for side in ("LONG", "SHORT")}
    return {"trends_all": trends, "momentum": round(mom, 2), "pd": pd,
            "long_diag": dirs["LONG"], "short_diag": dirs["SHORT"],
            "source": raw.get("source", "LBank")}


def _diagnostic_lines(side: str, diag: Dict[str, Any]) -> List[str]:
    label = "سناریوی LONG" if side == "LONG" else "سناریوی SHORT"
    lit, sweep, mss, zone, fvg = (diag.get(k) for k in ("lit", "sweep", "mss", "zone", "fvg"))
    lines = [f"  ◦ <b>{label}</b>"]
    lines.append(f"  ◦ Sweep: {'تأیید' if (lit or sweep) else 'هنوز تأیید نشده'}" +
                 (f" ({(lit or {}).get('tf') or diag.get('sweep_tf')})" if (lit or sweep) else ""))
    lines.append(f"  ◦ Displacement/MSS: {'تأیید' if (lit or mss) else 'تأیید نشده'}" +
                 (f" ({(lit or {}).get('tf') or (mss or {}).get('tf', '?')})" if (lit or mss) else ""))
    lines.append(f"  ◦ LIT: {'تأیید ' + str(lit.get('quality', '')) if lit else 'کامل نشده'}")
    lines.append(f"  ◦ FVG: {_price_range(fvg) if fvg else 'معتبر/پس از جابه‌جایی شناسایی نشد'}")
    lines.append(f"  ◦ ناحیه ICT/OB: {zone.get('kind', 'شناسایی نشد') if isinstance(zone, dict) else 'شناسایی نشد'}" +
                 (f" | {_price_range(zone)}" if _price_range(zone) else ""))
    missing = []
    if not (lit or sweep): missing.append("Sweep نقدینگی")
    if not (lit or mss): missing.append("Displacement و MSS پس از Sweep")
    if not lit: missing.append("توالی کامل LIT")
    if not fvg: missing.append("FVG قابل استفاده")
    lines.append("  ◦ موارد باقی‌مانده: " + ("؛ ".join(missing) if missing else "توالی LIT تأیید شده؛ بررسی هندسه ورود و ریسک لازم است"))
    return lines


def compact_snapshot(raw: Dict[str, Any]) -> Dict[str, Any]:
    data = raw.get("D") or {}
    plan = evaluate_setup(raw) or {}
    sweep, lit = plan.get("sweep") or {}, plan.get("lit") or {}
    diagnostics = build_full_diagnostics(raw) if data else {"diagnostic_error": "داده تفصیلی در دسترس نیست"}
    trends = diagnostics.get("trends_all") or {tf: data.get(tf, {}).get("trend", "-") for tf in ("4h", "1h", "15m", "5m")}
    return {
        "symbol": raw["symbol"], "price": round(float(raw["price"]), 10),
        "source": raw.get("source", "LBank"),
        "trends": {tf: trends.get(tf, "-") for tf in ("4h", "1h", "15m")},
        "trends_all": trends, "momentum": diagnostics.get("momentum"),
        "pd_zone": (diagnostics.get("pd") or {}).get("zone") if isinstance(diagnostics.get("pd"), dict) else None,
        "long_diag": diagnostics.get("long_diag", {}), "short_diag": diagnostics.get("short_diag", {}),
        "has_setup": bool(plan), "side": plan.get("side"),
        "entry": round(float(plan["entry"]), 10) if plan.get("entry") is not None else None,
        "sl": round(float(plan["sl"]), 10) if plan.get("sl") is not None else None,
        "tp1": round(float(plan["tp1"]), 10) if plan.get("tp1") is not None else None,
        "status": plan.get("status"), "sweep_pool": sweep.get("pool_type"),
        "sweep_tf": sweep.get("tf"), "lit_tag": lit.get("tag"),
        "lit_quality": lit.get("quality"), "analysis_fa": plan.get("analysis_fa"),
        "last_seen_ts": int(time.time()),
    }


def diff_memory(previous: Optional[Dict[str, Any]], current: Dict[str, Any]) -> List[str]:
    if not previous:
        return ["ثبت اولیه در حافظه"]
    changes = []
    if previous.get("trends_all", previous.get("trends")) != current.get("trends_all", current.get("trends")):
        changes.append(f"تغییر روندها: {previous.get('trends')} ← {current.get('trends')}")
    if previous.get("has_setup") and not current.get("has_setup"):
        changes.append("ستاپ قبلی دیگر تایید نمی‌شود")
    elif not previous.get("has_setup") and current.get("has_setup"):
        changes.append(f"ستاپ جدید {current.get('side')} شکل گرفت")
    elif previous.get("has_setup") and current.get("has_setup"):
        for key, label in (("side", "جهت"), ("entry", "ورود"), ("sl", "حد ضرر"), ("tp1", "هدف")):
            if previous.get(key) != current.get(key):
                changes.append(f"{label} تغییر کرد")
    if current.get("lit_tag") and previous.get("lit_tag") != current.get("lit_tag"):
        changes.append(f"الگوی جدید: {current['lit_tag']}")
    return changes


def format_report(items: List[Dict[str, Any]], only_changed: bool = False) -> str:
    shown = [item for item in items if item["changes"] or not only_changed]
    active = sum(bool(item["curr"].get("has_setup")) for item in items)
    lines = [
        f"🧠 <b>گزارش جامع واچ‌لیست + ICT/SMC/LIT</b> — {local_now()} (ساعت ایران)",
        f"تحت نظر: <b>{len(items)}</b> | ستاپ تأییدشده: <b>{active}</b> | نمایش: <b>{len(shown)}</b>",
        "ℹ️ تحلیل بر اساس کندل‌های بسته‌شده است؛ این گزارش سفارش ثبت نمی‌کند.",
    ]
    if not shown:
        return "\n".join(lines + ["", "⏸ تغییر تازه‌ای ثبت نشد."])
    for item in shown:
        curr, changes = item["curr"], item["changes"]
        lines += ["", "━━━━━━━━━━━━━━━━━━",
                  f"📌 <b>{html.escape(curr['symbol'])}</b> | قیمت <code>{fmt_price(float(curr['price']))}</code>",
                  f"• منبع داده: {html.escape(str(curr.get('source', 'LBank')))}",
                  "• تغییرات حافظه: " + html.escape(" | ".join(changes or ["بدون تغییر"]))]
        trends = curr.get("trends_all") or curr.get("trends", {})
        lines.append("• روند چندتایم‌فریمی: " + " | ".join(
            f"{tf}: {_trend_fa(trends.get(tf, '-'))}" for tf in ("4h", "1h", "15m", "5m")))
        lines.append(f"• مومنتوم کوتاه‌مدت: {curr.get('momentum', 'نامشخص')} | ناحیه قیمت: {html.escape(str(curr.get('pd_zone') or 'نامشخص'))}")
        lines += _diagnostic_lines("LONG", curr.get("long_diag") or {})
        lines += _diagnostic_lines("SHORT", curr.get("short_diag") or {})
        if curr.get("has_setup"):
            side = "🟢 LONG" if curr["side"] == "LONG" else "🔴 SHORT"
            lines.append(f"• <b>وضعیت نهایی: {side}</b>")
            lines.append(f"• ورود: <code>{fmt_price(float(curr['entry']))}</code> | SL: <code>{fmt_price(float(curr['sl']))}</code> | TP1: <code>{fmt_price(float(curr['tp1']))}</code>")
            lines.append("• " + html.escape(str(curr.get("status", ""))))
            lines.append("• تحلیل: " + html.escape(str(curr.get("analysis_fa", ""))))
        else:
            lines.append("• <b>وضعیت نهایی: انتظار؛ ستاپ معاملاتی تأیید نشده است.</b>")
            lines.append("• علت: شروط کامل ورود، هندسه حدضرر/فاصله ورود و نسبت سود به ریسک هنوز هم‌زمان تأیید نشده‌اند؛ جزئیات مراحل بالا مشخص می‌کند کدام بخش ناقص است.")
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Watchlist scanner with multi-step LIT and JSON memory")
    parser.add_argument("--symbols", default="", help="Comma-separated symbols")
    parser.add_argument("--memory-file", default=DEFAULT_MEMORY_FILE)
    parser.add_argument("--only-changed", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")

    memory = load_memory(args.memory_file)
    stored = memory.setdefault("symbols", {})
    requested = [normalize_symbol(s) for s in args.symbols.split(",") if s.strip()]
    symbols = list(dict.fromkeys(requested)) if requested else (
        list(stored) if stored else [normalize_symbol(s) for s in DEFAULT_WATCHLIST.split(",") if s.strip()]
    )
    items = []
    for symbol in symbols:
        try:
            raw = analyze_with_futures(symbol)
            current = compact_snapshot(raw)
            changes = diff_memory(stored.get(symbol), current)
            items.append({"curr": current, "changes": changes})
            stored[symbol] = current
        except Exception as exc:
            log.exception("Analysis failed for %s", symbol)
            items.append({"curr": {
                "symbol": symbol, "price": 0.0, "source": "Futures unavailable — NO TRADE",
                "trends": {"4h": "-", "1h": "-", "15m": "-"},
                "has_setup": False, "analysis_fa": f"خطا در تحلیل: {exc}",
            }, "changes": [f"خطا: {exc}"]})
    memory["updated_at"] = int(time.time())
    save_memory(args.memory_file, memory)

    report = format_report(items, args.only_changed)
    write_report_file([to_plain(chunk) for chunk in split_message(report)])
    if args.dry_run:
        for chunk in split_message(report):
            print(chunk)
        return 0
    if not os.getenv("TELEGRAM_BOT_TOKEN", "").strip() or not os.getenv("TELEGRAM_CHAT_ID", "").strip():
        log.warning("Telegram credentials missing; report saved locally only")
        print("گزارش ساخته شد؛ توکن یا شناسه تلگرام تنظیم نشده است.")
        return 0
    if not send_telegram(report):
        log.error("Telegram send failed")
        return 1
    log.info("Telegram report sent")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
