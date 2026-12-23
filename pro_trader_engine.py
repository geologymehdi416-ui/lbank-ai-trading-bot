
"""
PRO TRADER ENGINE
Version: 2.0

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
    if isinstance(d, dict):
        cs = d.get("cs", [])
    else:
        cs = getattr(d, "cs", [])
    try:
        return list(cs or [])
    except TypeError:
        return []


def _atr(d: Any) -> float:
    value = _get(d, "atr", 0.0)
    if isinstance(value, (list, tuple)):
        values = [_f(x) for x in value if _f(x) > 0]
        return values[-1] if values else 0.0
    return _f(value)


def _ohlc(d: Any) -> Tuple[List[float], List[float], List[float], List[float]]:
    cs = _candles(d)
    opens, highs, lows, closes = [], [], [], []

    for candle in cs:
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

    n = min(len(highs), len(lows))
    if n < left + right + 3:
        return []

    left = max(1, int(left))
    right = max(1, int(right))

    pivots = []

    for i in range(left, n - right):
        high = highs[i]
        low = lows[i]

        left_highs = highs[i - left:i]
        right_highs = highs[i + 1:i + right + 1]

        left_lows = lows[i - left:i]
        right_lows = lows[i + 1:i + right + 1]

        is_high = (
            all(high >= x for x in left_highs)
            and all(high > x for x in right_highs)
        )

        is_low = (
            all(low <= x for x in left_lows)
            and all(low < x for x in right_lows)
        )

        if is_high:
            pivots.append({
                "index": i,
                "price": high,
                "type": "high",
            })

        if is_low:
            pivots.append({
                "index": i,
                "price": low,
                "type": "low",
            })

    pivots.sort(key=lambda x: (x["index"], x["type"]))

    # Remove duplicate same-type pivots at the same index.
    result = []
    seen = set()

    for p in pivots:
        key = (p["index"], p["type"])
        if key not in seen:
            result.append(p)
            seen.add(key)

    return result


# ============================================================
# SUPPORT / RESISTANCE CLUSTERING
# ============================================================

def _cluster_points(
    points: List[Dict[str, Any]],
    tolerance: float,
    max_levels: int = DEFAULT_SR_MAX_LEVELS,
) -> List[Dict[str, Any]]:
    """
    Cluster nearby pivot prices.

    Each level contains:
        price, kind, touches, strength, last_index,
        recency, distance_pct
    """

    if not points:
        return []

    tolerance = max(0.0, tolerance)
    groups = []

    ordered = sorted(points, key=lambda x: x["price"])

    for point in ordered:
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
        indices = [int(x["index"]) for x in group]

        center = sum(prices) / len(prices)
        touches = len(group)
        last_index = max(indices)

        # A level with more confirmed reactions is stronger.
        strength = min(100.0, 25.0 + touches * 15.0)

        levels.append({
            "price": center,
            "low": min(prices),
            "high": max(prices),
            "touches": touches,
            "strength": round(strength, 2),
            "last_index": last_index,
            "kind": group[0].get("type", "unknown"),
        })

    levels.sort(
        key=lambda x: (
            x["strength"],
            x["last_index"],
        ),
        reverse=True,
    )

    return levels[:max(1, int(max_levels))]


def detect_key_sr_levels(
    d: Any,
    max_levels: int = DEFAULT_SR_MAX_LEVELS,
    left: int = DEFAULT_PIVOT_LEFT,
    right: int = DEFAULT_PIVOT_RIGHT,
) -> Dict[str, Any]:
    """
    Return separate support and resistance levels.

    Compatible return structure:
        {
            "tf": "...",
            "supports": [...],
            "resistances": [...],
            "current_price": float,
            "atr": float
        }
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

    atr = _atr(d)
    if atr <= 0:
        recent_ranges = [
            highs[i] - lows[i]
            for i in range(max(0, len(highs) - 14), len(highs))
        ]
        atr = sum(recent_ranges) / len(recent_ranges) if recent_ranges else 0.0

    tolerance = max(
        atr * DEFAULT_SR_CLUSTER_ATR,
        closes[-1] * 0.0005,
    )

    high_points = [p for p in pivots if p["type"] == "high"]
    low_points = [p for p in pivots if p["type"] == "low"]

    resistances = _cluster_points(
        high_points,
        tolerance,
        max_levels,
    )

    supports = _cluster_points(
        low_points,
        tolerance,
        max_levels,
    )

    current = closes[-1]
    total = max(1, len(closes) - 1)

    for level in supports + resistances:
        level["distance_pct"] = round(
            abs(level["price"] - current) / current * 100,
            4,
        ) if current else 0.0

        level["recency"] = round(
            level["last_index"] / total,
            4,
        )

    # Nearest levels are more useful for immediate analysis.
    supports.sort(
        key=lambda x: (
            x["price"] > current,
            abs(current - x["price"]),
        )
    )

    resistances.sort(
        key=lambda x: (
            x["price"] < current,
            abs(current - x["price"]),
        )
    )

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
    Conservative market-phase classification.

    Possible phases:
        bullish
        bearish
        ranging
        transition
        unknown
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

    higher_high = h2["price"] > h1["price"]
    higher_low = l2["price"] > l1["price"]

    lower_high = h2["price"] < h1["price"]
    lower_low = l2["price"] < l1["price"]

    current = closes[-1]
    atr = _atr(d)

    if atr <= 0:
        ranges = [
            highs[i] - lows[i]
            for i in range(max(0, len(highs) - 14), len(highs))
        ]
        atr = sum(ranges) / len(ranges) if ranges else 0.0

    if higher_high and higher_low:
        return {
            "phase": "bullish",
            "label": "روند صعودی",
            "confidence": 85,
            "reason": "ساختار HH و HL تأیید شده",
            "trend": "bullish",
            "last_swing_high": h2["price"],
            "last_swing_low": l2["price"],
            "current_price": current,
        }

    if lower_high and lower_low:
        return {
            "phase": "bearish",
            "label": "روند نزولی",
            "confidence": 85,
            "reason": "ساختار LH و LL تأیید شده",
            "trend": "bearish",
            "last_swing_high": h2["price"],
            "last_swing_low": l2["price"],
            "current_price": current,
        }

    recent_range = max(highs[-20:]) - min(lows[-20:])
    range_ratio = _safe_ratio(recent_range, atr)

    if range_ratio < 5.0:
        return {
            "phase": "ranging",
            "label": "رنج",
            "confidence": 65,
            "reason": "ساختار جهت‌دار واضح نیست و دامنه نوسان محدود است",
            "trend": "neutral",
            "current_price": current,
        }

    return {
        "phase": "transition",
        "label": "گذار / تغییر ساختار",
        "confidence": 50,
        "reason": "ساختار HH/HL یا LH/LL کامل نیست",
        "trend": "neutral",
        "current_price": current,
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

    IMPORTANT:
    This function does NOT claim that displacement and MSS
    have been confirmed. The scanner must confirm those separately.

    LONG:
        Price sweeps below a prior swing low,
        closes back above the swept level,
        and a later candle holds above that level.

    SHORT:
        Price sweeps above a prior swing high,
        closes back below the swept level,
        and a later candle holds below that level.
    """

    side = str(side).upper()

    if side not in ("LONG", "SHORT"):
        return None

    opens, highs, lows, closes = _ohlc(d)
    n = len(closes)

    if n < 12:
        return None

    atr = _atr(d)
    if atr <= 0:
        ranges = [
            highs[i] - lows[i]
            for i in range(max(0, n - 14), n)
        ]
        atr = sum(ranges) / len(ranges) if ranges else 0.0

    if atr <= 0:
        return None

    lookback = max(8, min(int(lookback), n - 5))
    start = max(3, n - lookback - 3)

    pivots = _valid_pivots(highs, lows)

    if side == "LONG":
        candidates = [
            p for p in pivots
            if p["type"] == "low"
            and start <= p["index"] < n - 2
        ]
    else:
        candidates = [
            p for p in pivots
            if p["type"] == "high"
            and start <= p["index"] < n - 2
        ]

    if not candidates:
        return None

    # Evaluate the most recent candidate first.
    candidates.sort(key=lambda p: p["index"], reverse=True)

    penetration = max(0.0, float(pen_atr)) * atr

    for pivot in candidates:
        level = _f(pivot["price"])
        pivot_i = int(pivot["index"])

        # A sweep must happen after the pivot is confirmed.
        for sweep_i in range(n - 2, pivot_i + 1, -1):
            if side == "LONG":
                swept = lows[sweep_i] < level - penetration
                reclaimed = closes[sweep_i] > level
                extreme = lows[sweep_i]
            else:
                swept = highs[sweep_i] > level + penetration
                reclaimed = closes[sweep_i] < level
                extreme = highs[sweep_i]

            if not (swept and reclaimed):
                continue

            # Require at least one later closed candle.
            later_indices = range(sweep_i + 1, n)

            held = False
            hold_index = None

            for j in later_indices:
                if side == "LONG":
                    if closes[j] > level and lows[j] > extreme:
                        held = True
                        hold_index = j
                        break
                else:
                    if closes[j] < level and highs[j] < extreme:
                        held = True
                        hold_index = j
                        break

            if not held:
                continue

            age = n - 1 - sweep_i

            return {
                "side": side,
                "tf": _tf_name(d),
                "confirmed": True,
                "type": "sweep_reclaim_hold",
                "level": level,
                "extreme": extreme,
                "pivot_idx": pivot_i,
                "idx": sweep_i,
                "hold_idx": hold_index,
                "age": age,
                "atr": atr,
                "penetration": abs(level - extreme),
                "reason": (
                    "Sweep + Reclaim + Hold"
                    if side == "LONG"
                    else "Sweep + Reclaim + Hold"
                ),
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
    Select the latest chronological alternating swing leg.

    Returns:
        bullish: low -> high
        bearish: high -> low
    """

    if len(pivots) < 2:
        return None

    ordered = sorted(pivots, key=lambda p: p["index"])

    # Collapse consecutive pivots of the same type.
    alternating = []

    for pivot in ordered:
        if not alternating:
            alternating.append(pivot)
            continue

        previous = alternating[-1]

        if pivot["type"] == previous["type"]:
            if pivot["type"] == "high":
                if pivot["price"] > previous["price"]:
                    alternating[-1] = pivot
            else:
                if pivot["price"] < previous["price"]:
                    alternating[-1] = pivot
        else:
            alternating.append(pivot)

    if len(alternating) < 2:
        return None

    # Find the latest meaningful alternating leg.
    for i in range(len(alternating) - 1, 0, -1):
        first = alternating[i - 1]
        second = alternating[i]

        size = abs(second["price"] - first["price"])

        if size < min_leg_size:
            continue

        if first["type"] == "low" and second["type"] == "high":
            return {
                "direction": "bullish",
                "start": first["price"],
                "end": second["price"],
                "start_idx": first["index"],
                "end_idx": second["index"],
                "size": size,
            }

        if first["type"] == "high" and second["type"] == "low":
            return {
                "direction": "bearish",
                "start": first["price"],
                "end": second["price"],
                "start_idx": first["index"],
                "end_idx": second["index"],
                "size": size,
            }

    return None


def compute_fib_levels(d: Any) -> Dict[str, Any]:
    """
    Calculate Fibonacci retracement levels from the latest
    confirmed chronological swing leg.

    Returns:
        direction
        start
        end
        levels
        ote_low
        ote_high
        ote_mid
    """

    opens, highs, lows, closes = _ohlc(d)

    if len(closes) < 15:
        return {
            "tf": _tf_name(d),
            "direction": "unknown",
            "levels": {},
            "ote_low": None,
            "ote_high": None,
            "ote_mid": None,
        }

    atr = _atr(d)

    if atr <= 0:
        ranges = [
            highs[i] - lows[i]
            for i in range(max(0, len(highs) - 14), len(highs))
        ]
        atr = sum(ranges) / len(ranges) if ranges else 0.0

    pivots = _valid_pivots(highs, lows)

    leg = _select_active_leg(
        pivots,
        min_leg_size=atr * DEFAULT_FIB_MIN_LEG_ATR,
    )

    if not leg:
        return {
            "tf": _tf_name(d),
            "direction": "unknown",
            "levels": {},
            "ote_low": None,
            "ote_high": None,
            "ote_mid": None,
        }

    start = _f(leg["start"])
    end = _f(leg["end"])
    size = abs(end - start)

    if size <= 0:
        return {
            "tf": _tf_name(d),
            "direction": "unknown",
            "levels": {},
            "ote_low": None,
            "ote_high": None,
            "ote_mid": None,
        }

    ratios = (
        0.236,
        0.382,
        0.500,
        0.618,
        0.650,
        0.705,
        0.786,
    )

    levels = {}

    for ratio in ratios:
        if leg["direction"] == "bullish":
            price = end - size * ratio
        else:
            price = end + size * ratio

        levels[str(ratio)] = price

    # OTE region: 0.618 to 0.705.
    ote_a = levels["0.618"]
    ote_b = levels["0.705"]

    ote_low = min(ote_a, ote_b)
    ote_high = max(ote_a, ote_b)
    ote_mid = (ote_low + ote_high) / 2.0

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
        "ote_mid": ote_mid,
    }


# ============================================================
# COMPLETE STRUCTURAL ANALYSIS
# ============================================================

def analyze_pro_structure(
    data: Any,
) -> Dict[str, Any]:
    """
    Run the structural modules on one timeframe.

    `data` may be:
        - one timeframe dictionary
        - a dictionary containing multiple timeframe dictionaries

    This function intentionally does not generate a trade entry.
    """

    # Single timeframe input.
    if isinstance(data, dict) and "cs" in data:
        timeframes = {
            _tf_name(data): data,
        }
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
        try:
            sr = detect_key_sr_levels(d)
        except Exception as exc:
            sr = {
                "tf": tf,
                "supports": [],
                "resistances": [],
                "error": str(exc),
            }

        try:
            phase = detect_market_phase(d)
        except Exception as exc:
            phase = {
                "phase": "unknown",
                "label": "نامشخص",
                "confidence": 0,
                "reason": str(exc),
            }

        try:
            lit_long = detect_lit_setup(d, "LONG")
        except Exception:
            lit_long = None

        try:
            lit_short = detect_lit_setup(d, "SHORT")
        except Exception:
            lit_short = None

        try:
            fib = compute_fib_levels(d)
        except Exception as exc:
            fib = {
                "tf": tf,
                "direction": "unknown",
                "levels": {},
                "error": str(exc),
            }

        results[tf] = {
            "tf": tf,
            "sr": sr,
            "phase": phase,
            "lit_long": lit_long,
            "lit_short": lit_short,
            "fib": fib,
        }

    # Preserve convenient direct keys for single-timeframe use.
    if len(results) == 1:
        only = next(iter(results.values()))
        return {
            "tf": only["tf"],
            "sr": only["sr"],
            "phase": only["phase"],
            "lit_long": only["lit_long"],
            "lit_short": only["lit_short"],
            "fib": only["fib"],
            "timeframes": results,
        }

    return {
        "timeframes": results,
    }


# ============================================================
# PUBLIC ALIASES
# ============================================================

def analyze_structure(d: Any) -> Dict[str, Any]:
    """Backward-compatible alias."""
    return analyze_pro_structure(d)


def get_market_phase(d: Any) -> Dict[str, Any]:
    """Backward-compatible alias."""
    return detect_market_phase(d)
