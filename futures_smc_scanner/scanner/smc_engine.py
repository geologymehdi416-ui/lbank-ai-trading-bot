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

    if not candidates and fib_cands:
        span = max(0.35 * atr_value, price * 0.002)
        for lbl, fl in fib_cands:
            dist = abs(price - fl)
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

    fallback_ref = (entry_low + entry_high) / 2.0
    if not best_zone:
        return entry_low, entry_high, fallback_ref, None, stop_loss

    r_low, r_high, tf_used, kind = best_zone
    r_ref = (r_high - 0.30 * (r_high - r_low)) if bullish else (r_low + 0.30 * (r_high - r_low))
    min_buffer = price * 0.0025

    if bullish and r_ref < price and r_low > stop_loss:
        tight_sl = max(stop_loss, r_low - 0.35 * max(r_high - r_low, price * 0.002))
        if r_ref - tight_sl >= min_buffer and tight_sl < r_ref:
            return r_low, r_high, r_ref, f"لایه ۳ ({tf_used} {kind})", tight_sl
    elif not bullish and r_ref > price and r_high < stop_loss:
        tight_sl = min(stop_loss, r_high + 0.35 * max(r_high - r_low, price * 0.002))
        if tight_sl - r_ref >= min_buffer and tight_sl > r_ref:
            return r_low, r_high, r_ref, f"لایه ۳ ({tf_used} {kind})", tight_sl

    return entry_low, entry_high, fallback_ref, None, stop_loss


def _pick_distinct_targets(
    bullish: bool,
    entry_reference: float,
    risk_distance: float,
    raw_targets: List[float],
    min_rr1: float,
    min_rr2: float,
) -> Optional[Tuple[float, float, float, float]]:
    """Selects TP1 and TP2 with a clear gap between them so TP2 is distinct."""
    valid = sorted(
        set(
            t
            for t in raw_targets
            if _finite(t)
            and (t > entry_reference if bullish else 0.0 < t < entry_reference)
        ),
        reverse=not bullish,
    )

    tp1_candidates = [
        t for t in valid if abs(t - entry_reference) >= min_rr1 * risk_distance
    ]
    if not tp1_candidates:
        return None

    tp1 = tp1_candidates[0]
    min_step = max(0.35 * risk_distance, entry_reference * 0.002)
    tp2_candidates = [
        t
        for t in valid
        if abs(t - tp1) >= min_step
        and abs(t - entry_reference) >= max(min_rr2 * risk_distance, abs(tp1 - entry_reference) * 1.15)
    ]
    if not tp2_candidates:
        return None

    tp2 = tp2_candidates[0]
    rr1 = abs(tp1 - entry_reference) / risk_distance
    rr2 = abs(tp2 - entry_reference) / risk_distance
    return tp1, tp2, rr1, rr2


def _empty_setup(
    direction: str,
    config: ScannerConfig,
    reasons: List[str],
    status: str = "INSUFFICIENT_DATA",
) -> DirectionSetup:
    risk_usdt = round(config.account_equity_usdt * config.risk_per_trade_pct / 100.0, 4)
    return DirectionSetup(
        direction=direction,
        status=status,
        entry_low=None,
        entry_high=None,
        entry_reference=None,
        stop_loss=None,
        target_1=None,
        target_2=None,
        rr_tp1=None,
        rr_tp2=None,
        suggested_risk_pct=config.risk_per_trade_pct,
        suggested_risk_usdt=risk_usdt,
        suggested_position_size_base=None,
        confluence_score=0.0,
        rationale=[],
        activation_conditions=[],
        invalidation_conditions=[],
        no_trade_reasons=list(dict.fromkeys(reasons)),
    )


def _evaluate_direction(
    direction: str,
    ctx: Optional[MarketDerivativeContext],
    tf_snapshots: Dict[str, dict],
    tf_smc: Dict[str, dict],
    mtf_bias: Dict[str, str],
    market_tradeable: bool,
    market_block_reasons: List[str],
    config: ScannerConfig,
    ltf_smc: Optional[Dict[str, Dict[str, Any]]] = None,
) -> DirectionSetup:
    required = ("4h", "1h", "15m")
    if ctx is None:
        return _empty_setup(direction, config, ["اطلاعات بازار فیوچرز در دسترس نیست"])
    if any(tf not in tf_snapshots or tf not in tf_smc for tf in required):
        return _empty_setup(direction, config, ["تحلیل تایم‌فریم‌های 4h، 1h و 15m کامل نیست"])

    bullish = direction == "LONG"
    expected = "BULLISH" if bullish else "BEARISH"
    opposite = "BEARISH" if bullish else "BULLISH"
    dir_fa = "لانگ (خرید)" if bullish else "شورت (فروش)"
    reasons = list(dict.fromkeys(market_block_reasons))
    rationale: List[str] = []
    score = 0.0

    b4, b1, b15 = mtf_bias.get("4h"), mtf_bias.get("1h"), mtf_bias.get("15m")
    htf_aligned = (b4 == expected and b1 == expected)
    htf_partial = (b4 == expected or b1 == expected)
    htf_opposed = (b4 == opposite and b1 == opposite)

    if htf_aligned:
        score += 28
        rationale.append(f"هم‌راستایی کامل تایم‌فریم‌های 4h و 1h با جهت {dir_fa}")
    elif htf_partial:
        score += 15
        rationale.append(f"هم‌سویی جزئی تایم‌فریم بالا (4h={_fa_bias(b4)}، 1h={_fa_bias(b1)})")
    else:
        score -= 8
        reasons.append("ساختار 4h و 1h با این جهت هم‌راستا نیست")

    if htf_opposed:
        score -= 10
        reasons.append("تایم‌فریم‌های بالاتر کاملاً در خلاف این جهت هستند")

    if b15 == expected:
        score += 18
        rationale.append(f"ساختار 15m جهت {_fa_bias(expected)} را تایید می‌کند")
    else:
        score -= 6
        reasons.append("ساختار 15m این جهت را تایید نمی‌کند")

    snap = tf_snapshots["15m"]
    smc = tf_smc["15m"]
    price = float(snap["close"])
    atr_value = float(_snapshot_value(snap, "atr14", "atr", default=0.0))

    if not _finite(price) or not _finite(atr_value) or price <= 0 or atr_value <= 0:
        return _empty_setup(direction, config, reasons + ["قیمت یا ATR نامعتبر است"])

    vol_ratio = _snapshot_value(snap, "vol_ratio", default=None)
    if _finite(vol_ratio):
        rationale.append(f"حجم معاملات {float(vol_ratio):.2f} برابر میانگین ۲۰ کندل")

    vol_info = smc.get("vol") or {"state": "OK"}
    vol_ok = vol_info.get("state") == "OK"
    if vol_info.get("state") == "DEAD":
        score -= 5
        reasons.append("نوسان بازار بسیار کم و بدون کندل انبساطی است")
    elif vol_info.get("state") == "EXTREME":
        score -= 5
        reasons.append("نوسان بازار افراطی و ناپایدار است")
    elif vol_info.get("breakout"):
        score += 5
        rationale.append("کندل انبساطی (بریک‌اوت) با نوسان سالم")

    sweep_matches = [
        s
        for s in smc["sweeps"]
        if (("Sellside Sweep" in s) if bullish else ("Buyside Sweep" in s))
    ]
    if sweep_matches:
        score += 22
        rationale.append(sweep_matches[-1])
    else:
        reasons.append("شکار نقدینگی معتبر هم‌جهت در تایم‌فریم 15m دیده نشد")

    fibs = smc["fibs"]
    zone_pick = _select_best_15m_zone(bullish, price, atr_value, smc, fibs)
    if zone_pick is None:
        return _empty_setup(
            direction,
            config,
            reasons + ["ناحیه اردربلاک، FVG یا فیبوناچی معتبر نزدیک به قیمت وجود ندارد"],
            "NO_TRADE",
        )

    entry_low, entry_high, entry_reference, zone_type, zone_ok, fib_hit = zone_pick
    if entry_low <= 0 or entry_high <= entry_low:
        return _empty_setup(direction, config, reasons + ["محدوده ورود نامعتبر است"], "NO_TRADE")

    score += 18 if "هم‌پوشانی" in zone_type else 13
    fib_txt = f" | همگرایی {fib_hit}" if fib_hit else ""
    if fib_hit:
        score += 8
    rationale.append(
        f"ناحیه نقطه‌زن 15m: {zone_type}{fib_txt} [{_fmt_px(entry_low)} تا {_fmt_px(entry_high)}] (ورود مرجع: {_fmt_px(entry_reference)})"
    )

    zone_fa = (
        "دیسکانت (پایین)"
        if fibs["zone"] == "DISCOUNT"
        else "پریمیوم (بالا)"
        if fibs["zone"] == "PREMIUM"
        else "تعادل (میانه)"
    )
    if zone_ok:
        score += 12
        rationale.append(f"قیمت در محدوده مناسب {zone_fa} قرار دارد")
    else:
        score -= 4
        reasons.append(f"قیمت در محدوده ایده‌آل نیست (وضعیت فعلی: {zone_fa})")

    max_stop_dist = float(getattr(config, "max_stop_atr_mult", 6.5)) * atr_value

    if bullish:
        stop_loss = min(entry_low - 0.35 * atr_value, float(fibs["leg_low"]) - 0.20 * atr_value)
        if stop_loss <= 0 or stop_loss >= entry_reference:
            return _empty_setup(direction, config, reasons + ["حد ضرر ساختاری لانگ نامعتبر است"], "NO_TRADE")
        entry_low, entry_high, entry_reference, ltf_tag, stop_loss = refine_entry_layer3(
            direction, entry_low, entry_high, stop_loss, price, ltf_smc or {}
        )
        if ltf_tag:
            score += 9
            rationale.append(f"پالایش نقطه‌زن ورود با {ltf_tag} -> ورود {_fmt_px(entry_reference)}")
        risk_distance = entry_reference - stop_loss
        if risk_distance <= 0:
            return _empty_setup(direction, config, reasons + ["فاصله ریسک تا حد ضرر نامعتبر است"], "NO_TRADE")
        raw_targets = [float(fibs["bull_ext_1272"]), float(fibs["bull_ext_1618"])]
        raw_targets += [s.price for s in smc["swings"] if s.kind == "HIGH" and s.price > entry_reference]
    else:
        stop_loss = max(entry_high + 0.35 * atr_value, float(fibs["leg_high"]) + 0.20 * atr_value)
        if stop_loss <= entry_reference:
            return _empty_setup(direction, config, reasons + ["حد ضرر ساختاری شورت نامعتبر است"], "NO_TRADE")
        entry_low, entry_high, entry_reference, ltf_tag, stop_loss = refine_entry_layer3(
            direction, entry_low, entry_high, stop_loss, price, ltf_smc or {}
        )
        if ltf_tag:
            score += 9
            rationale.append(f"پالایش نقطه‌زن ورود با {ltf_tag} -> ورود {_fmt_px(entry_reference)}")
        risk_distance = stop_loss - entry_reference
        if risk_distance <= 0:
            return _empty_setup(direction, config, reasons + ["فاصله ریسک تا حد ضرر نامعتبر است"], "NO_TRADE")
        raw_targets = [float(fibs["bear_ext_1272"]), float(fibs["bear_ext_1618"])]
        raw_targets += [s.price for s in smc["swings"] if s.kind == "LOW" and 0 < s.price < entry_reference]

    if risk_distance > max_stop_dist:
        return _empty_setup(
            direction,
            config,
            reasons
            + [f"فاصله حد ضرر ({risk_distance / atr_value:.1f} ATR) از سقف مجاز بیشتر است"],
            "NO_TRADE",
        )

    picked = _pick_distinct_targets(
        bullish=bullish,
        entry_reference=entry_reference,
        risk_distance=risk_distance,
        raw_targets=raw_targets,
        min_rr1=config.min_rr_tp1,
        min_rr2=config.min_rr_tp2,
    )
    if picked is None:
        return _empty_setup(
            direction,
            config,
            reasons + ["تارگت‌های ساختاری مجزا برای TP1 و TP2 یافت نشد"],
            "NO_TRADE",
        )

    target_1, target_2, rr1, rr2 = picked

    score = round(min(100.0, max(0.0, score)), 1)
    score_ok = score >= config.min_confluence_score
    if not score_ok:
        reasons.append(f"امتیاز همگرایی {score} کمتر از حداقل {config.min_confluence_score} است")

    reasons = list(dict.fromkeys(reasons))
    structure_ok = (htf_aligned or htf_partial) and (b15 == expected) and not htf_opposed

    summary_line = (
        f"خلاصه تحلیل {dir_fa}: ساختار 4H={_fa_bias(b4)}، 1H={_fa_bias(b1)}، 15m={_fa_bias(b15)} "
        f"| محدوده {zone_fa} | ورود {_fmt_px(entry_reference)} | حد ضرر {_fmt_px(stop_loss)} "
        f"| TP1={_fmt_px(target_1)} (RR {rr1:.2f}) | TP2={_fmt_px(target_2)} (RR {rr2:.2f})"
    )
    rationale.insert(0, summary_line)

    if market_tradeable and score_ok and structure_ok and vol_ok and bool(sweep_matches):
        status = "CONFIRMED"
    elif (
        market_tradeable
        and not htf_opposed
        and score >= max(62.0, config.min_confluence_score - 4.0)
        and (b15 == expected or htf_aligned or bool(sweep_matches))
    ):
        status = "CONDITIONAL"
    else:
        status = "NO_TRADE"

    if bullish:
        activation = [
            f"بازگشت قیمت به محدوده [{_fmt_px(entry_low)} تا {_fmt_px(entry_high)}] (نقطه مرجع {_fmt_px(entry_reference)})",
            "بسته شدن کندل تایید صعودی پس از شکار نقدینگی فروش (SSL) یا واکنش به فیبو/OB",
        ]
        invalidation = [
            f"بسته شدن کندل زیر حد ضرر {_fmt_px(stop_loss)}",
            "تغییر ساختار 15m به نزولی (CHoCH/BOS نزولی)",
        ]
    else:
        activation = [
            f"بازگشت قیمت به محدوده [{_fmt_px(entry_low)} تا {_fmt_px(entry_high)}] (نقطه مرجع {_fmt_px(entry_reference)})",
            "بسته شدن کندل تایید نزولی پس از شکار نقدینگی خرید (BSL) یا واکنش به پریمیوم/فیبو",
        ]
        invalidation = [
            f"بسته شدن کندل بالای حد ضرر {_fmt_px(stop_loss)}",
            "تغییر ساختار 15m به صعودی (CHoCH/BOS صعودی)",
        ]

    risk_usdt = round(config.account_equity_usdt * config.risk_per_trade_pct / 100.0, 4)
    return DirectionSetup(
        direction=direction,
        status=status,
        entry_low=round(entry_low, 10),
        entry_high=round(entry_high, 10),
        entry_reference=round(entry_reference, 10),
        stop_loss=round(stop_loss, 10),
        target_1=round(target_1, 10),
        target_2=round(target_2, 10),
        rr_tp1=round(rr1, 2),
        rr_tp2=round(rr2, 2),
        suggested_risk_pct=config.risk_per_trade_pct,
        suggested_risk_usdt=risk_usdt,
        suggested_position_size_base=None,
        confluence_score=score,
        rationale=rationale,
        activation_conditions=activation,
        invalidation_conditions=invalidation,
        no_trade_reasons=reasons,
    )


def analyze_symbol(
    symbol: str,
    ctx: Optional[MarketDerivativeContext],
    tf_candles: Dict[str, List[Candle]],
    data_issues: List[str],
    config: ScannerConfig,
) -> CoinScanResult:
    tf_bias: Dict[str, str] = {}
    tf_snapshots: Dict[str, dict] = {}
    tf_smc: Dict[str, dict] = {}
    ltf_smc: Dict[str, Dict[str, Any]] = {}
    market_reasons = list(data_issues or [])
    required_tfs = ("15m", "1h", "4h")

    if ctx is None:
        market_reasons.append("اطلاعات بازار فیوچرز در دسترس نیست")
    elif not getattr(ctx, "is_real_perpetual", False):
        market_reasons.append("قرارداد دائمی معتبر تایید نشد")
    else:
        spread = getattr(ctx, "spread_pct", None)
        funding = getattr(ctx, "funding_rate", None)
        quote_volume = getattr(ctx, "quote_volume_24h", None)

        if spread is None or not _finite(spread):
            market_reasons.append("اسپرد دفتر سفارش در دسترس نیست")
        elif float(spread) > config.max_spread_pct:
            market_reasons.append(f"اسپرد بیش از حد مجاز است: {float(spread):.5f}%")

        if funding is not None and _finite(funding) and abs(float(funding)) > config.max_abs_funding_rate:
            market_reasons.append(f"فاندینگ‌ریت افراطی است: {float(funding):.6f}")

        if quote_volume is None or not _finite(quote_volume):
            market_reasons.append("حجم معاملات ۲۴ ساعته در دسترس نیست")
        elif float(quote_volume) < config.min_24h_quote_volume_usdt:
            market_reasons.append("حجم معاملات ۲۴ ساعته کمتر از حداقل تعیین‌شده است")

        now_ms = time.time_ns() // 1_000_000
        price_ts = getattr(ctx, "price_fetched_at_ms", None) or getattr(ctx, "fetched_at_ms", None)
        book_ts = getattr(ctx, "orderbook_fetched_at_ms", None)
        if price_ts is not None and (now_ms - int(price_ts) > config.max_market_data_age_ms or now_ms < int(price_ts)):
            market_reasons.append("داده قیمت قدیمی یا نامعتبر است")
        if book_ts is not None and (now_ms - int(book_ts) > config.max_orderbook_age_ms or now_ms < int(book_ts)):
            market_reasons.append("داده دفتر سفارش قدیمی یا نامعتبر است")

    for tf in required_tfs:
        candles = tf_candles.get(tf, [])
        minimum = max(int(config.min_candles_required), 220)
        if len(candles) < minimum:
            tf_bias[tf] = "UNAVAILABLE"
            continue

        try:
            df = candles_to_df(candles)
            if df is None or len(df) < 220:
                tf_bias[tf] = "UNAVAILABLE"
                continue

            snapshot = compute_indicator_snapshot(df)
            if snapshot is None:
                tf_bias[tf] = "UNAVAILABLE"
                continue

            if "atr14" not in snapshot and "atr" in snapshot:
                snapshot["atr14"] = snapshot["atr"]

            swings = detect_swings(df)
            bias, events = detect_structure_bos_choch(df, swings)
            sweeps = detect_liquidity_sweeps(df, swings)
            atr_value = _snapshot_value(snapshot, "atr14", "atr", default=None)
            obs, fvgs = detect_order_blocks_and_fvgs(df, atr_value)
            fibs = compute_premium_discount_and_fibs(df, swings)

            tf_bias[tf] = bias
            tf_snapshots[tf] = snapshot
            tf_smc[tf] = {
                "swings": swings,
                "events": events,
                "sweeps": sweeps,
                "obs": obs,
                "fvgs": fvgs,
                "fibs": fibs,
                "vol": assess_volatility(df),
            }
        except (KeyError, TypeError, ValueError, IndexError, ArithmeticError) as exc:
            tf_bias[tf] = "UNAVAILABLE"
            market_reasons.append(f"خطا در تحلیل {tf}: {type(exc).__name__}")

    for ltf in ("5m", "1m"):
        c_ltf = tf_candles.get(ltf) or []
        if len(c_ltf) >= 20:
            try:
                df_ltf = candles_to_df(c_ltf)
                if df_ltf is not None and len(df_ltf) >= 20:
                    sw_ltf = detect_swings(df_ltf, left=2, right=2)
                    obs_ltf, fvgs_ltf = detect_order_blocks_and_fvgs(df_ltf)
                    ltf_smc[ltf] = {"swings": sw_ltf, "obs": obs_ltf, "fvgs": fvgs_ltf}
            except Exception:
                pass

    missing = [tf for tf in required_tfs if tf not in tf_snapshots]
    if missing:
        market_reasons.append("داده یا اندیکاتور ناکافی در تایم‌فریم‌های: " + ", ".join(missing))

    market_tradeable = False if (ctx is None or missing) else (len(market_reasons) == 0)

    if tf_bias.get("4h") == "BULLISH" and tf_bias.get("1h") == "BULLISH":
        mtf_alignment = "ALIGNED_BULLISH"
    elif tf_bias.get("4h") == "BEARISH" and tf_bias.get("1h") == "BEARISH":
        mtf_alignment = "ALIGNED_BEARISH"
    elif not any(v in ("BULLISH", "BEARISH") for v in tf_bias.values()):
        mtf_alignment = "UNAVAILABLE"
    else:
        mtf_alignment = "MIXED"

    long_setup = _evaluate_direction(
        "LONG", ctx, tf_snapshots, tf_smc, tf_bias,
        market_tradeable, market_reasons, config, ltf_smc=ltf_smc
    )
    short_setup = _evaluate_direction(
        "SHORT", ctx, tf_snapshots, tf_smc, tf_bias,
        market_tradeable, market_reasons, config, ltf_smc=ltf_smc
    )

    if (
        long_setup.status in ("CONFIRMED", "CONDITIONAL")
        and short_setup.status in ("CONFIRMED", "CONDITIONAL")
    ):
        if long_setup.confluence_score >= short_setup.confluence_score:
            short_setup.status = "NO_TRADE"
            short_setup.no_trade_reasons = list(
                dict.fromkeys(short_setup.no_trade_reasons + ["اولویت با ستاپ لانگ هم‌امتیاز بالاتر است"])
            )
        else:
            long_setup.status = "NO_TRADE"
            long_setup.no_trade_reasons = list(
                dict.fromkeys(long_setup.no_trade_reasons + ["اولویت با ستاپ شورت هم‌امتیاز بالاتر است"])
            )

    data_sufficient = ctx is not None and not missing
    data_valid = data_sufficient and not (data_issues or [])
    analysis_status = "AVAILABLE" if data_sufficient else "INSUFFICIENT_DATA"

    return CoinScanResult(
        symbol=symbol,
        exchange_source=ctx.exchange_source if ctx is not None else "none",
        market_tradeable=market_tradeable,
        data_valid=data_valid,
        timeframe_bias=tf_bias,
        mtf_alignment=mtf_alignment,
        funding_rate=getattr(ctx, "funding_rate", None) if ctx is not None else None,
        spread_pct=getattr(ctx, "spread_pct", None) if ctx is not None else None,
        long_setup=long_setup,
        short_setup=short_setup,
        data_issues=list(data_issues or []),
        data_sufficient=data_sufficient,
        analysis_status=analysis_status,
    )
