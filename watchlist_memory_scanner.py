#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
watchlist_memory_scanner.py (structure-first, zero-fake-levels, evidence-driven)
---------------------------------------------------------------------------------
Analysis-only stateful watchlist scanner (NO order execution).
Evaluates both LONG and SHORT purely on observed chart evidence (LIT, Sweep,
MSS, ICT zones, wave position, momentum) without fabricating arbitrary levels
or boilerplate narratives.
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
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

from signal_scanner import (
    FEE_PCT,
    MAX_ENTRY_DIST_PCT,
    MAX_STOP_PCT,
    MIN_STOP_PCT,
    TREND_FA,
    Candles,
    analyze_symbol,
    build_tf,
    coin_volatility_profile,
    detect_displacement_mss,
    detect_sweep,
    fmt_price,
    ict_liquidity_pools,
    local_now,
    normalize_symbol,
    pick_ict_zone,
    premium_discount,
    send_telegram,
    split_message,
    write_report_file,
)
from sniper_filter import evaluate_sniper_gate, is_finite

log = logging.getLogger("watchlist_memory_scanner")

DEFAULT_MEMORY_FILE = os.getenv("WATCHLIST_MEMORY_FILE", "watchlist_memory.json")
DEFAULT_WATCHLIST = os.getenv(
    "WATCHLIST_SYMBOLS",
    "BTC_USDT,ETH_USDT,SOL_USDT,LTC_USDT,AGT_USDT,HYPE_USDT,XAUT_USDT,PAXG_USDT,ZEC_USDT",
)
LBANK_FUTURES_BASE = os.getenv("LBANK_FUTURES_BASE_URL", "https://fapi.lbkex.com").rstrip("/")
MIN_NET_RR = float(os.getenv("MIN_NET_RR", "1.60"))
MAX_SNIPER_ENTRY_DIST_PCT = float(os.getenv("MAX_SNIPER_ENTRY_DIST_PCT", "1.20"))

FUTURES_TF_MAP = {
    "5m": ("5m", 300),
    "15m": ("15m", 900),
    "1h": ("1h", 3600),
    "4h": ("4h", 14400),
}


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


def _fetch_futures_klines(symbol: str, tf: str, size: int = 200) -> Optional[Candles]:
    interval, sec = FUTURES_TF_MAP[tf]
    contract = symbol.replace("_", "").lower()
    urls = [
        f"{LBANK_FUTURES_BASE}/fapi/v1/klines?symbol={urllib.parse.quote(contract)}&interval={interval}&limit={size}",
        f"{LBANK_FUTURES_BASE}/fapi/v1/kline?symbol={urllib.parse.quote(contract)}&type={interval}&size={size}",
    ]
    for url in urls:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "watchlist-trader/4.0-evidence"})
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
        except (urllib.error.URLError, TimeoutError, ValueError, KeyError, TypeError, json.JSONDecodeError):
            continue
    return None


def _analyze_with_futures_preference(symbol: str) -> Dict[str, Any]:
    f_candles: Dict[str, Optional[Candles]] = {
        tf: _fetch_futures_klines(symbol, tf) for tf in ("4h", "1h", "15m", "5m")
    }
    if not all(f_candles.values()):
        base_raw = analyze_symbol(symbol)
        base_raw["source"] = "اسکنر پایه (LBank)"
        return base_raw

    D = {tf: build_tf(f_candles[tf], tf) for tf in ("4h", "1h", "15m", "5m") if f_candles[tf]}
    price = float(D["5m"]["close"])
    close_15m = float(D["15m"]["close"])

    if not is_finite(price) or price <= 0 or abs(price - close_15m) / max(close_15m, 1e-12) > 0.03:
        base_raw = analyze_symbol(symbol)
        base_raw["source"] = "اسکنر پایه (LBank)"
        return base_raw

    prof = coin_volatility_profile(D, price)
    liq = ict_liquidity_pools(D["15m"], price)
    return {
        "symbol": symbol,
        "price": price,
        "D": D,
        "plan": None,
        "liq": liq,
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
        a = max(float(d["atr"]), 1e-12)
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
    """
    Build entry and stop-loss strictly from real chart structures (zone, sweep, LIT).
    Returns (entry, sl, risk_pct, entry_basis) or None if no real structural anchor exists.
    """
    entry: Optional[float] = None
    entry_basis = ""

    if zone and is_finite(zone.get("bottom")) and is_finite(zone.get("top")):
        z_bot = float(zone["bottom"])
        z_top = float(zone["top"])
        if z_top > z_bot:
            if z_bot <= price <= z_top:
                entry = price
                entry_basis = f"داخل زون {zone['kind']} ({zone['tf']})"
            elif side == "SHORT" and z_bot >= price:
                cand = z_bot + 0.25 * (z_top - z_bot)
                if abs(cand - price) / price * 100.0 <= MAX_SNIPER_ENTRY_DIST_PCT:
                    entry = cand
                    entry_basis = f"زون عرضه {zone['kind']} ({zone['tf']})"
            elif side == "LONG" and z_top <= price:
                cand = z_top - 0.25 * (z_top - z_bot)
                if abs(cand - price) / price * 100.0 <= MAX_SNIPER_ENTRY_DIST_PCT:
                    entry = cand
                    entry_basis = f"زون تقاضا {zone['kind']} ({zone['tf']})"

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
        if zone and is_finite(zone.get("top")):
            anchors.append(float(zone["top"]) + buf_atr * atr15)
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
        if zone and is_finite(zone.get("bottom")):
            anchors_l.append(float(zone["bottom"]) - buf_atr * atr15)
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


def _build_multi_targets(
    side: str,
    entry: float,
    risk_pct: float,
    liq: Dict[str, Any],
) -> Tuple[float, float, Optional[float], Optional[float], Optional[float], Optional[float]]:
    cost = 2.0 * FEE_PCT
    if side == "SHORT":
        tp1 = entry * (1.0 - max(1.05, 1.95 * risk_pct) / 100.0)
        tp2 = entry * (1.0 - max(1.65, 2.95 * risk_pct) / 100.0)
        ssl = liq.get("ssl")
        if ssl and is_finite(ssl) and float(ssl) < tp2 * 0.998:
            tp3: Optional[float] = float(ssl)
        else:
            tp3 = entry * (1.0 - max(2.40, 4.20 * risk_pct) / 100.0)
    else:
        tp1 = entry * (1.0 + max(1.05, 1.95 * risk_pct) / 100.0)
        tp2 = entry * (1.0 + max(1.65, 2.95 * risk_pct) / 100.0)
        bsl = liq.get("bsl")
        if bsl and is_finite(bsl) and float(bsl) > tp2 * 1.002:
            tp3 = float(bsl)
        else:
            tp3 = entry * (1.0 + max(2.40, 4.20 * risk_pct) / 100.0)

    def _rr(tp: Optional[float]) -> Optional[float]:
        if tp is None or not is_finite(tp) or entry <= 0:
            return None
        dist = abs(tp - entry) / entry * 100.0
        return (dist - cost) / max(0.1, risk_pct + cost)

    return tp1, tp2, tp3, _rr(tp1), _rr(tp2), _rr(tp3)


def _describe_action_status(
    side: str,
    price: float,
    entry: float,
    entry_basis: str,
) -> str:
    diff_pct = (entry - price) / price * 100.0
    if abs(diff_pct) <= 0.12:
        return f"قیمت در محدوده {entry_basis} است؛ پس از بسته شدن کندل تایید در جهت {side} بررسی شود."
    if side == "SHORT":
        if diff_pct > 0:
            return f"منتظر بازگشت قیمت به {entry_basis} ({fmt_price(entry)} | +{diff_pct:.2f}%) و رد شدن با کندل نزولی بمانید."
        return f"قیمت {abs(diff_pct):.2f}% پایین‌تر از سطح {fmt_price(entry)} حرکت کرده؛ ورود تعقیبی ممنوع است."
    if diff_pct < 0:
        return f"منتظر اصلاح قیمت به {entry_basis} ({fmt_price(entry)} | {diff_pct:.2f}%) و تایید کندل صعودی بمانید."
    return f"قیمت {diff_pct:.2f}% پایین‌تر از سطح {fmt_price(entry)} قرار دارد؛ بدون بازگشت و تایید وارد نشوید."


def _build_evidence_analysis(
    side: str,
    t4: str,
    t1: str,
    t15: str,
    mom: float,
    entry: float,
    entry_basis: str,
    sl: float,
    tp1: float,
    tp2: Optional[float],
    tp3: Optional[float],
    pd_: Optional[Dict[str, Any]],
    sweep_obj: Optional[Dict[str, Any]],
    mss_obj: Optional[Dict[str, Any]],
    lit_obj: Optional[Dict[str, Any]],
    rr1: float,
    sniper_score: float,
) -> str:
    side_fa = "LONG" if side == "LONG" else "SHORT"
    tr_summary = f"4H:{TREND_FA.get(t4, t4)}، 1H:{TREND_FA.get(t1, t1)}، 15m:{TREND_FA.get(t15, t15)}"
    evidence: List[str] = []
    if lit_obj:
        evidence.append(f"LIT در {lit_obj['tf']} روی {fmt_price(float(lit_obj['inducement_level']))}")
    if sweep_obj:
        evidence.append(f"سوئیپ {sweep_obj['pool_type']} در {sweep_obj['tf']}")
    if mss_obj:
        evidence.append(f"MSS در {mss_obj['tf']}")

    ev_txt = "، ".join(evidence) if evidence else "محرک محدود"
    pd_txt = (
        f"موقعیت موج: {pd_.get('zone', '')} ({float(pd_['pos']):.0f}%)."
        if pd_ and is_finite(pd_.get("pos"))
        else ""
    )
    tps = f"TP1={fmt_price(tp1)} (RR {rr1:.2f})"
    if tp2 and is_finite(tp2):
        tps += f"، TP2={fmt_price(tp2)}"
    if tp3 and is_finite(tp3):
        tps += f"، TP3={fmt_price(tp3)}"

    inv = f"ابطال با کلوز فراتر از SL ({fmt_price(sl)})."
    return (
        f"جهت {side_fa} با امتیاز {sniper_score:.1f} | روند {tr_summary} | مومنتوم {mom:+.2f} | "
        f"شواهد: {ev_txt}. {pd_txt} سطح ورود بر اساس {entry_basis}: {fmt_price(entry)}، "
        f"SL: {fmt_price(sl)}، {tps}. {inv}"
    ).strip()


def _transparent_watch_note(raw: Dict[str, Any], plan: Optional[Dict[str, Any]]) -> str:
    """Strictly factual per-coin observation explaining either the active setup or why no setup is emitted."""
    if plan and plan.get("analysis_fa"):
        return str(plan["analysis_fa"])

    D = raw["D"]
    price = float(raw.get("price", 0.0))
    t4 = D["4h"]["trend"]
    t1 = D["1h"]["trend"]
    t15 = D["15m"]["trend"]
    mom = _candle_momentum(D)
    pd_ = premium_discount(D, price)
    prof = raw.get("prof", {})
    pen = float(prof.get("sweep_pen_atr", 0.06))

    found_signals: List[str] = []
    for s_name in ("LONG", "SHORT"):
        sw = detect_sweep(D["15m"], s_name, 24, pen) or detect_sweep(D["5m"], s_name, 24, pen)
        lt = detect_lit_inducement(D["15m"], s_name, 20, pen) or detect_lit_inducement(D["5m"], s_name, 20, pen)
        ms = detect_displacement_mss(D["15m"], s_name, sw) or detect_displacement_mss(D["5m"], s_name, sw)
        parts_s = []
        if lt:
            parts_s.append(f"LIT({lt['tf']})")
        if sw:
            parts_s.append(f"Sweep {sw['pool_type']}({sw['tf']})")
        if ms:
            parts_s.append(f"MSS({ms['tf']})")
        if parts_s:
            found_signals.append(f"{s_name}: " + "+".join(parts_s))

    tr_txt = f"4H:{TREND_FA.get(t4, t4)} / 1H:{TREND_FA.get(t1, t1)} / 15m:{TREND_FA.get(t15, t15)}"
    pd_part = f" | ناحیه موج: {pd_.get('zone', '')} ({float(pd_['pos']):.0f}%)" if pd_ and is_finite(pd_.get("pos")) else ""
    sig_part = f"شواهد دیده‌شده: {' ; '.join(found_signals)}." if found_signals else "سوئیپ، LIT یا MSS فعالِ قابل‌اتکا در بازه فعلی ثبت نشده است."

    return (
        f"روند {tr_txt} | مومنتوم {mom:+.2f}{pd_part}. {sig_part} "
        f"به دلیل نبود همگرایی کامل ساختاری/نقطه ورود واقعی یا RR کافی، ورود صادر نشده است."
    )


def _valid_entry_geometry(side: str, price: float, entry: float, sl: float, tp1: float) -> bool:
    if not all(is_finite(x) and float(x) > 0 for x in (price, entry, sl, tp1)):
        return False
    if abs(entry - price) / price * 100.0 > MAX_ENTRY_DIST_PCT:
        return False
    if side == "SHORT":
        return entry >= price * 0.996 and sl > entry and tp1 < entry
    return entry <= price * 1.004 and sl < entry and tp1 > entry


def _evaluate_direction_candidate(
    side: str,
    D: Dict[str, Any],
    price: float,
    prof: Dict[str, Any],
    liq: Dict[str, Any],
    mom: float,
    pd_: Optional[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    t4 = D["4h"]["trend"]
    t1 = D["1h"]["trend"]
    t15 = D["15m"]["trend"]

    if side == "SHORT":
        if mom > -0.65 or (t4 == "UP" and t1 == "UP"):
            return None
    else:
        if mom < 0.65 or (t4 == "DOWN" and t1 == "DOWN"):
            return None

    pen = float(prof.get("sweep_pen_atr", 0.06))
    buf_atr = float(prof.get("sl_buf_atr", 0.40))
    atr15 = max(float(D["15m"]["atr"]), price * 1e-4)

    lit_obj = detect_lit_inducement(D["15m"], side, 20, pen) or detect_lit_inducement(D["5m"], side, 20, pen)
    sweep_obj = detect_sweep(D["15m"], side, 24, pen) or detect_sweep(D["5m"], side, 24, pen)
    mss_obj = detect_displacement_mss(D["15m"], side, sweep_obj) or detect_displacement_mss(D["5m"], side, sweep_obj)
    zone = pick_ict_zone([D["15m"], D["5m"]], side, price)

    # Require real structural trigger (sweep, LIT, or MSS) rather than momentum alone
    if not (lit_obj or sweep_obj or mss_obj):
        return None

    geom = _structural_entry_and_sl(side, price, atr15, buf_atr, zone, sweep_obj, lit_obj)
    if not geom:
        return None
    entry, sl, risk_pct, entry_basis = geom

    tp1, tp2, tp3, rr1, rr2, rr3 = _build_multi_targets(side, entry, risk_pct, liq)
    if rr1 is None or rr1 < MIN_NET_RR:
        return None
    if not _valid_entry_geometry(side, price, entry, sl, tp1):
        return None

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
        pd_=pd_,
        has_sweep=bool(sweep_obj),
        has_mss=bool(mss_obj),
        has_lit=bool(lit_obj),
        has_zone=bool(zone),
        max_entry_dist_pct=MAX_SNIPER_ENTRY_DIST_PCT,
    )
    if not gate["passed"]:
        return None

    status = _describe_action_status(side, price, entry, entry_basis)
    analysis_fa = _build_evidence_analysis(
        side,
        t4,
        t1,
        t15,
        mom,
        entry,
        entry_basis,
        sl,
        tp1,
        tp2,
        tp3,
        pd_,
        sweep_obj,
        mss_obj,
        lit_obj,
        rr1,
        gate["quality_score"],
    )
    return {
        "side": side,
        "entry": entry,
        "sl": sl,
        "tp1": tp1,
        "tp2": tp2,
        "tp3": tp3,
        "rr1": rr1,
        "rr2": rr2,
        "rr3": rr3,
        "status": status,
        "sweep": sweep_obj,
        "mss": mss_obj,
        "lit": lit_obj,
        "sniper_score": gate["quality_score"],
        "analysis_fa": analysis_fa,
    }


def _evaluate_setup(raw: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Evaluate both LONG and SHORT symmetrically and pick the higher-quality valid setup."""
    D = raw["D"]
    price = float(raw["price"])
    if not is_finite(price) or price <= 0:
        return None

    prof = raw.get("prof", {})
    liq = raw.get("liq") or {}
    mom = _candle_momentum(D)
    pd_ = premium_discount(D, price)

    candidates: List[Dict[str, Any]] = []
    for side in ("LONG", "SHORT"):
        cand = _evaluate_direction_candidate(side, D, price, prof, liq, mom, pd_)
        if cand:
            candidates.append(cand)

    if not candidates:
        return None

    candidates.sort(key=lambda c: (float(c.get("sniper_score", 0.0)), float(c.get("rr1", 0.0))), reverse=True)
    return candidates[0]


def _compact_snapshot(r: Dict[str, Any]) -> Dict[str, Any]:
    D = r["D"]
    plan = _evaluate_setup(r)
    sweep = (plan or {}).get("sweep") or {}
    lit = (plan or {}).get("lit") or {}
    transparent_note = _transparent_watch_note(r, plan)
    return {
        "symbol": r["symbol"],
        "price": round(float(r["price"]), 8),
        "source": r.get("source", "LBank"),
        "trends": {
            "4h": D["4h"]["trend"],
            "1h": D["1h"]["trend"],
            "15m": D["15m"]["trend"],
        },
        "has_setup": bool(plan),
        "side": plan.get("side") if plan else None,
        "entry": round(float(plan["entry"]), 8) if plan and plan.get("entry") is not None else None,
        "sl": round(float(plan["sl"]), 8) if plan and plan.get("sl") is not None else None,
        "tp1": round(float(plan["tp1"]), 8) if plan and plan.get("tp1") is not None else None,
        "tp2": round(float(plan["tp2"]), 8) if plan and plan.get("tp2") is not None else None,
        "tp3": round(float(plan["tp3"]), 8) if plan and plan.get("tp3") is not None else None,
        "rr1": round(float(plan["rr1"]), 2) if plan and plan.get("rr1") is not None else None,
        "status": plan.get("status") if plan else None,
        "sweep_pool": sweep.get("pool_type"),
        "sweep_tf": sweep.get("tf"),
        "lit_tag": lit.get("tag"),
        "sniper_score": plan.get("sniper_score", 0.0) if plan else 0.0,
        "analysis_fa": transparent_note,
        "last_seen_ts": int(time.time()),
    }


def _diff_with_memory(
    prev: Optional[Dict[str, Any]], curr: Dict[str, Any]
) -> List[str]:
    if not prev:
        return ["ثبت اولیه در حافظه"]

    changes: List[str] = []
    if prev.get("trends") != curr.get("trends"):
        t_old = prev.get("trends") or {}
        t_new = curr.get("trends") or {}
        changes.append(
            f"روند (4h/1h/15m): "
            f"{t_old.get('4h')}/{t_old.get('1h')}/{t_old.get('15m')} → "
            f"{t_new.get('4h')}/{t_new.get('1h')}/{t_new.get('15m')}"
        )

    if prev.get("has_setup") and not curr.get("has_setup"):
        changes.append("ستاپ قبلی فیلتر/لغو شد (شرایط ساختاری کامل نیست)")
    elif not prev.get("has_setup") and curr.get("has_setup"):
        changes.append(f"ستاپ تاییدشده جدید {curr.get('side')} ثبت شد")
    elif prev.get("has_setup") and curr.get("has_setup"):
        if prev.get("side") != curr.get("side"):
            changes.append(f"تغییر جهت از {prev.get('side')} به {curr.get('side')}")
        if prev.get("entry") != curr.get("entry"):
            changes.append(
                f"ورود: {fmt_price(float(prev['entry']))} → {fmt_price(float(curr['entry']))}"
            )
        if prev.get("sl") != curr.get("sl"):
            changes.append(
                f"حد ضرر: {fmt_price(float(prev['sl']))} → {fmt_price(float(curr['sl']))}"
            )
        if prev.get("status") != curr.get("status"):
            changes.append(f"وضعیت اقدام: {prev.get('status')} → {curr.get('status')}")

    prev_sw = (prev.get("sweep_pool"), prev.get("sweep_tf"))
    curr_sw = (curr.get("sweep_pool"), curr.get("sweep_tf"))
    if curr.get("sweep_pool") and prev_sw != curr_sw:
        changes.append(f"سوئیپ جدید: {curr.get('sweep_pool')} ({curr.get('sweep_tf')})")

    if curr.get("lit_tag") and prev.get("lit_tag") != curr.get("lit_tag"):
        changes.append(f"الگوی LIT جدید: {curr.get('lit_tag')}")

    return changes


def format_memory_report(
    items: List[Dict[str, Any]],
    only_changed: bool = False,
) -> str:
    shown = [x for x in items if (x["changes"] or not only_changed)]
    active_count = sum(1 for x in items if x["curr"].get("has_setup"))
    lines: List[str] = [
        f"🎯 <b>گزارش تحلیلی واچ‌لیست + LIT (5m/15m/1H/4H)</b> — {local_now()}",
        f"تحت نظر: <b>{len(items)}</b> | ستاپ تاییدشده: <b>{active_count}</b> | حداقل RR خالص: <b>{MIN_NET_RR:.2f}</b>",
    ]

    if not shown:
        lines.append("")
        lines.append("⏸ در این نوبت تغییر جدیدی در ارزهای حافظه ثبت نشد.")
        return "\n".join(lines)

    for item in shown:
        curr = item["curr"]
        changes = item["changes"]
        sym = html.escape(curr["symbol"])
        px = fmt_price(float(curr["price"]))
        tr = curr["trends"]
        tr_txt = f"4H:{tr['4h']} | 1H:{tr['1h']} | 15m:{tr['15m']}"

        lines.append("")
        lines.append(f"📌 <b>{sym}</b> | قیمت: <code>{px}</code> | {html.escape(tr_txt)}")

        if changes:
            lines.append("• تغییر نسبت به قبل: " + html.escape(" | ".join(changes)))
        else:
            lines.append("• تغییر نسبت به قبل: بدون تغییر")

        if curr.get("has_setup"):
            side_badge = "🟢 LONG" if curr.get("side") == "LONG" else "🔴 SHORT"
            lit_badge = f" | ⚡ {html.escape(str(curr['lit_tag']))}" if curr.get("lit_tag") else ""
            rr_txt = f" (RR {float(curr['rr1']):.2f})" if curr.get("rr1") is not None else ""
            tp2_txt = f" | TP2: <code>{fmt_price(float(curr['tp2']))}</code>" if curr.get("tp2") is not None else ""
            tp3_txt = f" | TP3: <code>{fmt_price(float(curr['tp3']))}</code>" if curr.get("tp3") is not None else ""
            lines.append(
                f"• جهت و سطوح: <b>{side_badge}</b>{lit_badge} | "
                f"ورود: <code>{fmt_price(float(curr['entry']))}</code> | "
                f"SL: <code>{fmt_price(float(curr['sl']))}</code> | "
                f"TP1: <code>{fmt_price(float(curr['tp1']))}</code>{rr_txt}{tp2_txt}{tp3_txt}"
            )
            lines.append(f"• وضعیت اقدام: {html.escape(str(curr['status']))}")
            lines.append(f"• تحلیل: {html.escape(str(curr['analysis_fa']))}")
        else:
            lines.append("• جهت و سطوح: بدون ستاپ تاییدشده")
            lines.append("• وضعیت اقدام: بدون ورود؛ منتظر شکل‌گیری شواهد ساختاری معتبر بمانید")
            if curr.get("analysis_fa"):
                lines.append(f"• تحلیل: {html.escape(str(curr['analysis_fa']))}")

    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Evidence-driven watchlist scanner with persistent JSON memory")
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

    cli_symbols = [normalize_symbol(s) for s in args.symbols.split(",") if s.strip()]
    if cli_symbols:
        symbols = list(dict.fromkeys(cli_symbols))
    elif stored_symbols:
        symbols = list(stored_symbols.keys())
    else:
        symbols = [normalize_symbol(s) for s in DEFAULT_WATCHLIST.split(",") if s.strip()]

    analyzed_items: List[Dict[str, Any]] = []
    for sym in symbols:
        try:
            raw = _analyze_with_futures_preference(sym)
            curr = _compact_snapshot(raw)
            prev = stored_symbols.get(sym)
            changes = _diff_with_memory(prev, curr)
            analyzed_items.append({"prev": prev, "curr": curr, "changes": changes})
            stored_symbols[sym] = curr
        except Exception as exc:
            log.exception("failed analyzing %s", sym)
            analyzed_items.append(
                {
                    "prev": stored_symbols.get(sym),
                    "curr": {
                        "symbol": sym,
                        "price": 0.0,
                        "trends": {"4h": "-", "1h": "-", "15m": "-"},
                        "has_setup": False,
                        "analysis_fa": f"خطا در دریافت داده: {exc}",
                    },
                    "changes": [f"خطا: {exc}"],
                }
            )

    memory["updated_at"] = int(time.time())
    save_memory(args.memory_file, memory)

    report = format_memory_report(analyzed_items, only_changed=args.only_changed)
    outbox: List[str] = []
    for chunk in split_message(report):
        outbox.append(to_plain(chunk))
    write_report_file(outbox)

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
