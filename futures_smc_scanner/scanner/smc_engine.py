"""Multi-timeframe SMC analysis for USDT perpetual futures.

Analysis only. This module never submits orders and never calculates executable
position size. It expects closed candles supplied by the data client.
"""
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple, Any
import math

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
    lookback_recent: int = 10,
    left: int = 3,
    right: int = 3,
) -> List[str]:
    """A sweep must pierce a previously confirmed pivot and close back inside."""
    sweeps: List[str] = []
    if df is None or len(df) < 3:
        return sweeps

    start = max(1, len(df) - lookback_recent)
    for i in range(start, len(df)):
        high = float(df["high"].iloc[i])
        low = float(df["low"].iloc[i])
        close = float(df["close"].iloc[i])
        prior = [s for s in swings if s.index + right < i]

        for swing in [s for s in prior if s.kind == "HIGH"][-4:]:
            if high > swing.price and close < swing.price:
                sweeps.append(f"شکار نقدینگی خرید (Buyside Sweep) روی {swing.price:.8g}")
                break

        for swing in [s for s in prior if s.kind == "LOW"][-4:]:
            if low < swing.price and close > swing.price:
                sweeps.append(f"شکار نقدینگی فروش (Sellside Sweep) روی {swing.price:.8g}")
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

    displacement_threshold = avg_body * 1.35
    for i in range(1, len(df) - 1):
        o, c = float(df["open"].iloc[i]), float(df["close"].iloc[i])
        no, nc = float(df["open"].iloc[i + 1]), float(df["close"].iloc[i + 1])
        if abs(nc - no) < displacement_threshold:
            continue

        if c < o and nc > no:
            low, high, direction = float(df["low"].iloc[i]), float(df["high"].iloc[i]), "BULLISH"
            subsequent = df.iloc[i + 2 :]
            mitigated = len(subsequent) > 0 and float(subsequent["low"].min()) <= low
        elif c > o and nc < no:
            low, high, direction = float(df["low"].iloc[i]), float(df["high"].iloc[i]), "BEARISH"
            subsequent = df.iloc[i + 2 :]
            mitigated = len(subsequent) > 0 and float(subsequent["high"].max()) >= high
        else:
            continue

        if not mitigated:
            obs.append(OrderBlock(direction, low, high, i))

    return obs[-10:], fvgs[-10:]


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

    confirmed = [s for s in swings if s.index + 2 < len(df)]
    highs = [s for s in confirmed if s.kind == "HIGH"]
    lows = [s for s in confirmed if s.kind == "LOW"]
    if not highs or not lows:
        raise ValueError("Insufficient confirmed Fibonacci swings")

    high_point, low_point = highs[-1], lows[-1]
    if low_point.index < high_point.index:
        leg_low, leg_high, leg_direction = low_point.price, high_point.price, "BULLISH"
    elif high_point.index < low_point.index:
        leg_low, leg_high, leg_direction = low_point.price, high_point.price, "BEARISH"
    else:
        raise ValueError("Invalid Fibonacci swing sequence")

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
        result[f"bull_fib_{name}"] = leg_high - ratio * diff
        result[f"bear_fib_{name}"] = leg_low + ratio * diff

    result["bull_ext_1272"] = leg_low + 1.272 * diff
    result["bull_ext_1618"] = leg_low + 1.618 * diff
    result["bear_ext_1272"] = leg_high - 1.272 * diff
    result["bear_ext_1618"] = leg_high - 1.618 * diff
    return result


def refine_entry_layer3(
    direction: str,
    entry_low: float,
    entry_high: float,
    stop_loss: float,
    price: float,
    ltf_smc: Dict[str, Dict[str, Any]],
) -> Tuple[float, float, float, Optional[str]]:
    """Layer-3 (5m/1m) refinement: narrows entry zone to a fine LTF OB/FVG
    and keeps a practical stop buffer so noise does not clip valid entries."""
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

    if not best_zone:
        ref = (entry_low + entry_high) / 2.0
        return entry_low, entry_high, ref, None

    r_low, r_high, tf_used, kind = best_zone
    r_ref = (r_low + r_high) / 2.0
    min_buffer = price * 0.003  # at least 0.30% buffer to avoid noise stop-outs

    if bullish and r_ref < price and r_low > stop_loss:
        tight_sl = max(stop_loss, r_low - 0.30 * max(r_high - r_low, price * 0.002))
        if r_ref - tight_sl >= min_buffer and tight_sl < r_ref:
            return r_low, r_high, r_ref, f"لایه ۳ ({tf_used} {kind})"
    elif not bullish and r_ref > price and r_high < stop_loss:
        tight_sl = min(stop_loss, r_high + 0.30 * max(r_high - r_low, price * 0.002))
        if tight_sl - r_ref >= min_buffer and tight_sl > r_ref:
            return r_low, r_high, r_ref, f"لایه ۳ ({tf_used} {kind})"

    ref = (entry_low + entry_high) / 2.0
    return entry_low, entry_high, ref, None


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
        and abs(t - entry_reference) >= max(min_rr2 * risk_distance, abs(tp1 - entry_reference) * 1.2)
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
        no_trade_reasons=reasons,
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
        score += 22
        rationale.append(f"هم‌راستایی کامل تایم‌فریم‌های 4h و 1h با جهت {dir_fa}")
    elif htf_partial:
        score += 12
        rationale.append(f"هم‌سویی جزئی تایم‌فریم بالا (4h={_fa_bias(b4)}، 1h={_fa_bias(b1)})")
    else:
        score -= 8
        reasons.append("ساختار 4h و 1h با این جهت هم‌راستا نیست")

    if htf_opposed:
        reasons.append("تایم‌فریم‌های بالاتر کاملاً در خلاف این جهت هستند")

    if b15 == expected:
        score += 14
        rationale.append(f"ساختار 15m جهت {_fa_bias(expected)} را تایید می‌کند")
    else:
        score -= 6
        reasons.append("ساختار 15m این جهت را تایید نمی‌کند")

    snap = tf_snapshots["15m"]
    smc = tf_smc["15m"]
    price = float(snap["close"])
    atr_value = float(_snapshot_value(snap, "atr14", "atr", default=0.0))
    rsi_value = float(_snapshot_value(snap, "rsi14", "rsi", default=50.0))
    ema20 = float(snap["ema20"])
    ema50 = float(snap["ema50"])
    ema200 = float(snap["ema200"])
    macd = float(snap["macd"])
    macd_signal = float(snap["macd_signal"])
    macd_hist = float(snap["macd_hist"])
    prev_hist = float(snap["prev_macd_hist"])
    vol_ratio = float(snap["vol_ratio"])

    if (
        not all(
            _finite(x)
            for x in (
                price,
                atr_value,
                rsi_value,
                ema20,
                ema50,
                ema200,
                macd,
                macd_signal,
                macd_hist,
                prev_hist,
                vol_ratio,
            )
        )
        or price <= 0
        or atr_value <= 0
    ):
        return _empty_setup(direction, config, ["مقادیر اندیکاتورها ناقص یا نامعتبر است"])

    sweep_matches = [
        s
        for s in smc["sweeps"]
        if (("Sellside Sweep" in s) if bullish else ("Buyside Sweep" in s))
    ]
    if sweep_matches:
        score += 15
        rationale.append(sweep_matches[-1])
    else:
        reasons.append("شکار نقدینگی معتبر هم‌جهت در تایم‌فریم 15m دیده نشد")

    zones = []
    for ob in smc["obs"]:
        if ob.direction == expected:
            if bullish and ob.high < price and price - ob.high <= 2.5 * atr_value:
                zones.append((price - ob.high, ob.low, ob.high, "اردربلاک (OB)"))
            elif not bullish and ob.low > price and ob.low - price <= 2.5 * atr_value:
                zones.append((ob.low - price, ob.low, ob.high, "اردربلاک (OB)"))

    for fvg in smc["fvgs"]:
        if fvg.direction == expected:
            if bullish and fvg.high < price and price - fvg.high <= 2.5 * atr_value:
                zones.append((price - fvg.high, fvg.low, fvg.high, "شکاف ارزش منصفانه (FVG)"))
            elif not bullish and fvg.low > price and fvg.low - price <= 2.5 * atr_value:
                zones.append((fvg.low - price, fvg.low, fvg.high, "شکاف ارزش منصفانه (FVG)"))

    if not zones:
        return _empty_setup(
            direction,
            config,
            reasons + ["ناحیه اردربلاک یا FVG معتبر و نزدیک به قیمت وجود ندارد"],
            "NO_TRADE",
        )

    zones.sort(key=lambda x: x[0])
    _, entry_low, entry_high, zone_type = zones[0]
    if entry_low <= 0 or entry_high <= entry_low:
        return _empty_setup(direction, config, ["محدوده ورود نامعتبر است"], "NO_TRADE")
    score += 10
    rationale.append(f"نزدیک‌ترین ناحیه 15m: {zone_type} [{entry_low:.8g} تا {entry_high:.8g}]")

    fibs = smc["fibs"]
    zone_ok = fibs["zone"] == ("DISCOUNT" if bullish else "PREMIUM")
    zone_fa = (
        "دیسکانت (پایین)"
        if fibs["zone"] == "DISCOUNT"
        else "پریمیوم (بالا)"
        if fibs["zone"] == "PREMIUM"
        else "تعادل (میانه)"
    )
    if zone_ok:
        score += 10
        rationale.append(f"قیمت در محدوده مناسب {zone_fa} قرار دارد")
    else:
        score -= 5
        reasons.append(f"قیمت در محدوده ایده‌آل نیست (وضعیت فعلی: {zone_fa})")

    ema_ok = (
        ema20 > ema50 > ema200 and price > ema20
        if bullish
        else ema20 < ema50 < ema200 and price < ema20
    )
    if ema_ok:
        score += 9
        rationale.append("ترتیب میانگین‌های متحرک EMA20/50/200 هم‌جهت است")
    else:
        rationale.append("میانگین‌های متحرک در حالت اصلاح یا گذار هستند")

    rsi_ok = 40 <= rsi_value <= 70 if bullish else 30 <= rsi_value <= 60
    if rsi_ok:
        score += 7
        rationale.append(f"مومنتوم RSI در بازه مناسب ({rsi_value:.1f})")
    else:
        rationale.append(f"RSI در سطح {rsi_value:.1f} قرار دارد")

    macd_ok = (
        macd > macd_signal and macd_hist >= prev_hist
        if bullish
        else macd < macd_signal and macd_hist <= prev_hist
    )
    if macd_ok:
        score += 7
        rationale.append("مومنتوم MACD این جهت را همراهی می‌کند")
    else:
        rationale.append("MACD در انتظار تایید بیشتر است")

    if vol_ratio >= 0.85:
        score += 6
        rationale.append(f"حجم معاملات {vol_ratio:.2f} برابر میانگین ۲۰ کندل")
    else:
        rationale.append(f"حجم معاملات پایین‌تر از میانگین ({vol_ratio:.2f}x)")

    entry_reference = (entry_low + entry_high) / 2.0

    if bullish:
        stop_loss = min(entry_low - 0.35 * atr_value, float(fibs["leg_low"]) - 0.20 * atr_value)
        if stop_loss <= 0 or stop_loss >= entry_reference:
            return _empty_setup(direction, config, ["حد ضرر ساختاری لانگ نامعتبر است"], "NO_TRADE")
        entry_low, entry_high, entry_reference, ltf_tag = refine_entry_layer3(
            direction, entry_low, entry_high, stop_loss, price, ltf_smc or {}
        )
        if ltf_tag:
            score += 5
            rationale.append(f"پالایش دقیق ورود با {ltf_tag}")
        risk_distance = entry_reference - stop_loss
        if risk_distance <= 0:
            return _empty_setup(direction, config, ["فاصله ریسک تا حد ضرر نامعتبر است"], "NO_TRADE")
        raw_targets = [float(fibs["bull_ext_1272"]), float(fibs["bull_ext_1618"])]
        raw_targets += [s.price for s in smc["swings"] if s.kind == "HIGH" and s.price > entry_reference]
    else:
        stop_loss = max(entry_high + 0.35 * atr_value, float(fibs["leg_high"]) + 0.20 * atr_value)
        if stop_loss <= entry_reference:
            return _empty_setup(direction, config, ["حد ضرر ساختاری شورت نامعتبر است"], "NO_TRADE")
        entry_low, entry_high, entry_reference, ltf_tag = refine_entry_layer3(
            direction, entry_low, entry_high, stop_loss, price, ltf_smc or {}
        )
        if ltf_tag:
            score += 5
            rationale.append(f"پالایش دقیق ورود با {ltf_tag}")
        risk_distance = stop_loss - entry_reference
        if risk_distance <= 0:
            return _empty_setup(direction, config, ["فاصله ریسک تا حد ضرر نامعتبر است"], "NO_TRADE")
        raw_targets = [float(fibs["bear_ext_1272"]), float(fibs["bear_ext_1618"])]
        raw_targets += [s.price for s in smc["swings"] if s.kind == "LOW" and 0 < s.price < entry_reference]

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
    if score < config.min_confluence_score:
        reasons.append(f"امتیاز همگرایی {score} کمتر از حداقل {config.min_confluence_score} است")
    if not market_tradeable:
        reasons.extend(market_block_reasons)

    reasons = list(dict.fromkeys(reasons))
    structure_ok = (htf_aligned or htf_partial) and (b15 == expected) and not htf_opposed

    if not reasons and structure_ok and bool(sweep_matches):
        status = "CONFIRMED"
    elif (
        market_tradeable
        and not htf_opposed
        and score >= max(66.0, config.min_confluence_score + 6.0)
        and (b15 == expected or htf_aligned)
    ):
        status = "CONDITIONAL"
    else:
        status = "NO_TRADE"

    if bullish:
        activation = [
            f"بازگشت قیمت به محدوده [{entry_low:.8g} تا {entry_high:.8g}]",
            "بسته شدن کندل تایید صعودی در داخل یا بالای محدوده",
        ]
        invalidation = [
            f"بسته شدن کندل زیر حد ضرر {stop_loss:.8g}",
            "تغییر ساختار 15m به نزولی (CHoCH/BOS نزولی)",
        ]
    else:
        activation = [
            f"بازگشت قیمت به محدوده [{entry_low:.8g} تا {entry_high:.8g}]",
            "بسته شدن کندل تایید نزولی در داخل یا پایین محدوده",
        ]
        invalidation = [
            f"بسته شدن کندل بالای حد ضرر {stop_loss:.8g}",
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

        now_ms = __import__("time").time_ns() // 1_000_000
        price_ts = getattr(ctx, "price_fetched_at_ms", None) or getattr(ctx, "fetched_at_ms", None)
        book_ts = getattr(ctx, "orderbook_fetched_at_ms", None)
        if price_ts is None or now_ms - int(price_ts) > config.max_market_data_age_ms or now_ms < int(price_ts):
            market_reasons.append("داده قیمت قدیمی، نامعتبر یا مربوط به آینده است")
        if book_ts is None or now_ms - int(book_ts) > config.max_orderbook_age_ms or now_ms < int(book_ts):
            market_reasons.append("داده دفتر سفارش قدیمی، نامعتبر یا مربوط به آینده است")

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
            if "rsi14" not in snapshot and "rsi" in snapshot:
                snapshot["rsi14"] = snapshot["rsi"]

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

    if ctx is None or missing:
        market_tradeable = False
    else:
        market_tradeable = len(market_reasons) == 0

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
