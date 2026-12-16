#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
pro_trader_engine.py
--------------------
Dedicated structural market analyst for:
  1. Key Support & Resistance levels (clustered swings + reaction count + recency)
  2. Accumulation / Distribution / Trend phase detection
  3. LIT (Liquidity Inducement Trading) detection
  4. Active swing Fibonacci retracement & confluence levels
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Tuple


def _f(x: Any, default: float = 0.0) -> float:
    try:
        v = float(x)
        return v if math.isfinite(v) else default
    except (TypeError, ValueError):
        return default


def detect_key_sr_levels(
    highs: List[Tuple[int, float]],
    lows: List[Tuple[int, float]],
    closes: List[float],
    atr_val: float,
    price: float,
    max_levels: int = 4,
) -> Dict[str, List[Dict[str, Any]]]:
    """
    Build clustered Support and Resistance levels scored by touches,
    recency, and distance from current price.
    """
    n_bars = max(len(closes), 1)
    tol = max(atr_val * 0.35, price * 0.0015, 1e-9)

    raw_pts: List[Tuple[str, int, float]] = []
    for idx, val in highs:
        raw_pts.append(("R", idx, _f(val)))
    for idx, val in lows:
        raw_pts.append(("S", idx, _f(val)))

    clusters: List[Dict[str, Any]] = []
    for kind, idx, val in sorted(raw_pts, key=lambda x: x[2]):
        if val <= 0:
            continue
        placed = False
        for cl in clusters:
            if abs(cl["level"] - val) <= tol:
                w_old = cl["touches"]
                cl["level"] = (cl["level"] * w_old + val) / (w_old + 1)
                cl["touches"] += 1
                cl["last_idx"] = max(cl["last_idx"], idx)
                if kind == "R":
                    cl["r_count"] += 1
                else:
                    cl["s_count"] += 1
                placed = True
                break
        if not placed:
            clusters.append({
                "level": val,
                "touches": 1,
                "last_idx": idx,
                "r_count": 1 if kind == "R" else 0,
                "s_count": 1 if kind == "S" else 0,
            })

    supports: List[Dict[str, Any]] = []
    resistances: List[Dict[str, Any]] = []

    for cl in clusters:
        lvl = cl["level"]
        touches = cl["touches"]
        recency = cl["last_idx"] / n_bars  # 0..1 (closer to 1 is more recent)
        dist_pct = abs(price - lvl) / max(price, 1e-9) * 100.0
        strength = touches * 2.0 + recency * 3.0 - min(dist_pct, 5.0) * 0.3

        item = {
            "price": lvl,
            "touches": touches,
            "recency": round(recency, 2),
            "dist_pct": round(dist_pct, 2),
            "strength": round(strength, 2),
        }
        if lvl < price and cl["s_count"] >= cl["r_count"]:
            supports.append(item)
        elif lvl > price and cl["r_count"] >= cl["s_count"]:
            resistances.append(item)

    supports.sort(key=lambda x: (x["dist_pct"], -x["strength"]))
    resistances.sort(key=lambda x: (x["dist_pct"], -x["strength"]))

    return {
        "supports": supports[:max_levels],
        "resistances": resistances[:max_levels],
    }


def detect_market_phase(
    cs: Any,
    atr_val: float,
    highs: List[Tuple[int, float]],
    lows: List[Tuple[int, float]],
) -> Dict[str, Any]:
    """
    Classify market regime into ACCUMULATION, DISTRIBUTION, or TREND
    using recent range compression, wick rejection, and structure swings.
    """
    c, h, l, o = cs.c, cs.h, cs.l, cs.o
    n = len(c)
    if n < 25 or atr_val <= 0:
        return {"phase": "UNKNOWN", "label": "نامشخص", "range_high": None, "range_low": None}

    win_h = max(h[-24:])
    win_l = min(l[-24:])
    span = win_h - win_l
    last_c = c[-1]
    pos_in_box = ((last_c - win_l) / span * 100.0) if span > 0 else 50.0

    # Measure compression: narrow box relative to multi-candle ATR expansion
    compressed = span <= atr_val * 5.5

    # Count lower-wick rejections vs upper-wick rejections in last 16 bars
    low_rejects = 0
    high_rejects = 0
    for i in range(max(1, n - 16), n):
        rng = max(h[i] - l[i], 1e-9)
        body_hi = max(o[i], c[i])
        body_lo = min(o[i], c[i])
        lower_wick = body_lo - l[i]
        upper_wick = h[i] - body_hi
        if lower_wick > rng * 0.45 and c[i] >= o[i]:
            low_rejects += 1
        if upper_wick > rng * 0.45 and c[i] <= o[i]:
            high_rejects += 1

    last_hi = highs[-1][1] if highs else win_h
    last_lo = lows[-1][1] if lows else win_l

    if compressed and low_rejects >= high_rejects + 2 and pos_in_box <= 55.0:
        phase, label = "ACCUMULATION", "انباشت (Accumulation)"
    elif compressed and high_rejects >= low_rejects + 2 and pos_in_box >= 45.0:
        phase, label = "DISTRIBUTION", "توزیع (Distribution)"
    elif last_c > last_hi and pos_in_box > 60.0:
        phase, label = "TREND_UP", "روند صعودی"
    elif last_c < last_lo and pos_in_box < 40.0:
        phase, label = "TREND_DOWN", "روند نزولی"
    else:
        phase, label = "RANGE", "نوسان / رنج"

    return {
        "phase": phase,
        "label": label,
        "range_high": win_h,
        "range_low": win_l,
        "box_pos_pct": round(pos_in_box, 1),
    }


def detect_lit_setup(
    cs: Any,
    atr_val: float,
    side: str,
    lookback: int = 24,
) -> Optional[Dict[str, Any]]:
    """
    Detect Liquidity Inducement Trading (LIT) pattern:
    1) An inducement pivot (trap low/high) forms.
    2) Price sweeps beyond that inducement level and reclaims back inside structure.
    """
    c, h, l, o = cs.c, cs.h, cs.l, cs.o
    n = len(c)
    if n < 15 or atr_val <= 0:
        return None

    pen = atr_val * 0.06
    start = max(4, n - lookback)

    if side == "LONG":
        for j in range(n - 1, start - 1, -1):
            inducement_lvl = min(l[max(0, j - 7) : j])
            swept = l[j] < inducement_lvl - pen
            reclaimed = c[j] > inducement_lvl and c[j] > o[j]
            held = True if j == n - 1 else min(l[j + 1 :]) >= l[j] - atr_val * 0.1
            if swept and reclaimed and held:
                swing_hi = max(h[max(0, j - 8) : n])
                return {
                    "side": "LONG",
                    "inducement_level": inducement_lvl,
                    "sweep_extreme": l[j],
                    "reclaim_close": c[j],
                    "target_high": swing_hi,
                    "bar_age": n - 1 - j,
                }
    else:
        for j in range(n - 1, start - 1, -1):
            inducement_lvl = max(h[max(0, j - 7) : j])
            swept = h[j] > inducement_lvl + pen
            rejected = c[j] < inducement_lvl and c[j] < o[j]
            held = True if j == n - 1 else max(h[j + 1 :]) <= h[j] + atr_val * 0.1
            if swept and rejected and held:
                swing_lo = min(l[max(0, j - 8) : n])
                return {
                    "side": "SHORT",
                    "inducement_level": inducement_lvl,
                    "sweep_extreme": h[j],
                    "reclaim_close": c[j],
                    "target_low": swing_lo,
                    "bar_age": n - 1 - j,
                }

    return None


def compute_fib_levels(
    highs: List[Tuple[int, float]],
    lows: List[Tuple[int, float]],
    cs: Any,
    atr_val: float,
    price: float,
    lookback_bars: int = 100,
) -> Optional[Dict[str, Any]]:
    """
    Compute Fibonacci retracement levels from the dominant swing leg
    within the recent lookback window and identify proximity to current price.
    """
    n = len(cs.c)
    if n < 10 or atr_val <= 0 or price <= 0:
        return None

    cutoff = max(0, n - lookback_bars)
    recent_h = [(i, v) for i, v in highs if i >= cutoff]
    recent_l = [(i, v) for i, v in lows if i >= cutoff]

    if recent_h and recent_l:
        hi_idx, hi_val = max(recent_h, key=lambda x: x[1])
        lo_idx, lo_val = min(recent_l, key=lambda x: x[1])
    else:
        hi_val = max(cs.h[cutoff:])
        lo_val = min(cs.l[cutoff:])
        hi_idx = cs.h[cutoff:].index(hi_val) + cutoff
        lo_idx = cs.l[cutoff:].index(lo_val) + cutoff

    span = hi_val - lo_val
    if span < atr_val * 0.8:
        return None

    direction = "UP" if lo_idx < hi_idx else "DOWN"
    ratios = [0.236, 0.382, 0.5, 0.618, 0.705, 0.786]
    levels: Dict[str, float] = {}
    for r in ratios:
        # Retracement measured from swing high down or swing low up
        if direction == "UP":
            levels[f"{r:.3f}".rstrip("0").rstrip(".")] = round(hi_val - r * span, 8)
        else:
            levels[f"{r:.3f}".rstrip("0").rstrip(".")] = round(lo_val + r * span, 8)

    nearest_name = ""
    nearest_price = price
    nearest_dist_pct = 999.0
    for k, lv in levels.items():
        d_pct = abs(price - lv) / price * 100.0
        if d_pct < nearest_dist_pct:
            nearest_dist_pct = d_pct
            nearest_name = k
            nearest_price = lv

    return {
        "direction": direction,
        "swing_high": hi_val,
        "swing_low": lo_val,
        "levels": levels,
        "nearest_fib": nearest_name,
        "nearest_fib_price": nearest_price,
        "nearest_dist_pct": round(nearest_dist_pct, 2),
    }


def analyze_pro_structure(
    tf_name: str,
    d: Dict[str, Any],
    price: float,
) -> Dict[str, Any]:
    """Run S/R, Phase, LIT, and Fibonacci analysis for a single timeframe dict."""
    cs = d["cs"]
    atr_val = _f(d.get("atr"), price * 0.005)
    highs = d.get("highs") or []
    lows = d.get("lows") or []

    sr = detect_key_sr_levels(highs, lows, cs.c, atr_val, price)
    phase = detect_market_phase(cs, atr_val, highs, lows)
    lit_long = detect_lit_setup(cs, atr_val, "LONG")
    lit_short = detect_lit_setup(cs, atr_val, "SHORT")
    fib = compute_fib_levels(highs, lows, cs, atr_val, price)

    return {
        "tf": tf_name,
        "sr": sr,
        "phase": phase,
        "lit_long": lit_long,
        "lit_short": lit_short,
        "fib": fib,
    }
