"""
PRO TRADER ENGINE
Version: 2.1

Structural market analysis:
- Key Support / Resistance
- Market Phase
- Sweep / Reclaim / Hold detection
- Fibonacci active leg
- OTE zones
- Unified structure analysis

Compatible with signal_scanner.py imports:
    compute_fib_levels
    detect_key_sr_levels
    detect_lit_setup
    detect_market_phase
    analyze_pro_structure

2.1: reads Candles objects (.o/.h/.l/.c), LIT result exposes
     inducement_level / sweep_extreme, Fibonacci exposes nearest_fib.
"""

from typing import Any, Dict, List, Optional, Tuple
import math


# ============================================================
# CONFIG
# ============================================================

DEFAULT_PIVOT_LEFT = 3
DEFAULT_PIVOT_RIGHT = 3
DEFAULT_SR_CLUSTER_ATR = 0.35
DEFAULT_SR_MAX_LEVELS = 8
DEFAULT_LIT_LOOKBACK = 30
DEFAULT_LIT_PEN_ATR = 0.05
DEFAULT_FIB_MIN_LEG_ATR = 1.5


# ============================================================
# SAFE HELPERS
# ============================================================

def _f(value: Any, default: float = 0.0) -> float:
    try:
        x = float(value)
        if math.isfinite(x):
            return x
    except (TypeError, ValueError, OverflowError):
        pass
    return default


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _candle_value(candle: Any, key: str) -> float:
    aliases = {
        "o": ("o", "open"),
        "h": ("h", "high"),
        "l": ("l", "low"),
        "c": ("c", "close"),
        "v": ("v", "volume"),
    }
    for name in aliases.get(key, (key,)):
        value = _get(candle, name, None)
        if value is not None:
            return _f(value)
    return 0.0


def _candles(d: Any) -> List[Any]:
    """Accept a list of candles or a column-style Candles object."""
    cs = _get(d, "cs", None)
    if cs is None:
        return []
    if hasattr(cs, "c"):
        return [
            {"o": o, "h": h, "l": l, "c": c}
            for o, h, l, c in zip(cs.o, cs.h, cs.l, cs.c)
        ]
    try:
        return list(cs)
    except TypeError:
        return []


def _atr(d: Any) -> float:
    value = _get(d, "atr", 0.0)
    if isinstance(value, (list, tuple)):
        values = [_f(x) for x in value if _f(x) > 0]
        return values[-1] if values else 0.0
    return _f(value)


def _mean_range(highs: List[float], lows: List[float], n: int = 14) -> float:
    ranges = [h - l for h, l in zip(highs[-n:], lows[-n:])]
    return sum(ranges) / len(ranges) if ranges else 0.0


def _ohlc(d: Any) -> Tuple[List[float], List[float], List[float], List[float]]:
    opens, highs, lows, closes = [], [], [], []

    for candle in _candles(d):
        o = _candle_value(candle, "o")
        h = _candle_value(candle, "h")
        l = _candle_value(candle, "l")
        c = _candle_value(candle, "c")

        if h <= 0 or l <= 0 or c <= 0 or h < l:
            continue

        opens.append(o if o > 0 else c)
        highs.append(h)
        lows.append(l)
        closes.append(c)

    return opens, highs, lows, closes


def _tf_name(d: Any) -> str:
    return str(_get(d, "name", "unknown"))


def _safe_ratio(a: float, b: float) -> float:
    if b == 0:
        return 0.0
    return a / b


# ============================================================
# PIVOT DETECTION
# ============================================================

def _valid_pivots(
    highs: List[float],
    lows: List[float],
    left: int = DEFAULT_PIVOT_LEFT,
    right: int = DEFAULT_PIVOT_RIGHT,
) -> List[Dict[str, Any]]:
    """
    Detect confirmed swing highs and lows.

    A pivot is confirmed only after `right` candles have closed.
    The returned index always belongs to the supplied timeframe.
    """
    left = max(1, int(left))
    right = max(1, int(right))

    n = min(len(highs), len(lows))
    if n < left + right + 3:
        return []

    pivots = []

    for i in range(left, n - right):
        high = highs[i]
        low = lows[i]

        is_high = (
            all(high >= x for x in highs[i - left:i])
            and all(high > x for x in highs[i + 1:i + right + 1])
        )
        is_low = (
            all(low <= x for x in lows[i - left:i])
            and all(low < x for x in lows[i + 1:i + right + 1])
        )

        if is_high:
            pivots.append({"index": i, "price": high, "type": "high"})
        if is_low:
            pivots.append({"index": i, "price": low, "type": "low"})

    pivots.sort(key=lambda x: (x["index"], x["type"]))
    return pivots


# ============================================================
# SUPPORT / RESISTANCE CLUSTERING
# ============================================================

def _cluster_points(
    points: List[Dict[str, Any]],
    tolerance: float,
    max_levels: int = DEFAULT_SR_MAX_LEVELS,
) -> List[Dict[str, Any]]:
    """Cluster nearby pivot prices."""
    if not points:
        return []

    tolerance = max(0.0, tolerance)
    groups: List[List[Dict[str, Any]]] = []

    for point in sorted(points, key=lambda x: x["price"]):
        price = _f(point.get("price"))
        if price <= 0:
            continue

        if not groups:
            groups.append([point])
            continue

        current_prices = [_f(x["price"]) for x in groups[-1]]
        center = sum(current_prices) / len(current_prices)

        if abs(price - center) <= tolerance:
            groups[-1].append(point)
        else:
            groups.append([point])

    levels = []

    for group in groups:
        prices = [_f(x["price"]) for x in group]
        touches = len(group)

        # A level with more confirmed reactions is stronger.
        strength = min(100.0, 25.0 + touches * 15.0)

        levels.append({
            "price": sum(prices) / len(prices),
            "low": min(prices),
            "high": max(prices),
            "touches": touches,
            "strength": round(strength, 2),
            "last_index": max(int(x["index"]) for x in group),
            "kind": group[0].get("type", "unknown"),
        })

    levels.sort(key=lambda x: (x["strength"], x["last_index"]), reverse=True)
    return levels[:max(1, int(max_levels))]


def detect_key_sr_levels(
    d: Any,
    max_levels: int = DEFAULT_SR_MAX_LEVELS,
    left: int = DEFAULT_PIVOT_LEFT,
    right: int = DEFAULT_PIVOT_RIGHT,
) -> Dict[str, Any]:
    """
    Return supports (below price) and resistances (above price),
    nearest first.
    """
    opens, highs, lows, closes = _ohlc(d)

    if len(closes) < 12:
        return {
            "tf": _tf_name(d),
            "supports": [],
            "resistances": [],
            "current_price": closes[-1] if closes else 0.0,
            "atr": _atr(d),
        }

    pivots = _valid_pivots(highs, lows, left, right)
    atr = _atr(d) or _mean_range(highs, lows)
    current = closes[-1]
    tolerance = max(atr * DEFAULT_SR_CLUSTER_ATR, current * 0.0005)

    # Cluster all pivots of a type, then keep only the correct side of price.
    all_high = _cluster_points(
        [p for p in pivots if p["type"] == "high"], tolerance, len(pivots) or 1
    )
    all_low = _cluster_points(
        [p for p in pivots if p["type"] == "low"], tolerance, len(pivots) or 1
    )

    resistances = [x for x in all_high if x["price"] > current]
    supports = [x for x in all_low if x["price"] < current]
    resistances.sort(key=lambda x: x["price"] - current)
    supports.sort(key=lambda x: current - x["price"])
    resistances = resistances[:max(1, int(max_levels))]
    supports = supports[:max(1, int(max_levels))]

    total = max(1, len(closes) - 1)
    for level in supports + resistances:
        level["distance_pct"] = round(
            abs(level["price"] - current) / current * 100, 4
        )
        level["recency"] = round(level["last_index"] / total, 4)

    return {
        "tf": _tf_name(d),
        "supports": supports,
        "resistances": resistances,
        "current_price": current,
        "atr": atr,
    }


# ============================================================
# MARKET PHASE
# ============================================================

def detect_market_phase(d: Any) -> Dict[str, Any]:
    """
    Conservative market-phase classification:
    bullish / bearish / ranging / transition / unknown
    """
    opens, highs, lows, closes = _ohlc(d)

    if len(closes) < 20:
        return {
            "phase": "unknown",
            "label": "نامشخص",
            "confidence": 0,
            "reason": "داده کافی نیست",
            "trend": "unknown",
        }

    pivots = _valid_pivots(highs, lows)
    swing_highs = [p for p in pivots if p["type"] == "high"]
    swing_lows = [p for p in pivots if p["type"] == "low"]

    if len(swing_highs) < 2 or len(swing_lows) < 2:
        return {
            "phase": "transition",
            "label": "گذار",
            "confidence": 25,
            "reason": "پیوت کافی برای تأیید روند وجود ندارد",
            "trend": "neutral",
        }

    h1, h2 = swing_highs[-2], swing_highs[-1]
    l1, l2 = swing_lows[-2], swing_lows[-1]
    current = closes[-1]
    atr = _atr(d) or _mean_range(highs, lows)

    base = {
        "last_swing_high": h2["price"],
        "last_swing_low": l2["price"],
        "current_price": current,
    }

    if h2["price"] > h1["price"] and l2["price"] > l1["price"]:
        return {
            **base,
            "phase": "bullish",
            "label": "روند صعودی",
            "confidence": 85,
            "reason": "ساختار HH و HL تأیید شده",
            "trend": "bullish",
        }

    if h2["price"] < h1["price"] and l2["price"] < l1["price"]:
        return {
            **base,
            "phase": "bearish",
            "label": "روند نزولی",
            "confidence": 85,
            "reason": "ساختار LH و LL تأیید شده",
            "trend": "bearish",
        }

    recent_range = max(highs[-20:]) - min(lows[-20:])

    if _safe_ratio(recent_range, atr) < 5.0:
        return {
            **base,
            "phase": "ranging",
            "label": "رنج",
            "confidence": 65,
            "reason": "ساختار جهت‌دار واضح نیست و دامنه نوسان محدود است",
            "trend": "neutral",
        }

    return {
        **base,
        "phase": "transition",
        "label": "گذار / تغییر ساختار",
        "confidence": 50,
        "reason": "ساختار HH/HL یا LH/LL کامل نیست",
        "trend": "neutral",
    }


# ============================================================
# LIQUIDITY SWEEP / RECLAIM / HOLD
# ============================================================

def detect_lit_setup(
    d: Any,
    side: str,
    lookback: int = DEFAULT_LIT_LOOKBACK,
    pen_atr: float = DEFAULT_LIT_PEN_ATR,
) -> Optional[Dict[str, Any]]:
    """
    Detect a liquidity sweep, reclaim and subsequent hold.

    This function does NOT claim that displacement and MSS
    have been confirmed. The scanner must confirm those separately.
    """
    side = str(side).upper()
    if side not in ("LONG", "SHORT"):
        return None
    long = side == "LONG"

    opens, highs, lows, closes = _ohlc(d)
    n = len(closes)
    if n < 12:
        return None

    atr = _atr(d) or _mean_range(highs, lows)
    if atr <= 0:
        return None

    lookback = max(8, min(int(lookback), n - 5))
    start = max(3, n - lookback - 3)
    wanted = "low" if long else "high"

    candidates = [
        p for p in _valid_pivots(highs, lows)
        if p["type"] == wanted and start <= p["index"] < n - 2
    ]
    # Evaluate the most recent candidate first.
    candidates.sort(key=lambda p: p["index"], reverse=True)

    penetration = max(0.0, float(pen_atr)) * atr

    for pivot in candidates:
        level = _f(pivot["price"])
        pivot_i = int(pivot["index"])

        # A sweep must happen after the pivot is confirmed.
        for sweep_i in range(n - 2, pivot_i + DEFAULT_PIVOT_RIGHT, -1):
            if long:
                swept = lows[sweep_i] < level - penetration
                reclaimed = closes[sweep_i] > level
                extreme = lows[sweep_i]
            else:
                swept = highs[sweep_i] > level + penetration
                reclaimed = closes[sweep_i] < level
                extreme = highs[sweep_i]

            if not (swept and reclaimed):
                continue

            # Every later closed candle must hold, or the setup is invalid.
            later = range(sweep_i + 1, n)
            if long:
                held = all(closes[j] > level and lows[j] > extreme for j in later)
            else:
                held = all(closes[j] < level and highs[j] < extreme for j in later)

            if not held:
                continue

            return {
                "side": side,
                "tf": _tf_name(d),
                "confirmed": True,
                "type": "sweep_reclaim_hold",
                "level": level,
                "extreme": extreme,
                "inducement_level": level,
                "sweep_extreme": extreme,
                "pivot_idx": pivot_i,
                "idx": sweep_i,
                "hold_idx": sweep_i + 1,
                "age": n - 1 - sweep_i,
                "atr": atr,
                "penetration": abs(level - extreme),
                "reason": "Sweep + Reclaim + Hold",
                "requires_mss": True,
            }

    return None


# ============================================================
# ACTIVE FIBONACCI LEG
# ============================================================

def _select_active_leg(
    pivots: List[Dict[str, Any]],
    min_leg_size: float = 0.0,
) -> Optional[Dict[str, Any]]:
    """
    Latest chronological alternating swing leg.
    bullish: low -> high, bearish: high -> low
    """
    if len(pivots) < 2:
        return None

    # Collapse consecutive pivots of the same type.
    alternating: List[Dict[str, Any]] = []

    for pivot in sorted(pivots, key=lambda p: p["index"]):
        if not alternating:
            alternating.append(pivot)
            continue

        previous = alternating[-1]

        if pivot["type"] == previous["type"]:
            if pivot["type"] == "high":
                if pivot["price"] > previous["price"]:
                    alternating[-1] = pivot
            elif pivot["price"] < previous["price"]:
                alternating[-1] = pivot
        else:
            alternating.append(pivot)

    for i in range(len(alternating) - 1, 0, -1):
        first = alternating[i - 1]
        second = alternating[i]
        size = abs(second["price"] - first["price"])

        if size < min_leg_size or first["type"] == second["type"]:
            continue

        return {
            "direction": "bullish" if first["type"] == "low" else "bearish",
            "start": first["price"],
            "end": second["price"],
            "start_idx": first["index"],
            "end_idx": second["index"],
            "size": size,
        }

    return None


def _empty_fib(d: Any) -> Dict[str, Any]:
    return {
        "tf": _tf_name(d),
        "direction": "unknown",
        "levels": {},
        "ote_low": None,
        "ote_high": None,
        "ote_mid": None,
        "nearest_fib": None,
        "nearest_fib_price": None,
    }


def compute_fib_levels(d: Any) -> Dict[str, Any]:
    """Fibonacci retracement of the latest confirmed swing leg."""
    opens, highs, lows, closes = _ohlc(d)

    if len(closes) < 15:
        return _empty_fib(d)

    atr = _atr(d) or _mean_range(highs, lows)
    leg = _select_active_leg(
        _valid_pivots(highs, lows),
        min_leg_size=atr * DEFAULT_FIB_MIN_LEG_ATR,
    )
    if not leg:
        return _empty_fib(d)

    start = _f(leg["start"])
    end = _f(leg["end"])
    size = abs(end - start)
    if size <= 0:
        return _empty_fib(d)

    sign = -1.0 if leg["direction"] == "bullish" else 1.0
    levels = {
        str(ratio): end + sign * size * ratio
        for ratio in (0.236, 0.382, 0.500, 0.618, 0.650, 0.705, 0.786)
    }

    # OTE region: 0.618 to 0.705.
    ote_low = min(levels["0.618"], levels["0.705"])
    ote_high = max(levels["0.618"], levels["0.705"])
    nearest = min(levels, key=lambda k: abs(levels[k] - closes[-1]))

    return {
        "tf": _tf_name(d),
        "direction": leg["direction"],
        "start": start,
        "end": end,
        "start_idx": leg["start_idx"],
        "end_idx": leg["end_idx"],
        "leg_size": size,
        "levels": levels,
        "ote_low": ote_low,
        "ote_high": ote_high,
        "ote_mid": (ote_low + ote_high) / 2.0,
        "nearest_fib": nearest,
        "nearest_fib_price": levels[nearest],
    }


# ============================================================
# COMPLETE STRUCTURAL ANALYSIS
# ============================================================

def _safe_call(func, default, *args):
    try:
        return func(*args)
    except Exception as exc:
        if isinstance(default, dict):
            return {**default, "error": str(exc)}
        return default


def analyze_pro_structure(data: Any) -> Dict[str, Any]:
    """
    Run the structural modules on one timeframe dict, or on a dict of
    several timeframe dicts. Does not generate a trade entry.
    """
    if isinstance(data, dict) and "cs" in data:
        timeframes = {_tf_name(data): data}
    elif isinstance(data, dict):
        timeframes = {
            str(k): v
            for k, v in data.items()
            if isinstance(v, dict) and "cs" in v
        }
    else:
        timeframes = {}

    results = {}

    for tf, d in timeframes.items():
        results[tf] = {
            "tf": tf,
            "sr": _safe_call(
                detect_key_sr_levels,
                {"tf": tf, "supports": [], "resistances": []},
                d,
            ),
            "phase": _safe_call(
                detect_market_phase,
                {"phase": "unknown", "label": "نامشخص", "confidence": 0},
                d,
            ),
            "lit_long": _safe_call(detect_lit_setup, None, d, "LONG"),
            "lit_short": _safe_call(detect_lit_setup, None, d, "SHORT"),
            "fib": _safe_call(
                compute_fib_levels,
                {"tf": tf, "direction": "unknown", "levels": {}},
                d,
            ),
        }

    # Preserve convenient direct keys for single-timeframe use.
    if len(results) == 1:
        only = next(iter(results.values()))
        return {**only, "timeframes": results}

    return {"timeframes": results}


# ============================================================
# PUBLIC ALIASES
# ============================================================

def analyze_structure(d: Any) -> Dict[str, Any]:
    """Backward-compatible alias."""
    return analyze_pro_structure(d)


def get_market_phase(d: Any) -> Dict[str, Any]:
    """Backward-compatible alias."""
    return detect_market_phase(d)
