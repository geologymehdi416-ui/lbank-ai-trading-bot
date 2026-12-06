"""Multi-timeframe SMC analysis for USDT perpetual futures.

Analysis only. This module never submits orders and never calculates executable
position size. It expects closed candles supplied by the data client.
"""
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple, Any
import math
import time

import pandas as pd

from .config import ScannerConfig
from .indicators import candles_to_df, compute_indicator_snapshot
from .models import Candle, CoinScanResult, DirectionSetup, MarketDerivativeContext


@dataclass
class SwingPoint:
    index: int
    price: float
    kind: str


@dataclass
class OrderBlock:
    direction: str
    low: float
    high: float
    index: int


@dataclass
class FairValueGap:
    direction: str
    low: float
    high: float
    index: int


def _finite(value: Any) -> bool:
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def _snapshot_value(snapshot: dict, *names: str, default=None):
    """Accept the current indicator names and legacy aliases."""
    for name in names:
        if name in snapshot and snapshot[name] is not None:
            return snapshot[name]
    return default


def _fa_bias(bias: Optional[str]) -> str:
    mapping = {
        "BULLISH": "صعودی",
        "BEARISH": "نزولی",
        "RANGE": "رنج",
        "UNAVAILABLE": "نامشخص",
    }
    return mapping.get(str(bias or "UNAVAILABLE"), str(bias))


def _fmt_px(val: float) -> str:
    return f"{val:.8g}"


def detect_swings(
    df: pd.DataFrame, left: int = 3, right: int = 3
) -> List[SwingPoint]:
    """Pivot is returned only after its right-hand confirmation bars exist."""
    result: List[SwingPoint] = []
    if df is None or len(df) < left + right + 1:
        return result

    highs = df["high"].to_numpy(dtype=float)
    lows = df["low"].to_numpy(dtype=float)

    for i in range(left, len(df) - right):
        high_window = highs[i - left : i + right + 1]
        low_window = lows[i - left : i + right + 1]
        if highs[i] == high_window.max() and (high_window == highs[i]).sum() == 1:
            result.append(SwingPoint(i, float(highs[i]), "HIGH"))
        if lows[i] == low_window.min() and (low_window == lows[i]).sum() == 1:
            result.append(SwingPoint(i, float(lows[i]), "LOW"))

    return sorted(result, key=lambda x: x.index)


def detect_structure_bos_choch(
    df: pd.DataFrame, swings: List[SwingPoint]
) -> Tuple[str, List[str]]:
    """Determine swing structure and detect a close crossing the latest level."""
    if df is None or len(df) < 3:
        return "RANGE", ["تعداد کندل‌ها برای تشخیص ساختار کافی نیست"]

    last_i = len(df) - 1
    confirmed = [s for s in swings if s.index + 3 <= last_i]
    highs = [s for s in confirmed if s.kind == "HIGH"]
    lows = [s for s in confirmed if s.kind == "LOW"]
    if len(highs) < 2 or len(lows) < 2:
        return "RANGE", ["سقف و کف تاییدشده کافی وجود ندارد"]

    prev_close = float(df["close"].iloc[-2])
    close = float(df["close"].iloc[-1])
    ph, lh = highs[-2].price, highs[-1].price
    pl, ll = lows[-2].price, lows[-1].price
    bull_structure = lh > ph and ll > pl
    bear_structure = lh < ph and ll < pl

    bull_break = prev_close <= lh < close
    bear_break = prev_close >= ll > close
    events: List[str] = []

    if bull_break:
        events.append("تغییر ساختار صعودی (CHoCH)" if bear_structure else "شکست ساختار صعودی (BOS)")
    if bear_break:
        events.append("تغییر ساختار نزولی (CHoCH)" if bull_structure else "شکست ساختار نزولی (BOS)")

    if bull_break and not bear_break:
        return "BULLISH", events
    if bear_break and not bull_break:
        return "BEARISH", events
    if bull_structure and not bear_structure:
        return "BULLISH", ["ساختار صعودی (سقف و کف بالاتر)"]
    if bear_structure and not bull_structure:
        return "BEARISH", ["ساختار نزولی (سقف و کف پایین‌تر)"]
    return "RANGE", events or ["ساختار رنج یا نوسانی"]


def detect_liquidity_sweeps(
    df: pd.DataFrame,
    swings: List[SwingPoint],
    lookback_recent: int = 16,
    left: int = 3,
    right: int = 3,
) -> List[str]:
    """Detect high-quality Buyside (for SHORT) and Sellside (for LONG) liquidity sweeps."""
    sweeps: List[str] = []
    if df is None or len(df) < 4:
        return sweeps

    start = max(1, len(df) - lookback_recent)
    for i in range(start, len(df)):
        o = float(df["open"].iloc[i])
        high = float(df["high"].iloc[i])
        low = float(df["low"].iloc[i])
        close = float(df["close"].iloc[i])
        rng = max(high - low, 1e-12)
        prior = [s for s in swings if s.index + right < i]

        # Buyside Sweep -> bearish liquidity grab for SHORT setups
        for swing in reversed([s for s in prior if s.kind == "HIGH"][-5:]):
            if high > swing.price and close < swing.price:
                later = df["high"].iloc[swing.index + right + 1 : i]
                if len(later) and float(later.max()) > swing.price:
                    continue
                upper_wick_ratio = (high - max(o, close)) / rng
                rej_note = " با شدو ردّی قوی" if upper_wick_ratio >= 0.35 or close < o else ""
                sweeps.append(
                    f"شکار نقدینگی خرید (Buyside Sweep) روی {_fmt_px(swing.price)}{rej_note} (مناسب فروش/SHORT)"
                )
                break

        # Sellside Sweep -> bullish liquidity grab for LONG setups
        for swing in reversed([s for s in prior if s.kind == "LOW"][-5:]):
            if low < swing.price and close > swing.price:
                later = df["low"].iloc[swing.index + right + 1 : i]
                if len(later) and float(later.min()) < swing.price:
                    continue
                lower_wick_ratio = (min(o, close) - low) / rng
                rej_note = " با شدو ردّی قوی" if lower_wick_ratio >= 0.35 or close > o else ""
                sweeps.append(
                    f"شکار نقدینگی فروش (Sellside Sweep) روی {_fmt_px(swing.price)}{rej_note} (مناسب خرید/LONG)"
                )
                break

    return sweeps


def detect_order_blocks_and_fvgs(
    df: pd.DataFrame,
    atr_value: Optional[float] = None,
) -> Tuple[List[OrderBlock], List[FairValueGap]]:
    """Detect displacement OBs and three-candle FVGs."""
    obs: List[OrderBlock] = []
    fvgs: List[FairValueGap] = []
    if df is None or len(df) < 10:
        return obs, fvgs

    bodies = (df["close"] - df["open"]).abs()
    avg_body = float(bodies.iloc[-50:].mean())
    if not _finite(avg_body) or avg_body <= 0:
        return obs, fvgs
    min_gap = max(avg_body * 0.12, (float(atr_value) * 0.04 if _finite(atr_value) else 0.0))

    for i in range(1, len(df) - 1):
        prev_high = float(df["high"].iloc[i - 1])
        prev_low = float(df["low"].iloc[i - 1])
        next_high = float(df["high"].iloc[i + 1])
        next_low = float(df["low"].iloc[i + 1])

        if next_low - prev_high >= min_gap:
            low, high = prev_high, next_low
            later_lows = df["low"].iloc[i + 2 :]
            if len(later_lows) == 0 or float(later_lows.min()) > low:
                fvgs.append(FairValueGap("BULLISH", low, high, i))
        elif prev_low - next_high >= min_gap:
            low, high = next_high, prev_low
            later_highs = df["high"].iloc[i + 2 :]
            if len(later_highs) == 0 or float(later_highs.max()) < high:
                fvgs.append(FairValueGap("BEARISH", low, high, i))

    displacement_threshold = avg_body * 1.25
    for i in range(1, len(df) - 1):
        o, c = float(df["open"].iloc[i]), float(df["close"].iloc[i])
        no, nc = float(df["open"].iloc[i + 1]), float(df["close"].iloc[i + 1])
        if abs(nc - no) < displacement_threshold:
            continue

        if c < o and nc > no:
            low, high, direction = float(df["low"].iloc[i]), float(df["high"].iloc[i]), "BULLISH"
            subsequent = df.iloc[i + 2 :]
            mitigated = len(subsequent) > 0 and float(subsequent["close"].min()) < low
        elif c > o and nc < no:
            low, high, direction = float(df["low"].iloc[i]), float(df["high"].iloc[i]), "BEARISH"
            subsequent = df.iloc[i + 2 :]
            mitigated = len(subsequent) > 0 and float(subsequent["close"].max()) > high
        else:
            continue

        if not mitigated:
            obs.append(OrderBlock(direction, low, high, i))

    return obs[-12:], fvgs[-12:]


def compute_premium_discount_and_fibs(
    df: pd.DataFrame,
    swings: List[SwingPoint],
    lookback: int = 80,
) -> Dict[str, Any]:
    if df is None or len(df) < 10:
        raise ValueError("Insufficient candles for dealing range")

    recent = df.iloc[-lookback:]
    range_high = float(recent["high"].max())
    range_low = float(recent["low"].min())
    if not _finite(range_high) or not _finite(range_low) or range_high <= range_low:
        raise ValueError("Invalid dealing range")

    equilibrium = (range_high + range_low) / 2.0
    price = float(df["close"].iloc[-1])
    zone = "DISCOUNT" if price < equilibrium else "PREMIUM" if price > equilibrium else "EQUILIBRIUM"

    confirmed = sorted(
        [s for s in swings if s.index + 2 < len(df)], key=lambda s: s.index
    )

    legs = [(a, b) for a, b in zip(confirmed, confirmed[1:]) if a.kind != b.kind]
    if legs:
        a, b = max(legs[-4:], key=lambda p: abs(p[0].price - p[1].price))
        if a.kind == "LOW":
            leg_low, leg_high, leg_direction = a.price, b.price, "BULLISH"
        else:
            leg_high, leg_low, leg_direction = a.price, b.price, "BEARISH"
    else:
        leg_low, leg_high = range_low, range_high
        leg_direction = "BULLISH" if price >= equilibrium else "BEARISH"

    diff = leg_high - leg_low
    if diff <= 0:
        raise ValueError("Invalid Fibonacci range")

    result: Dict[str, Any] = {
        "range_high": range_high,
        "range_low": range_low,
        "eq_050": equilibrium,
        "zone": zone,
        "leg_high": leg_high,
        "leg_low": leg_low,
        "leg_direction": leg_direction,
    }
    for name, ratio in (("050", 0.5), ("0618", 0.618), ("0705", 0.705), ("0786", 0.786)):
        if leg_direction == "BULLISH":
            result[f"bull_fib_{name}"] = leg_high - ratio * diff
            result[f"bear_fib_{name}"] = leg_low + ratio * diff
        else:
            result[f"bull_fib_{name}"] = leg_low + ratio * diff
            result[f"bear_fib_{name}"] = leg_high - ratio * diff

    result["bull_ext_1272"] = leg_low + 1.272 * diff
    result["bull_ext_1618"] = leg_low + 1.618 * diff
    result["bear_ext_1272"] = leg_high - 1.272 * diff
    result["bear_ext_1618"] = leg_high - 1.618 * diff
    return result


def assess_volatility(df: pd.DataFrame, period: int = 14, baseline: int = 100) -> Dict[str, Any]:
    """Smart volatility filter (price-action friendly, not an indicator signal)."""
    out: Dict[str, Any] = {"state": "OK", "ratio": None, "atr_pct": None, "breakout": False}
    if df is None or len(df) < period + 5:
        return out
    high, low, close = df["high"].astype(float), df["low"].astype(float), df["close"].astype(float)
    prev_close = close.shift(1)
    tr = pd.concat(
        [high - low, (high - prev_close).abs(), (low - prev_close).abs()], axis=1
    ).max(axis=1)
    atr = tr.ewm(alpha=1.0 / period, adjust=False).mean()
    atr_now = float(atr.iloc[-1])
    base = float(atr.iloc[-baseline:].median())
    if not _finite(atr_now) or not _finite(base) or base <= 0 or atr_now <= 0:
        return out
    ratio = atr_now / base
    breakout = float(tr.iloc[-1]) >= 1.15 * atr_now
    out.update(
        ratio=round(ratio, 2),
        atr_pct=round(atr_now / float(close.iloc[-1]) * 100.0, 3),
        breakout=breakout,
    )
    if ratio < 0.55 and not breakout:
        out["state"] = "DEAD"
    elif ratio > 3.2:
        out["state"] = "EXTREME"
    return out


def _ov_high_ok(hi: float, price: float, max_dist: float) -> bool:
    return hi <= price * 1.003 and (price - hi) <= max_dist


def _ov_low_ok(lo: float, price: float, max_dist: float) -> bool:
    return lo >= price * 0.997 and (lo - price) <= max_dist


def _fib_sniper_candidates(
    bullish: bool,
    price: float,
    max_dist: float,
    fibs: Dict[str, Any],
) -> List[Tuple[str, float]]:
    """Return high-precision Fibonacci retracement / OTE levels suitable for entry."""
    prefix = "bull_fib_" if bullish else "bear_fib_"
    labels = [
        ("0618", "فیبو 0.618 (OTE)"),
        ("0705", "فیبو 0.705 (OTE)"),
        ("050", "فیبو 0.50"),
        ("0786", "فیبو 0.786"),
    ]
    out: List[Tuple[str, float]] = []
    for key, lbl in labels:
        val = fibs.get(f"{prefix}{key}")
        if not _finite(val):
            continue
        lvl = float(val)
        if bullish and _ov_high_ok(lvl, price, max_dist):
            out.append((lbl, lvl))
        elif not bullish and _ov_low_ok(lvl, price, max_dist):
            out.append((lbl, lvl))
    return out


def _select_best_15m_zone(
    bullish: bool,
    price: float,
    atr_value: float,
    smc: dict,
    fibs: Dict[str, Any],
) -> Optional[Tuple[float, float, float, str, bool, Optional[str]]]:
    """Returns (entry_low, entry_high, entry_reference, zone_type, in_ideal_pd_zone, fib_note)."""
    expected = "BULLISH" if bullish else "BEARISH"
    max_dist = 2.6 * atr_value
    ideal_zone = "DISCOUNT" if bullish else "PREMIUM"
    in_pd = fibs.get("zone") == ideal_zone
    fib_cands = _fib_sniper_candidates(bullish, price, max_dist, fibs)

    raw_obs = [
        (ob.low, ob.high, "اردربلاک (OB)")
        for ob in smc["obs"]
        if ob.direction == expected and ob.high > ob.low
    ]
    raw_fvgs = [
        (fvg.low, fvg.high, "شکاف ارزش منصفانه (FVG)")
        for fvg in smc["fvgs"]
        if fvg.direction == expected and fvg.high > fvg.low
    ]

    candidates: List[Tuple[int, float, float, float, float, str, Optional[str]]] = []

    for o_lo, o_hi, _ in raw_obs:
        for f_lo, f_hi, _ in raw_fvgs:
            ov_lo, ov_hi = max(o_lo, f_lo), min(o_hi, f_hi)
            if ov_hi > ov_lo:
                if bullish and _ov_high_ok(ov_hi, price, max_dist):
                    dist = price - ov_hi
                    ref = ov_hi - 0.30 * (ov_hi - ov_lo)
                    fib_hit = next((lbl for lbl, fl in fib_cands if ov_lo <= fl <= ov_hi), None)
                    candidates.append((0, dist, ov_lo, ov_hi, ref, "هم‌پوشانی OB+FVG", fib_hit))
                elif not bullish and _ov_low_ok(ov_lo, price, max_dist):
                    dist = ov_lo - price
                    ref = ov_lo + 0.30 * (ov_hi - ov_lo)
                    fib_hit = next((lbl for lbl, fl in fib_cands if ov_lo <= fl <= ov_hi), None)
                    candidates.append((0, dist, ov_lo, ov_hi, ref, "هم‌پوشانی OB+FVG", fib_hit))

    for lo, hi, label in raw_obs + raw_fvgs:
        if bullish and _ov_high_ok(hi, price, max_dist):
            dist = price - hi
            ref = hi - 0.35 * (hi - lo)
            prio = 1 if "اردربلاک" in label else 2
            fib_hit = next((lbl for lbl, fl in fib_cands if lo <= fl <= hi), None)
            candidates.append((prio, dist, lo, hi, ref, label, fib_hit))
        elif not bullish and _ov_low_ok(lo, price, max_dist):
            dist = lo - price
            ref = lo + 0.35 * (hi - lo)
            prio = 1 if "اردربلاک" in label else 2
            fib_hit = next((lbl for lbl, fl in fib_cands if lo <= fl <= hi), None)
            candidates.append((prio, dist, lo, hi, ref, label, fib_hit))

    # Fallback: sniper Fibonacci retracement level when direct OB/FVG is slightly out of reach
    if not candidates and fib_cands:
        span = max(0.35 * atr_value, price * 0.002)
        for lbl, fl in fib_cands:
            dist = abs(price - fl)
            if bullish:
                e_lo, e_hi, e_ref = fl - 0.5 * span, fl + 0.5 * span, fl
            else:
                e_lo, e_hi, e_ref = fl - 0.5 * span, fl + 0.5 * span, fl
            candidates.append((3, dist, e_lo, e_hi, e_ref, f"نقطه‌زن {lbl}", lbl))

    if not candidates:
        return None

    candidates.sort(key=lambda x: (x[0], x[1]))
    _, _, e_lo, e_hi, e_ref, z_type, fib_hit = candidates[0]
    if fib_hit and "نقطه‌زن" not in z_type:
        e_ref = 0.65 * e_ref + 0.35 * next(fl for lbl, fl in fib_cands if lbl == fib_hit)
    return e_lo, e_hi, e_ref, z_type, in_pd, fib_hit


def refine_entry_layer3(
    direction: str,
    entry_low: float,
    entry_high: float,
    stop_loss: float,
    price: float,
    ltf_smc: Dict[str, Dict[str, Any]],
) -> Tuple[float, float, float, Optional[str], float]:
    """Layer-3 (5m/1m) refinement: narrows entry zone to a fine LTF OB/FVG."""
    bullish = direction == "LONG"
    target_dir = "BULLISH" if bullish else "BEARISH"
    best_zone: Optional[Tuple[float, float, str, str]] = None

    for tf_name in ("5m", "1m"):
        layer = ltf_smc.get(tf_name)
        if not layer:
            continue
        for ob in layer.get("obs", []):
            if ob.direction == target_dir:
                lo, hi = max(ob.low, entry_low), min(ob.high, entry_high)
                if hi > lo:
                    best_zone = (lo, hi, tf_name, "اردربلاک")
                    break
        if best_zone:
            break
        for fvg in layer.get("fvgs", []):
            if fvg.direction == target_dir:
                lo, hi = max(fvg.low, entry_low), min(fvg.high, entry_high)
                if hi > lo:
                    best_zone = (lo, hi, tf_name, "FVG")
                    break
        if best_zone:
            break

    fallback_ref = (
