#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Safer structural analyst for the LBank ICT/SMC scanner.

Drop-in replacement for the existing pro_trader_engine.py.
Public function signatures and return keys are kept compatible.
This module is analysis-only; it does not place orders.
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Tuple

Pivot = Tuple[int, float]


def _f(x: Any, default: float = 0.0) -> float:
    try:
        v = float(x)
        return v if math.isfinite(v) else default
    except (TypeError, ValueError):
        return default


def _valid_pivots(points: List[Pivot], n: int) -> List[Pivot]:
    out: List[Pivot] = []
    for item in points or []:
        try:
            i, v = int(item[0]), _f(item[1], -1.0)
        except (TypeError, ValueError, IndexError):
            continue
        if 0 <= i < n and v > 0:
            out.append((i, v))
    return sorted(set(out), key=lambda x: x[0])


def _cluster_points(points: List[Pivot], tol: float, kind: str, n: int) -> List[Dict[str, Any]]:
    """Cluster pivots of one type only; support and resistance never mix."""
    clusters: List[Dict[str, Any]] = []
    for idx, val in sorted(points, key=lambda x: x[1]):
        hit = None
        for cl in clusters:
            if abs(cl["level"] - val) <= tol:
                hit = cl
                break
        if hit is None:
            clusters.append({"level": val, "touches": 1, "last_idx": idx, "first_idx": idx})
        else:
            count = hit["touches"]
            hit["level"] = (hit["level"] * count + val) / (count + 1)
            hit["touches"] = count + 1
            hit["last_idx"] = max(hit["last_idx"], idx)
            hit["first_idx"] = min(hit["first_idx"], idx)
    for cl in clusters:
        cl["kind"] = kind
        cl["recency"] = cl["last_idx"] / max(n - 1, 1)
    return clusters


def detect_key_sr_levels(
    highs: List[Pivot], lows: List[Pivot], closes: List[float],
    atr_val: float, price: float, max_levels: int = 4,
) -> Dict[str, List[Dict[str, Any]]]:
    """Return separately clustered supports/resistances with transparent scores."""
    n = max(len(closes), 1)
    price = _f(price)
    if price <= 0:
        return {"supports": [], "resistances": []}
    tol = max(_f(atr_val) * 0.35, price * 0.0015, 1e-9)
    hs, ls = _valid_pivots(highs, n), _valid_pivots(lows, n)
    supports: List[Dict[str, Any]] = []
    resistances: List[Dict[str, Any]] = []

    for kind, pivots in (("S", ls), ("R", hs)):
        for cl in _cluster_points(pivots, tol, kind, n):
            lvl = cl["level"]
            # Keep only levels on the correct side of the current market.
            if kind == "S" and lvl >= price:
                continue
            if kind == "R" and lvl <= price:
                continue
            dist_pct = abs(price - lvl) / price * 100.0
            strength = cl["touches"] * 2.0 + cl["recency"] * 3.0 - min(dist_pct, 5.0) * 0.3
            item = {
                "price": round(lvl, 10), "touches": cl["touches"],
                "recency": round(cl["recency"], 3),
                "dist_pct": round(dist_pct, 3),
                "strength": round(strength, 2),
                "kind": "SUPPORT" if kind == "S" else "RESISTANCE",
            }
            (supports if kind == "S" else resistances).append(item)

    supports.sort(key=lambda x: (x["dist_pct"], -x["strength"]))
    resistances.sort(key=lambda x: (x["dist_pct"], -x["strength"]))
    return {"supports": supports[:max(1, max_levels)], "resistances": resistances[:max(1, max_levels)]}


def detect_market_phase(
    cs: Any, atr_val: float, highs: List[Pivot], lows: List[Pivot],
) -> Dict[str, Any]:
    """Conservative regime label; wick/range evidence alone is not called accumulation."""
    c, h, l, o = cs.c, cs.h, cs.l, cs.o
    n = len(c)
    a = _f(atr_val)
    if n < 25 or a <= 0:
        return {"phase": "UNKNOWN", "label": "نامشخص", "range_high": None, "range_low": None}

    win_h, win_l = max(h[-24:]), min(l[-24:])
    span = win_h - win_l
    last_c = c[-1]
    pos = ((last_c - win_l) / span * 100.0) if span > 0 else 50.0
    compressed = span <= a * 5.5

    low_rejects = high_rejects = 0
    for i in range(max(0, n - 16), n):
        rng = max(h[i] - l[i], 1e-12)
        body_hi, body_lo = max(o[i], c[i]), min(o[i], c[i])
        if body_lo - l[i] > rng * 0.45 and c[i] >= o[i]:
            low_rejects += 1
        if h[i] - body_hi > rng * 0.45 and c[i] <= o[i]:
            high_rejects += 1

    hs, ls = _valid_pivots(highs, n), _valid_pivots(lows, n)
    last_hi = hs[-1][1] if hs else win_h
    last_lo = ls[-1][1] if ls else win_l
    # Require actual structure evidence before assigning accumulation/distribution.
    recent_higher_lows = len(ls) >= 2 and ls[-1][1] > ls[-2][1]
    recent_lower_highs = len(hs) >= 2 and hs[-1][1] < hs[-2][1]

    if compressed and low_rejects >= high_rejects + 2 and pos <= 55 and recent_higher_lows:
        phase, label = "ACCUMULATION", "انباشت احتمالی (نیازمند شکست تأییدی)"
    elif compressed and high_rejects >= low_rejects + 2 and pos >= 45 and recent_lower_highs:
        phase, label = "DISTRIBUTION", "توزیع احتمالی (نیازمند شکست تأییدی)"
    elif last_c > last_hi + 0.05 * a and pos > 60:
        phase, label = "TREND_UP", "روند صعودی"
    elif last_c < last_lo - 0.05 * a and pos < 40:
        phase, label = "TREND_DOWN", "روند نزولی"
    else:
        phase, label = "RANGE", "نوسان / رنج"

    return {
        "phase": phase, "label": label, "range_high": win_h,
        "range_low": win_l, "box_pos_pct": round(pos, 1),
        "compressed": compressed, "lower_wick_rejections": low_rejects,
        "upper_wick_rejections": high_rejects,
    }


def detect_lit_setup(
    cs: Any, atr_val: float, side: str, lookback: int = 24,
) -> Optional[Dict[str, Any]]:
    """Detect a swept/reclaimed inducement level only after at least one later bar.

    The last candle is not treated as 'held' because no subsequent candle exists
    to validate that the sweep held. Input candles should be closed candles.
    """
    c, h, l, o = cs.c, cs.h, cs.l, cs.o
    n, a = len(c), _f(atr_val)
    if n < 16 or a <= 0 or side not in ("LONG", "SHORT"):
        return None
    pen = a * 0.06
    start = max(4, n - max(2, lookback))

    for j in range(n - 2, start - 1, -1):  # j <= n-2: require a later bar
        prior_lo = l[max(0, j - 7):j]
        prior_hi = h[max(0, j - 7):j]
        if not prior_lo or not prior_hi:
            continue
        if side == "LONG":
            level = min(prior_lo)
            swept = l[j] < level - pen
            reclaimed = c[j] > level and c[j] > o[j]
            held = min(l[j + 1:n]) >= l[j] - a * 0.10
            if swept and reclaimed and held:
                target = max(h[max(0, j - 8):n])
                return {"side": "LONG", "inducement_level": level,
                        "sweep_extreme": l[j], "reclaim_close": c[j],
                        "target_high": target, "bar_age": n - 1 - j,
                        "confirmed": True, "confirmation_bars": n - 1 - j}
        else:
            level = max(prior_hi)
            swept = h[j] > level + pen
            rejected = c[j] < level and c[j] < o[j]
            held = max(h[j + 1:n]) <= h[j] + a * 0.10
            if swept and rejected and held:
                target = min(l[max(0, j - 8):n])
                return {"side": "SHORT", "inducement_level": level,
                        "sweep_extreme": h[j], "reclaim_close": c[j],
                        "target_low": target, "bar_age": n - 1 - j,
                        "confirmed": True, "confirmation_bars": n - 1 - j}
    return None


def _select_active_leg(
    highs: List[Pivot], lows: List[Pivot], n: int, cutoff: int, min_span: float,
) -> Optional[Dict[str, Any]]:
    """Choose the most recent chronological alternating pivot leg, not unrelated extremes."""
    pivots: List[Tuple[int, str, float]] = []
    pivots.extend((i, "H", v) for i, v in highs if i >= cutoff)
    pivots.extend((i, "L", v) for i, v in lows if i >= cutoff)
    pivots.sort(key=lambda x: x[0])
    # Collapse consecutive same-type pivots to the more extreme one.
    clean: List[Tuple[int, str, float]] = []
    for p in pivots:
        if clean and clean[-1][1] == p[1]:
            old = clean[-1]
            if (p[2] > old[2]) if p[1] == "H" else (p[2] < old[2]):
                clean[-1] = p
        else:
            clean.append(p)
    # Walk backwards; the latest valid, sufficiently large completed impulse wins.
    for a, b in zip(reversed(clean[:-1]), reversed(clean[1:])):
        if a[1] == b[1]:
            continue
        lo = min(a[2], b[2]); hi = max(a[2], b[2]); diff = hi - lo
        if diff < min_span:
            continue
        if a[1] == "L" and b[1] == "H":
            return {"direction": "UP", "low_idx": a[0], "high_idx": b[0],
                    "swing_low": a[2], "swing_high": b[2], "span": diff}
        if a[1] == "H" and b[1] == "L":
            return {"direction": "DOWN", "high_idx": a[0], "low_idx": b[0],
                    "swing_high": a[2], "swing_low": b[2], "span": diff}
    return None


def compute_fib_levels(
    highs: List[Pivot], lows: List[Pivot], cs: Any, atr_val: float,
    price: float, lookback_bars: int = 100,
) -> Optional[Dict[str, Any]]:
    """Compute retracements from the latest valid alternating impulse leg."""
    n = len(cs.c)
    a, price = _f(atr_val), _f(price)
    if n < 10 or a <= 0 or price <= 0:
        return None
    cutoff = max(0, n - max(10, lookback_bars))
    hs, ls = _valid_pivots(highs, n), _valid_pivots(lows, n)
    leg = _select_active_leg(hs, ls, n, cutoff, a * 0.8)
    if leg is None:
        # Fallback still requires chronological ordering of actual extrema.
        hi_candidates = [(i, _f(v)) for i, v in enumerate(cs.h[cutoff:], cutoff)]
        lo_candidates = [(i, _f(v)) for i, v in enumerate(cs.l[cutoff:], cutoff)]
        hi_i, hi_v = max(hi_candidates, key=lambda x: x[1])
        lo_i, lo_v = min(lo_candidates, key=lambda x: x[1])
        if abs(hi_v - lo_v) < a * 0.8:
            return None
        # A window's absolute extremes are accepted only if they form a plausible
        # chronological leg; otherwise report no fib instead of a misleading one.
        if lo_i < hi_i:
            leg = {"direction": "UP", "low_idx": lo_i, "high_idx": hi_i,
                   "swing_low": lo_v, "swing_high": hi_v, "span": hi_v - lo_v}
        elif hi_i < lo_i:
            leg = {"direction": "DOWN", "high_idx": hi_i, "low_idx": lo_i,
                   "swing_high": hi_v, "swing_low": lo_v, "span": hi_v - lo_v}
        else:
            return None

    hi, lo, span = leg["swing_high"], leg["swing_low"], leg["span"]
    if hi <= lo or span < a * 0.8:
        return None
    direction = leg["direction"]
    ratios = (0.236, 0.382, 0.5, 0.618, 0.705, 0.786)
    levels: Dict[str, float] = {}
    for r in ratios:
        # Both formulas are measured from the impulse endpoint back into the leg.
        level = hi - r * span if direction == "UP" else lo + r * span
        levels[f"{r:.3f}".rstrip("0").rstrip(".")] = round(level, 10)
    nearest_name, nearest_price, nearest_dist = "", 0.0, float("inf")
    for name, level in levels.items():
        dist = abs(price - level) / price * 100.0
        if dist < nearest_dist:
            nearest_name, nearest_price, nearest_dist = name, level, dist
    return {
        "direction": direction, "swing_high": hi, "swing_low": lo,
        "swing_high_idx": leg["high_idx"], "swing_low_idx": leg["low_idx"],
        "levels": levels, "nearest_fib": nearest_name,
        "nearest_fib_price": nearest_price,
        "nearest_dist_pct": round(nearest_dist, 3),
        "ote_low": min(levels["0.618"], levels["0.705"]),
        "ote_high": max(levels["0.618"], levels["0.705"]),
        "leg_span_atr": round(span / a, 2),
    }


def analyze_pro_structure(tf_name: str, d: Dict[str, Any], price: float) -> Dict[str, Any]:
    """Run S/R, phase, confirmed LIT and Fibonacci for one timeframe."""
    cs = d["cs"]
    atr_val = _f(d.get("atr"), _f(price) * 0.005)
    highs, lows = d.get("highs") or [], d.get("lows") or []
    sr = detect_key_sr_levels(highs, lows, cs.c, atr_val, price)
    phase = detect_market_phase(cs, atr_val, highs, lows)
    lit_long = detect_lit_setup(cs, atr_val, "LONG")
    lit_short = detect_lit_setup(cs, atr_val, "SHORT")
    fib = compute_fib_levels(highs, lows, cs, atr_val, price)
    return {"tf": tf_name, "sr": sr, "phase": phase,
            "lit_long": lit_long, "lit_short": lit_short, "fib": fib}
