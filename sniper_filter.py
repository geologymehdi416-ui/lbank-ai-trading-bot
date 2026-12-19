#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
sniper_filter.py
----------------
Shared three-layer sniper setup evaluator:
1) HTF/MTF alignment (4H / 1H / 15m)
2) Structural confirmation (Sweep / LIT / MSS / ICT zone + Premium/Discount sanity)
3) Trigger & momentum lock (closed candle direction + momentum + entry distance)
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional


def is_finite(val: Any) -> bool:
    try:
        return math.isfinite(float(val))
    except (TypeError, ValueError):
        return False


def closed_candle_direction(d: Optional[Dict[str, Any]]) -> str:
    """
    Returns 'UP', 'DOWN', or 'FLAT' for the latest candle in `d['cs']`.
    """
    if not isinstance(d, dict):
        return "FLAT"
    cs = d.get("cs")
    if cs is None or len(cs) < 1:
        return "FLAT"
    o = float(cs.o[-1])
    c = float(cs.c[-1])
    if c > o:
        return "UP"
    if c < o:
        return "DOWN"
    return "FLAT"


def evaluate_sniper_gate(
    side: str,
    price: float,
    entry: float,
    t4: str,
    t1: str,
    t15: str,
    mom: float,
    d5: Optional[Dict[str, Any]],
    d15: Optional[Dict[str, Any]],
    pd_: Optional[Dict[str, Any]] = None,
    has_sweep: bool = False,
    has_mss: bool = False,
    has_lit: bool = False,
    has_zone: bool = False,
    max_entry_dist_pct: float = 1.5,
) -> Dict[str, Any]:
    """
    Evaluates whether a candidate setup passes strict sniper rules.
    Returns a dict with `passed: bool`, `reason: str`, and `quality_score: float`.
    """
    side_u = str(side).upper()
    if side_u not in ("LONG", "SHORT"):
        return {"passed": False, "reason": "جهت نامعتبر", "quality_score": 0.0}

    if not (is_finite(price) and float(price) > 0 and is_finite(entry) and float(entry) > 0):
        return {"passed": False, "reason": "قیمت یا ورود نامعتبر", "quality_score": 0.0}

    px = float(price)
    ent = float(entry)
    dist_pct = abs(ent - px) / px * 100.0
    if dist_pct > max_entry_dist_pct:
        return {
            "passed": False,
            "reason": f"فاصله ورود زیاد است ({dist_pct:.2f}% > {max_entry_dist_pct:.2f}%)",
            "quality_score": 0.0,
        }

    c5_dir = closed_candle_direction(d5)
    c15_dir = closed_candle_direction(d15)
    pd_pos = float(pd_["pos"]) if (isinstance(pd_, dict) and is_finite(pd_.get("pos"))) else None
    strong_reversal = bool(has_mss and (has_sweep or has_lit))

    if side_u == "SHORT":
        if (t4 == "UP" and t1 == "UP") and not strong_reversal:
            return {"passed": False, "reason": "خلاف روند صعودی 4H/1H بدون تایید قوی", "quality_score": 0.0}

        if mom > -0.85:
            return {"passed": False, "reason": f"مومنتوم نزولی کافی نیست ({mom:+.2f})", "quality_score": 0.0}

        if c5_dir != "DOWN" and c15_dir != "DOWN":
            return {"passed": False, "reason": "کندل نزولی تایید روی 5m/15m بسته نشده", "quality_score": 0.0}

        if pd_pos is not None and pd_pos < 35.0 and not strong_reversal:
            return {"passed": False, "reason": f"قرارگیری در دیسکانت پایین ({pd_pos:.0f}%)", "quality_score": 0.0}

        if not (has_mss or (has_sweep and (has_lit or has_zone))):
            return {"passed": False, "reason": "تایید ساختاری (MSS / Sweep+Zone/LIT) کامل نیست", "quality_score": 0.0}

    else:  # LONG
        if (t4 == "DOWN" and t1 == "DOWN") and not strong_reversal:
            return {"passed": False, "reason": "خلاف روند نزولی 4H/1H بدون تایید قوی", "quality_score": 0.0}

        if mom < 0.85:
            return {"passed": False, "reason": f"مومنتوم صعودی کافی نیست ({mom:+.2f})", "quality_score": 0.0}

        if c5_dir != "UP" and c15_dir != "UP":
            return {"passed": False, "reason": "کندل صعودی تایید روی 5m/15m بسته نشده", "quality_score": 0.0}

        if pd_pos is not None and pd_pos > 65.0 and not strong_reversal:
            return {"passed": False, "reason": f"قرارگیری در پریمیوم بالا ({pd_pos:.0f}%)", "quality_score": 0.0}

        if not (has_mss or (has_sweep and (has_lit or has_zone))):
            return {"passed": False, "reason": "تایید ساختاری (MSS / Sweep+Zone/LIT) کامل نیست", "quality_score": 0.0}

    # امتیاز کیفیت برای رتبه‌بندی ستاپ‌های برتر
    score = 0.0
    if side_u == "SHORT":
        score += 2.0 if t4 == "DOWN" else (-1.5 if t4 == "UP" else 0.0)
        score += 2.0 if t1 == "DOWN" else (-1.0 if t1 == "UP" else 0.0)
        score += 1.5 if t15 == "DOWN" else 0.0
        score += min(3.5, abs(min(0.0, mom)))
        if pd_pos is not None and pd_pos >= 50.0:
            score += 1.5
    else:
        score += 2.0 if t4 == "UP" else (-1.5 if t4 == "DOWN" else 0.0)
        score += 2.0 if t1 == "UP" else (-1.0 if t1 == "DOWN" else 0.0)
        score += 1.5 if t15 == "UP" else 0.0
        score += min(3.5, max(0.0, mom))
        if pd_pos is not None and pd_pos <= 50.0:
            score += 1.5

    if has_mss:
        score += 2.0
    if has_sweep:
        score += 1.5
    if has_lit:
        score += 1.5
    if has_zone:
        score += 1.0
    if c5_dir == ("UP" if side_u == "LONG" else "DOWN") and c15_dir == ("UP" if side_u == "LONG" else "DOWN"):
        score += 1.0
    score -= dist_pct * 0.8

    return {"passed": True, "reason": "تایید نقطه‌زن", "quality_score": round(score, 3)}


def pick_top_sniper_setups(
    items: List[Dict[str, Any]],
    max_setups: int = 3,
    score_key: str = "sniper_score",
    min_score: float = 5.0,
) -> List[Dict[str, Any]]:
    """
    Keeps only setups that passed the sniper gate and meet min_score,
    sorted by score descending, capped at `max_setups`.
    """
    valid = [
        x for x in items
        if x.get("sniper_passed") is True and float(x.get(score_key, 0.0)) >= min_score
    ]
    valid.sort(key=lambda x: float(x.get(score_key, 0.0)), reverse=True)
    return valid[: max(0, int(max_setups))]
