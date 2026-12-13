#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
setup_journal.py
----------------
Records generated trade setups with their technical/AI features and
automatically evaluates past OPEN setups against subsequent candles/prices
so real win/loss data is accumulated for future ML training.
"""
from __future__ import annotations

import json
import math
import os
import time
from typing import Any, Dict, List, Optional

from signal_scanner import Candles

DEFAULT_JOURNAL_FILE = os.getenv("SETUP_JOURNAL_FILE", "setups_history.jsonl")
MAX_OPEN_AGE_SEC = int(float(os.getenv("MAX_OPEN_AGE_SEC", str(24 * 3600))))


def _finite(val: Any) -> bool:
    try:
        return math.isfinite(float(val))
    except (TypeError, ValueError):
        return False


def load_journal(path: str = DEFAULT_JOURNAL_FILE) -> List[Dict[str, Any]]:
    if not os.path.exists(path):
        return []
    records: List[Dict[str, Any]] = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                obj = json.loads(line)
                if isinstance(obj, dict) and obj.get("id"):
                    records.append(obj)
    except (OSError, json.JSONDecodeError, TypeError):
        pass
    return records


def save_journal(records: List[Dict[str, Any]], path: str = DEFAULT_JOURNAL_FILE) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        for rec in records:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    os.replace(tmp_path, path)


def _extract_features(raw: Dict[str, Any], plan: Dict[str, Any]) -> Dict[str, Any]:
    D = raw.get("D") or {}
    prof = raw.get("prof") or {}
    pillars = plan.get("pillars") or {}
    sweep = plan.get("sweep") or {}
    mss = plan.get("mss") or {}

    return {
        "t4": (D.get("4h") or {}).get("trend"),
        "t1": (D.get("1h") or {}).get("trend"),
        "t15": (D.get("15m") or {}).get("trend"),
        "atr15_pct": round(float(prof.get("atr15_pct", 0.0) or 0.0), 4),
        "vol_ratio": round(float(pillars.get("vol_ratio", 1.0) or 1.0), 4),
        "dist_pct": round(float(plan.get("dist_pct", 0.0) or 0.0), 4),
        "risk_pct": round(float(plan.get("risk_pct", 0.0) or 0.0), 4),
        "rr1": round(float(plan.get("rr1", 0.0) or 0.0), 4),
        "pillar_total": pillars.get("total_score"),
        "quality_score": plan.get("quality_score"),
        "has_sweep": bool(sweep),
        "sweep_pool": sweep.get("pool_type"),
        "has_mss": bool(mss),
        "confluence": bool(plan.get("confluence")),
        "model_tag": plan.get("model_tag"),
    }


def record_setup(
    source_scanner: str,
    raw: Dict[str, Any],
    plan: Optional[Dict[str, Any]],
    path: str = DEFAULT_JOURNAL_FILE,
) -> Optional[Dict[str, Any]]:
    if not plan:
        return None
    symbol = str(raw.get("symbol") or "").upper()
    side = str(plan.get("side") or "").upper()
    entry = float(plan.get("entry", 0.0) or 0.0)
    sl = float(plan.get("sl", 0.0) or 0.0)
    tp1 = float(plan.get("tp1", 0.0) or 0.0)
    if not symbol or side not in ("LONG", "SHORT"):
        return None
    if not all(_finite(x) and x > 0 for x in (entry, sl, tp1)):
        return None

    now_ts = int(time.time())
    records = load_journal(path)

    # Avoid logging duplicate active setups for the same symbol & side within 30 minutes
    for existing in reversed(records[-50:]):
        if (
            existing.get("symbol") == symbol
            and existing.get("side") == side
            and existing.get("outcome") == "OPEN"
            and abs(float(existing.get("entry", 0.0)) - entry) / entry < 0.003
            and (now_ts - int(existing.get("created_ts", 0))) < 1800
        ):
            return existing

    tp2 = float(plan["tp2"]) if _finite(plan.get("tp2")) and float(plan["tp2"]) > 0 else None
    tp3 = float(plan["tp3"]) if _finite(plan.get("tp3")) and float(plan["tp3"]) > 0 else None

    rec: Dict[str, Any] = {
        "id": f"{symbol}_{side}_{now_ts}_{len(records)+1}",
        "created_ts": now_ts,
        "resolved_ts": None,
        "scanner": source_scanner,
        "symbol": symbol,
        "side": side,
        "entry": entry,
        "sl": sl,
        "tp1": tp1,
        "tp2": tp2,
        "tp3": tp3,
        "outcome": "OPEN",  # OPEN | WIN_TP1 | WIN_TP2 | WIN_TP3 | LOSS_SL | EXPIRED
        "label": None,    # 1 = win, 0 = loss, None = unresolved
        "features": _extract_features(raw, plan),
    }
    records.append(rec)
    save_journal(records, path)
    return rec


def evaluate_open_setups(
    symbol: str,
    candles_5m: Optional[Candles],
    current_price: float,
    path: str = DEFAULT_JOURNAL_FILE,
) -> int:
    """
    Evaluates OPEN setups for `symbol` using recent 5m candles and current price.
    Returns number of setups resolved in this pass.
    """
    symbol = symbol.upper()
    records = load_journal(path)
    if not records:
        return 0

    now_ts = int(time.time())
    resolved_count = 0

    highs: List[float] = []
    lows: List[float] = []
    if candles_5m and len(candles_5m) > 0:
        highs = [float(x) for x in candles_5m.h[-60:] if _finite(x)]
        lows = [float(x) for x in candles_5m.l[-60:] if _finite(x)]
    if _finite(current_price) and float(current_price) > 0:
        highs.append(float(current_price))
        lows.append(float(current_price))

    if not highs or not lows:
        return 0

    max_h = max(highs)
    min_l = min(lows)

    for rec in records:
        if rec.get("symbol") != symbol or rec.get("outcome") != "OPEN":
            continue

        side = rec.get("side")
        sl = float(rec.get("sl", 0.0) or 0.0)
        tp1 = float(rec.get("tp1", 0.0) or 0.0)
        tp2 = float(rec["tp2"]) if _finite(rec.get("tp2")) else None
        tp3 = float(rec["tp3"]) if _finite(rec.get("tp3")) else None
        created_ts = int(rec.get("created_ts", now_ts))

        outcome: Optional[str] = None
        label: Optional[int] = None

        if side == "LONG":
            hit_sl = min_l <= sl
            hit_tp1 = max_h >= tp1
            hit_tp2 = tp2 is not None and max_h >= tp2
            hit_tp3 = tp3 is not None and max_h >= tp3

            if hit_sl and not hit_tp1:
                outcome, label = "LOSS_SL", 0
            elif hit_tp3:
                outcome, label = "WIN_TP3", 1
            elif hit_tp2:
                outcome, label = "WIN_TP2", 1
            elif hit_tp1:
                outcome, label = "WIN_TP1", 1
            elif hit_sl:
                outcome, label = "LOSS_SL", 0
        elif side == "SHORT":
            hit_sl = max_h >= sl
            hit_tp1 = min_l <= tp1
            hit_tp2 = tp2 is not None and min_l <= tp2
            hit_tp3 = tp3 is not None and min_l <= tp3

            if hit_sl and not hit_tp1:
                outcome, label = "LOSS_SL", 0
            elif hit_tp3:
                outcome, label = "WIN_TP3", 1
            elif hit_tp2:
                outcome, label = "WIN_TP2", 1
            elif hit_tp1:
                outcome, label = "WIN_TP1", 1
            elif hit_sl:
                outcome, label = "LOSS_SL", 0

        if outcome is None and (now_ts - created_ts) >= MAX_OPEN_AGE_SEC:
            outcome, label = "EXPIRED", 0

        if outcome is not None:
            rec["outcome"] = outcome
            rec["label"] = label
            rec["resolved_ts"] = now_ts
            resolved_count += 1

    if resolved_count > 0:
        save_journal(records, path)
    return resolved_count
