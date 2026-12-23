#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
LBank AI Signal Scanner
Version: 13.1 (Patched)

Analysis only. No order execution.

Features:
- LBank spot market data
- Multi-timeframe analysis
- Sweep -> Displacement -> MSS
- FVG / Order Block / Fibonacci OTE
- Support / Resistance
- Risk and reward calculations
- Telegram reporting
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from pro_trader_engine import (
    compute_fib_levels,
    detect_key_sr_levels,
    detect_lit_setup,
    detect_market_phase,
)

# ============================================================
# LOGGING
# ============================================================

log = logging.getLogger("signal_scanner")


def configure_logging(verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    root = logging.getLogger()
    if not root.handlers:
        logging.basicConfig(
            level=level,
            format="%(asctime)s | %(levelname)s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    root.setLevel(level)
    log.setLevel(level)


# ============================================================
# CONFIGURATION
# ============================================================

LBANK_BASE = os.getenv(
    "LBANK_BASE_URL",
    "https://api.lbkex.com",
).rstrip("/")

DEFAULT_SYMBOLS_LIST = (
    "BTC_USDT,ETH_USDT,SOL_USDT,BNB_USDT,XRP_USDT,"
    "DOGE_USDT,ADA_USDT,AVAX_USDT,LINK_USDT,"
    "DOT_USDT,LTC_USDT,ATOM_USDT,NEAR_USDT,BCH_USDT,"
    "TRX_USDT,HBAR_USDT,ICP_USDT,FIL_USDT,ETC_USDT,XLM_USDT"
)


def env_float(name: str, default: float) -> float:
    try:
        value = float(os.getenv(name, str(default)))
        return value if math.isfinite(value) else default
    except (TypeError, ValueError):
        return default


def env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


RISK_PCT = env_float("RISK_PCT", 0.5)
TARGET_LEVERAGE = env_float("TARGET_LEVERAGE", 5.0)
MAX_LEVERAGE = env_float("MAX_LEVERAGE", 10.0)

REQUEST_INTERVAL = env_float("REQUEST_INTERVAL", 0.20)

FEE_PCT = env_float("FEE_PCT", 0.06)
SLIPPAGE_PCT = env_float("SLIPPAGE_PCT", 0.03)

MAX_ENTRY_DIST_PCT = env_float("MAX_ENTRY_DIST_PCT", 1.35)
MAX_STOP_PCT = env_float("MAX_STOP_PCT", 2.2)
MIN_STOP_PCT = env_float("MIN_STOP_PCT", 0.45)

MIN_SCORE = env_float("MIN_SCORE", 70.0)
MIN_RR1_NET = env_float("MIN_RR1_NET", 1.65)

MIN_CANDLES = env_int("MIN_CANDLES", 80)
MAX_SETUPS_IN_REPORT = env_int("MAX_SETUPS_IN_REPORT", 3)

SEND_EVERY_HOURS = env_float("SEND_EVERY_HOURS", 2.0)
SEND_STATE_FILE = os.getenv(
    "SEND_STATE_FILE",
    ".last_send_state.json",
)

CAPITAL_USDT = env_float("ACCOUNT_EQUITY_USDT", 1000.0)

MSS_MAX_DELAY = env_int("MSS_MAX_DELAY", 8)
MSS_MIN_BODY = env_float("MSS_MIN_BODY", 0.70)

FVG_MIN_ATR = env_float("FVG_MIN_ATR", 0.14)
FVG_MAX_AGE = env_int("FVG_MAX_AGE", 35)

NEWS_PAUSE = os.getenv(
    "NEWS_PAUSE",
    "",
).strip().lower() in ("1", "true", "yes")

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

REPORT_FILE = os.getenv("REPORT_FILE", "signal_report.txt")
SCAN_SYMBOLS_ENV = os.getenv("SCAN_SYMBOLS", "")
MAX_TELEGRAM_LENGTH = 3800

TF_MAP = {
    "5m": ("minute5", 300),
    "15m": ("minute15", 900),
    "1h": ("hour1", 3600),
    "4h": ("hour4", 14400),
}

FUNDAMENTAL_WATCH_SYMBOLS: Set[str] = {
    x.strip().upper()
    for x in os.getenv(
        "FUNDAMENTAL_WATCH_SYMBOLS", ""
    ).split(",")
    if x.strip()
}

# ============================================================
# HELPERS
# ============================================================

def finite(value: Any) -> bool:
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError, OverflowError):
        return False


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def safe_float(value: Any, default: float = 0.0) -> float:
    try:
        result = float(value)
        return result if math.isfinite(result) else default
    except (TypeError, ValueError, OverflowError):
        return default


def normalize_symbol(raw: str) -> str:
    symbol = (
        str(raw)
        .strip()
        .upper()
        .replace("-", "_")
        .replace("/", "_")
    )
    if "_" not in symbol and symbol.endswith("USDT"):
        symbol = symbol[:-4] + "_USDT"
    return symbol


def fmt_price(value: float) -> str:
    value = safe_float(value)
    if value <= 0:
        return "N/A"
    if value >= 1000:
        return f"{value:,.2f}"
    if value >= 1:
        return f"{value:.5f}".rstrip("0").rstrip(".")
    return f"{value:.8f}".rstrip("0").rstrip(".")


def local_now() -> str:
    offset = env_float("TZ_OFFSET_HOURS", 3.5)
    dt = datetime.now(timezone.utc) + timedelta(hours=offset)
    return dt.strftime("%Y-%m-%d %H:%M")


def _trend_label(frame: Dict[str, Any]) -> str:
    raw = frame.get("trend")
    if isinstance(raw, dict):
        return str(raw.get("trend", "NEUTRAL")).upper()
    return str(raw or "NEUTRAL").upper()


# ============================================================
# CANDLE DATA
# ============================================================

class Candles:
    def __init__(
        self,
        rows: List[Tuple[float, float, float, float, float, float]],
    ):
        self.t = [r[0] for r in rows]
        self.o = [r[1] for r in rows]
        self.h = [r[2] for r in rows]
        self.l = [r[3] for r in rows]
        self.c = [r[4] for r in rows]
        self.v = [r[5] for r in rows]

    def __len__(self) -> int:
        return len(self.c)


# ============================================================
# HTTP CLIENT
# ============================================================

_last_request = 0.0


def throttle() -> None:
    global _last_request
    wait = REQUEST_INTERVAL - (time.monotonic() - _last_request)
    if wait > 0:
        time.sleep(wait)
    _last_request = time.monotonic()


class ScanError(Exception):
    """Recoverable scanner error."""


def http_json(
    url: str,
    params: Optional[Dict[str, Any]] = None,
    retries: int = 3,
    timeout: float = 8.0,
) -> Any:
    if params:
        url += "?" + urllib.parse.urlencode(params)

    headers = {
        "User-Agent": "LBank-AI-Scanner/13.1",
        "Accept": "application/json",
    }

    last_error = "unknown"

    for attempt in range(1, retries + 1):
        throttle()
        try:
            request = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read().decode("utf-8", "replace")
            return json.loads(raw)
        except urllib.error.HTTPError as exc:
            last_error = f"HTTP {exc.code}"
            if exc.code == 429 or exc.code >= 500:
                time.sleep(min(attempt * 1.5, 6))
                continue
            raise ScanError(last_error)
        except (
            urllib.error.URLError,
            TimeoutError,
            ConnectionError,
            OSError,
            json.JSONDecodeError,
            ValueError,
        ) as exc:
            last_error = str(exc)
            time.sleep(min(attempt * 1.5, 5))

    raise ScanError(f"Request failed: {last_error}")


# ============================================================
# KLINE FETCHER
# ============================================================

def fetch_klines(symbol: str, tf: str, size: int = 160) -> Candles:
    if tf not in TF_MAP:
        raise ScanError(f"Unsupported timeframe: {tf}")

    typ, seconds = TF_MAP[tf]
    now = int(time.time())
    start = now - size * seconds

    payload = http_json(
        LBANK_BASE + "/v2/kline.do",
        {
            "symbol": symbol.lower(),
            "size": size,
            "type": typ,
            "time": start,
        },
    )

    if not isinstance(payload, dict):
        raise ScanError("Invalid kline response")
    if str(payload.get("result", "")).lower() != "true":
        raise ScanError("LBank rejected kline request")

    raw = payload.get("data")
    if not isinstance(raw, list):
        raise ScanError("Kline data missing")

    parsed: Dict[int, Tuple[float, float, float, float, float, float]] = {}

    for row in raw:
        try:
            ts = int(float(row[0]))
            if ts > 10**11:
                ts //= 1000
            o, h, low, c, volume = map(float, row[1:6])
        except (TypeError, ValueError, IndexError):
            continue

        if not all(math.isfinite(x) for x in (o, h, low, c, volume)):
            continue
        if min(o, h, low, c) <= 0:
            continue
        if volume < 0 or h < max(o, c, low):
            continue
        if low > min(o, c, h):
            continue

        parsed[ts] = (ts, o, h, low, c, volume)

    rows = [parsed[key] for key in sorted(parsed)]

    if rows and rows[-1][0] + seconds > time.time():
        rows.pop()

    if len(rows) < MIN_CANDLES:
        raise ScanError(f"{symbol} {tf}: only {len(rows)} closed candles")

    return Candles(rows)


# ============================================================
# LIVE PRICE & ORDER BOOK & PAIRS
# ============================================================

def fetch_price(symbol: str) -> Optional[float]:
    try:
        payload = http_json(
            LBANK_BASE + "/v2/ticker/24hr.do",
            {"symbol": symbol.lower()},
            retries=2,
            timeout=6,
        )
        items = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(items, list) or not items:
            return None
        ticker = items[0].get("ticker", {})
        price = safe_float(ticker.get("latest"))
        return price if price > 0 else None
    except Exception as exc:
        log.warning("Price fetch failed %s: %s", symbol, exc)
        return None


def fetch_book_ratio(symbol: str, price: float) -> Optional[float]:
    if price <= 0:
        return None
    try:
        payload = http_json(
            LBANK_BASE + "/v2/depth.do",
            {"symbol": symbol.lower(), "size": 60, "merge": 0},
            retries=2,
            timeout=6,
        )
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            return None

        lower = price * 0.99
        upper = price * 1.01
        bids = data.get("bids", [])
        asks = data.get("asks", [])

        bid_value = sum(
            safe_float(p) * safe_float(q)
            for p, q in bids
            if safe_float(p) >= lower
        )
        ask_value = sum(
            safe_float(p) * safe_float(q)
            for p, q in asks
            if safe_float(p) <= upper
        )

        if bid_value <= 0 or ask_value <= 0:
            return None
        return bid_value / ask_value
    except Exception as exc:
        log.warning("Order book unavailable: %s", exc)
        return None


def fetch_pairs() -> Optional[Set[str]]:
    try:
        payload = http_json(
            LBANK_BASE + "/v2/currencyPairs.do",
            retries=2,
            timeout=6,
        )
        items = payload.get("data") if isinstance(payload, dict) else payload
        if not isinstance(items, list):
            return None
        pairs = {
            str(item).lower()
            for item in items
            if isinstance(item, str)
        }
        return pairs if "btc_usdt" in pairs else None
    except Exception as exc:
        log.warning("Pair list unavailable: %s", exc)
        return None


# ============================================================
# ATR / VOLATILITY
# ============================================================

def calculate_atr(candles: Candles, period: int = 14) -> float:
    n = len(candles)
    if n < period + 2:
        return 0.0

    tr_values = []
    for i in range(1, n):
        high, low, prev_c = candles.h[i], candles.l[i], candles.c[i - 1]
        tr = max(high - low, abs(high - prev_c), abs(low - prev_c))
        if math.isfinite(tr) and tr > 0:
            tr_values.append(tr)

    if len(tr_values) < period:
        return 0.0

    atr = sum(tr_values[:period]) / period
    for value in tr_values[period:]:
        atr = (atr * (period - 1) + value) / period
    return atr


def calculate_atr_series(candles: Candles, period: int = 14) -> List[float]:
    n = len(candles)
    result = [0.0] * n
    if n < period + 2:
        return result

    tr = [
        max(
            0.0,
            max(
                candles.h[i] - candles.l[i],
                abs(candles.h[i] - candles.c[i - 1]),
                abs(candles.l[i] - candles.c[i - 1]),
            ),
        )
        for i in range(1, n)
    ]

    if len(tr) < period:
        return result

    current = sum(tr[:period]) / period
    result[period] = current
    for i in range(period, len(tr)):
        current = (current * (period - 1) + tr[i]) / period
        result[i + 1] = current
    return result


def coin_volatility_profile(symbol: str, d: Any) -> Dict[str, float]:
    cs = d["cs"] if isinstance(d, dict) else d.cs
    atr = safe_float(d.get("atr")) if isinstance(d, dict) else 0.0
    if atr <= 0:
        atr = calculate_atr(cs)

    price = cs.c[-1] if len(cs) else 0.0
    atr_pct = (atr / price * 100) if price > 0 else 0.0

    if atr_pct >= 2.0:
        category, sweep_pen_atr, sl_buf_atr, disp_atr = "high", 0.08, 0.45, 0.85
    elif atr_pct >= 0.8:
        category, sweep_pen_atr, sl_buf_atr, disp_atr = "medium", 0.06, 0.38, 0.75
    else:
        category, sweep_pen_atr, sl_buf_atr, disp_atr = "low", 0.05, 0.30, 0.65

    return {
        "atr_pct": atr_pct,
        "sweep_pen_atr": sweep_pen_atr,
        "sl_buf_atr": sl_buf_atr,
        "displacement_atr": disp_atr,
        "category": category,
    }


# ============================================================
# TREND / MARKET STRUCTURE
# ============================================================

def ema(values: List[float], period: int) -> List[float]:
    if not values or period <= 0:
        return []
    alpha = 2.0 / (period + 1.0)
    result = [float(values[0])]
    for value in values[1:]:
        result.append(alpha * float(value) + (1.0 - alpha) * result[-1])
    return result


def detect_trend(candles: Candles) -> Dict[str, Any]:
    closes = candles.c
    if len(closes) < 50:
        return {"trend": "unknown", "strength": 0.0}

    fast = ema(closes, 20)
    slow = ema(closes, 50)
    price = closes[-1]

    if fast[-1] > slow[-1] and price > fast[-1]:
        direction = "bullish"
    elif fast[-1] < slow[-1] and price < fast[-1]:
        direction = "bearish"
    else:
        direction = "neutral"

    denom = max(abs(price), 1e-12)
    separation = abs(fast[-1] - slow[-1]) / denom * 100
    slope = (fast[-1] - fast[-6]) / denom * 100
    strength = clamp(separation * 20 + abs(slope) * 10, 0, 100)

    return {
        "trend": direction,
        "strength": strength,
        "ema20": fast[-1],
        "ema50": slow[-1],
        "ema20_slope": slope,
    }


def detect_swings(candles: Candles, left: int = 3, right: int = 3) -> List[Dict[str, Any]]:
    highs, lows = candles.h, candles.l
    n = min(len(highs), len(lows))
    if n < left + right + 3:
        return []

    result = []
    for i in range(left, n - right):
        high, low = highs[i], lows[i]
        if all(high >= x for x in highs[i - left : i]) and all(
            high > x for x in highs[i + 1 : i + right + 1]
        ):
            result.append({"index": i, "price": high, "type": "high"})
        if all(low <= x for x in lows[i - left : i]) and all(
            low < x for x in lows[i + 1 : i + right + 1]
        ):
            result.append({"index": i, "price": low, "type": "low"})

    result.sort(key=lambda x: x["index"])
    return result


def detect_structure(candles: Candles) -> Dict[str, Any]:
    swings = detect_swings(candles)
    highs = [x for x in swings if x["type"] == "high"]
    lows = [x for x in swings if x["type"] == "low"]

    if len(highs) < 2 or len(lows) < 2:
        return {"structure": "unknown", "bullish": False, "bearish": False, "swings": swings}

    hh = highs[-1]["price"] > highs[-2]["price"]
    hl = lows[-1]["price"] > lows[-2]["price"]
    lh = highs[-1]["price"] < highs[-2]["price"]
    ll = lows[-1]["price"] < lows[-2]["price"]

    if hh and hl:
        structure = "bullish"
    elif lh and ll:
        structure = "bearish"
    else:
        structure = "mixed"

    return {
        "structure": structure,
        "bullish": structure == "bullish",
        "bearish": structure == "bearish",
        "swings": swings,
        "last_high": highs[-1]["price"],
        "last_low": lows[-1]["price"],
    }


def build_tf(candles: Candles, name: str) -> Dict[str, Any]:
    return {
        "name": name,
        "cs": candles,
        "close": candles.c[-1] if len(candles) else 0.0,
        "atr": calculate_atr(candles),
        "atr_list": calculate_atr_series(candles),
        "highs": candles.h,
        "lows": candles.l,
        "struct": detect_structure(candles),
        "trend": detect_trend(candles),
    }


# ============================================================
# LIQUIDITY, SWEEP & PREMIUM/DISCOUNT
# ============================================================

def detect_sweep(
    d: Dict[str, Any],
    side: str,
    lookback: int = 8,
    pen_atr: float = 0.05,
) -> Optional[Dict[str, Any]]:
    side = str(side).upper()
    if side not in ("LONG", "SHORT"):
        return None

    candles = d["cs"]
    n = len(candles)
    atr = safe_float(d.get("atr"))
    if n < 20 or atr <= 0:
        return None

    swings = detect_swings(candles)
    pivots = [x for x in swings if x["type"] == ("low" if side == "LONG" else "high")]
    if not pivots:
        return None

    min_index = max(0, n - lookback - 10)
    pivots = [x for x in pivots if min_index <= x["index"] < n - 2]
    if not pivots:
        return None

    pivots.sort(key=lambda x: x["index"], reverse=True)
    penetration = max(0.0, pen_atr) * atr

    for pivot in pivots:
        level = pivot["price"]
        start = max(pivot["index"] + 1, n - lookback - 2)

        for i in range(n - 2, start - 1, -1):
            if side == "LONG":
                swept = candles.l[i] < level - penetration
                reclaimed = candles.c[i] > level
                extreme = candles.l[i]
            else:
                swept = candles.h[i] > level + penetration
                reclaimed = candles.c[i] < level
                extreme = candles.h[i]

            if not (swept and reclaimed):
                continue

            hold_index = None
            for j in range(i + 1, n):
                if side == "LONG" and candles.c[j] > level and candles.l[j] > extreme:
                    hold_index = j
                    break
                if side == "SHORT" and candles.c[j] < level and candles.h[j] < extreme:
                    hold_index = j
                    break

            if hold_index is None:
                continue

            return {
                "side": side,
                "tf": d.get("name", "unknown"),
                "idx": i,
                "pivot_idx": pivot["index"],
                "hold_idx": hold_index,
                "level": level,
                "extreme": extreme,
                "age": n - 1 - i,
                "atr": atr,
                "pool_type": "sell_side" if side == "LONG" else "buy_side",
            }
    return None


def premium_discount(d: Dict[str, Any]) -> Dict[str, Any]:
    candles = d["cs"]
    if len(candles) < 20:
        return {"zone": "unknown", "equilibrium": None, "range_high": None, "range_low": None}

    window = min(60, len(candles))
    high = max(candles.h[-window:])
    low = min(candles.l[-window:])
    if high <= low:
        return {"zone": "unknown", "equilibrium": None, "range_high": high, "range_low": low}

    equilibrium = (high + low) / 2.0
    current = candles.c[-1]
    if current < equilibrium:
        zone = "discount"
    elif current > equilibrium:
        zone = "premium"
    else:
        zone = "equilibrium"

    return {
        "zone": zone,
        "equilibrium": equilibrium,
        "range_high": high,
        "range_low": low,
        "current_price": current,
    }


# ============================================================
# MSS, FVG & ORDER BLOCKS
# ============================================================

def _candle_arrays(d: Dict[str, Any]) -> Optional[Dict[str, List[float]]]:
    cs = d.get("cs") if isinstance(d, dict) else None
    if cs is None:
        return None
    try:
        return {
            "o": list(cs.o),
            "h": list(cs.h),
            "l": list(cs.l),
            "c": list(cs.c),
            "v": list(getattr(cs, "v", [])),
        }
    except (AttributeError, TypeError):
        return None


def detect_displacement_mss(
    d: Dict[str, Any],
    side: str,
    sweep: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    side = str(side).upper()
    if side not in ("LONG", "SHORT"):
        return None

    arrays = _candle_arrays(d)
    if not arrays:
        return None

    o, h, l, c = arrays["o"], arrays["h"], arrays["l"], arrays["c"]
    n = len(c)
    atr = safe_float(d.get("atr"), 0.0)
    if n < 20 or atr <= 0:
        return None

    tf = str(d.get("name", ""))
    if sweep is not None:
        if str(sweep.get("tf", "")) != tf:
            return None
        sweep_idx = int(sweep.get("idx", -1))
        if sweep_idx < 0 or sweep_idx >= n - 1:
            return None
        start_idx = sweep_idx + 1
    else:
        sweep_idx = None
        start_idx = max(5, n - MSS_MAX_DELAY - 1)

    end_idx = min(n - 1, start_idx + MSS_MAX_DELAY)

    for i in range(start_idx, end_idx + 1):
        body = abs(c[i] - o[i])
        body_atr = body / atr if atr else 0.0
        if body_atr < MSS_MIN_BODY:
            continue

        lookback_start = max(0, i - 12)
        prior_high = max(h[lookback_start:i]) if i > lookback_start else h[i]
        prior_low = min(l[lookback_start:i]) if i > lookback_start else l[i]

        if side == "LONG":
            directional, broken, level = c[i] > o[i], c[i] > prior_high, prior_high
        else:
            directional, broken, level = c[i] < o[i], c[i] < prior_low, prior_low

        if not (directional and broken):
            continue

        candle_range = max(h[i] - l[i], 1e-12)
        close_position = (c[i] - l[i]) / candle_range if side == "LONG" else (h[i] - c[i]) / candle_range
        if close_position < 0.65:
            continue

        return {
            "side": side,
            "tf": tf,
            "idx": i,
            "level": float(level),
            "body": float(body),
            "body_atr": float(body_atr),
            "age": n - 1 - i,
            "sweep_idx": sweep_idx,
            "close_position": float(close_position),
        }
    return None


def find_fvgs(
    d: Dict[str, Any],
    side: Optional[str] = None,
    after_idx: int = 0,
) -> List[Dict[str, Any]]:
    arrays = _candle_arrays(d)
    if not arrays:
        return []

    h, l = arrays["h"], arrays["l"]
    n = len(h)
    tf = str(d.get("name", ""))
    side_filter = str(side).upper() if side else None
    if side_filter not in (None, "LONG", "SHORT"):
        return []

    start = max(2, int(after_idx) if after_idx is not None else 2)
    start = max(start, n - FVG_MAX_AGE - 1)
    zones = []

    for i in range(start, n):
        first = i - 2
        if side_filter in (None, "LONG") and l[i] > h[first]:
            zone_low, zone_high = float(h[first]), float(l[i])
            if zone_high > zone_low and not any(x <= zone_low for x in l[i + 1 : n]):
                zones.append({
                    "kind": "FVG",
                    "direction": "LONG",
                    "tf": tf,
                    "idx": i,
                    "low": zone_low,
                    "high": zone_high,
                    "mid": (zone_low + zone_high) / 2.0,
                    "age": n - 1 - i,
                    "filled": False,
                })
        if side_filter in (None, "SHORT") and h[i] < l[first]:
            zone_low, zone_high = float(h[i]), float(l[first])
            if zone_high > zone_low and not any(x >= zone_high for x in h[i + 1 : n]):
                zones.append({
                    "kind": "FVG",
                    "direction": "SHORT",
                    "tf": tf,
                    "idx": i,
                    "low": zone_low,
                    "high": zone_high,
                    "mid": (zone_low + zone_high) / 2.0,
                    "age": n - 1 - i,
                    "filled": False,
                })

    zones.sort(key=lambda z: z["idx"], reverse=True)
    return zones


def find_obs(
    d: Dict[str, Any],
    side: str,
    after_idx: Optional[int] = None,
    lookback: int = 8,
) -> List[Dict[str, Any]]:
    side = str(side).upper()
    if side not in ("LONG", "SHORT"):
        return []

    arrays = _candle_arrays(d)
    if not arrays:
        return []

    o, h, l, c = arrays["o"], arrays["h"], arrays["l"], arrays["c"]
    n = len(c)
    if n < 5:
        return []

    end_idx = min(int(after_idx), n - 1) if after_idx is not None else n - 1
    start_idx = max(0, end_idx - max(1, int(lookback)))
    zones = []

    for i in range(end_idx - 1, start_idx - 1, -1):
        if side == "LONG" and not (c[i] < o[i]):
            continue
        if side == "SHORT" and not (c[i] > o[i]):
            continue

        zone_low, zone_high = float(l[i]), float(h[i])
        if zone_high <= zone_low:
            continue

        invalidated = (
            any(x < zone_low for x in l[i + 1 : n])
            if side == "LONG"
            else any(x > zone_high for x in h[i + 1 : n])
        )
        if invalidated:
            continue

        zones.append({
            "kind": "OB",
            "direction": side,
            "tf": str(d.get("name", "")),
            "idx": i,
            "low": zone_low,
            "high": zone_high,
            "mid": (zone_low + zone_high) / 2.0,
            "age": n - 1 - i,
            "filled": False,
        })
        break

    return zones


def pick_ict_zone(
    d: Dict[str, Any],
    side: str,
    price: Optional[float] = None,
    mss: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    side = str(side).upper()
    if side not in ("LONG", "SHORT"):
        return None

    tf = str(d.get("name", ""))
    after_idx = 0
    if mss is not None:
        if str(mss.get("tf", "")) != tf:
            return None
        after_idx = int(mss.get("idx", 0))

    candidates = list(find_fvgs(d, side=side, after_idx=after_idx))
    if mss is not None:
        candidates.extend(find_obs(d, side, after_idx=int(mss.get("idx", 0)), lookback=10))
    if not candidates:
        return None

    current_price = safe_float(price, safe_float(d.get("close"), 0.0))
    for zone in candidates:
        midpoint = safe_float(zone.get("mid"), 0.0)
        zone["distance_pct"] = (
            abs(current_price - midpoint) / current_price * 100.0
            if current_price > 0
            else 999.0
        )
        zone["directional"] = (
            zone["mid"] <= current_price if side == "LONG" else zone["mid"] >= current_price
        )

    candidates.sort(
        key=lambda z: (
            not z.get("directional", False),
            z.get("distance_pct", 999.0),
            z.get("age", 999),
        )
    )
    selected = candidates[0]
    selected["selection_tf"] = tf
    return selected


# ============================================================
# RISK, SCORING & ANALYSIS
# ============================================================

def _percent_change(a: float, b: float) -> float:
    if not a or not finite(a) or not finite(b):
        return 0.0
    return abs(b - a) / abs(a) * 100.0


def _round_price(value: float) -> float:
    value = safe_float(value, 0.0)
    if value <= 0:
        return 0.0
    if value >= 1000:
        return round(value, 2)
    if value >= 1:
        return round(value, 4)
    if value >= 0.01:
        return round(value, 6)
    return round(value, 8)


def structural_stop(
    side: str,
    entry: float,
    zone: Dict[str, Any],
    sweep: Optional[Dict[str, Any]] = None,
    atr: float = 0.0,
) -> float:
    side = str(side).upper()
    if entry <= 0:
        return 0.0

    zone_low = safe_float(zone.get("low"), entry)
    zone_high = safe_float(zone.get("high"), entry)
    buffer = max(atr * 0.12, entry * 0.0005)

    if side == "LONG":
        candidates = [zone_low - buffer]
        if sweep and safe_float(sweep.get("extreme")) > 0:
            candidates.append(safe_float(sweep["extreme"]) - buffer)
        stop = min(candidates)
    elif side == "SHORT":
        candidates = [zone_high + buffer]
        if sweep and safe_float(sweep.get("extreme")) > 0:
            candidates.append(safe_float(sweep["extreme"]) + buffer)
        stop = max(candidates)
    else:
        return 0.0

    return _round_price(stop)


def evaluate_risk(
    side: str,
    entry: float,
    stop: float,
    capital: float = CAPITAL_USDT,
    risk_pct: float = RISK_PCT,
) -> Dict[str, float]:
    side = str(side).upper()
    if entry <= 0 or stop <= 0 or side not in ("LONG", "SHORT"):
        return {"stop_pct": 0.0, "risk_usdt": 0.0, "position_usdt": 0.0, "quantity": 0.0, "valid": 0.0}

    valid = (side == "LONG" and stop < entry) or (side == "SHORT" and stop > entry)
    if not valid:
        return {"stop_pct": 0.0, "risk_usdt": 0.0, "position_usdt": 0.0, "quantity": 0.0, "valid": 0.0}

    stop_pct = abs(entry - stop) / entry * 100.0
    risk_usdt = max(0.0, capital) * max(0.0, risk_pct) / 100.0
    position_usdt = risk_usdt / (stop_pct / 100.0) if stop_pct > 0 else 0.0
    max_notional = max(0.0, capital) * max(1.0, TARGET_LEVERAGE)
    position_usdt = min(position_usdt, max_notional)
    quantity = position_usdt / entry if entry > 0 else 0.0

    return {
        "stop_pct": stop_pct,
        "risk_usdt": risk_usdt,
        "position_usdt": position_usdt,
        "quantity": quantity,
        "valid": 1.0,
    }


def calculate_targets(side: str, entry: float, stop: float) -> Dict[str, float]:
    risk = abs(entry - stop)
    if entry <= 0 or risk <= 0:
        return {"tp1": 0.0, "tp2": 0.0, "tp3": 0.0}
    mult = 1.0 if str(side).upper() == "LONG" else -1.0
    return {
        "tp1": _round_price(entry + mult * risk * 1.8),
        "tp2": _round_price(entry + mult * risk * 2.5),
        "tp3": _round_price(entry + mult * risk * 3.5),
    }


def net_reward_risk(side: str, entry: float, stop: float, target: float) -> float:
    if min(entry, stop, target) <= 0:
        return 0.0
    side = str(side).upper()
    if side == "LONG":
        gross_reward, gross_risk = target - entry, entry - stop
    elif side == "SHORT":
        gross_reward, gross_risk = entry - target, stop - entry
    else:
        return 0.0
    if gross_reward <= 0 or gross_risk <= 0:
        return 0.0

    cost = entry * (2.0 * FEE_PCT + 2.0 * SLIPPAGE_PCT) / 100.0
    net_reward, net_risk = gross_reward - cost, gross_risk + cost
    return net_reward / net_risk if net_reward > 0 and net_risk > 0 else 0.0


def _safe_engine_call(func, d, *args, **kwargs):
    try:
        return func(d, *args, **kwargs)
    except Exception as exc:
        log.debug("Engine %s failed on %s: %s", getattr(func, "__name__", "?"), d.get("name", "?"), exc)
        return None


def _score_setup(
    side: str,
    d4h: Dict[str, Any],
    d1h: Dict[str, Any],
    d15: Dict[str, Any],
    sweep: Dict[str, Any],
    mss: Dict[str, Any],
    zone: Dict[str, Any],
    book_ratio: Optional[float] = None,
) -> Tuple[int, List[str]]:
    score = 0
    reasons: List[str] = []

    trend4 = _trend_label(d4h)
    trend1 = _trend_label(d1h)
    aligned = ("BULL", "UP", "LONG") if side == "LONG" else ("BEAR", "DOWN", "SHORT")

    if any(x in trend4 for x in aligned):
        score += 15
        reasons.append("روند ۴ ساعته هم‌جهت")
    if any(x in trend1 for x in aligned):
        score += 15
        reasons.append("روند یک‌ساعته هم‌جهت")
    if sweep:
        score += 15
        reasons.append("جمع‌آوری نقدینگی تأییدشده")
    if mss:
        score += 20
        reasons.append("شکست ساختار همراه با displacement")
    if zone.get("kind") == "FVG":
        score += 12
        reasons.append("وجود ناحیه FVG معتبر")
    elif zone.get("kind") == "OB":
        score += 9
        reasons.append("وجود Order Block معتبر")

    pd = premium_discount(d15)
    zone_name = str(pd.get("zone", "")).lower()
    if side == "LONG" and zone_name == "discount":
        score += 8
        reasons.append("قیمت در محدوده Discount")
    elif side == "SHORT" and zone_name == "premium":
        score += 8
        reasons.append("قیمت در محدوده Premium")

    if book_ratio is not None:
        ratio = safe_float(book_ratio, 1.0)
        if side == "LONG" and ratio > 1.15:
            score += 5
            reasons.append("برتری نسبی حجم سفارش‌های خرید")
        elif side == "SHORT" and ratio < 0.87:
            score += 5
            reasons.append("برتری نسبی حجم سفارش‌های فروش")

    if safe_float(mss.get("body_atr"), 0.0) >= 1.0:
        score += 5
        reasons.append("کندل displacement قدرتمند")

    return int(clamp(score, 0, 100)), reasons


def analyze_symbol(
    symbol: str,
    drop_stats: Optional[Dict[str, int]] = None,
) -> Optional[Dict[str, Any]]:
    def _drop(reason: str) -> None:
        if drop_stats is not None:
            drop_stats[reason] = drop_stats.get(reason, 0) + 1

    symbol = normalize_symbol(symbol)
    if not symbol:
        return None

    try:
        frames = {}
        for tf in ("4h", "1h", "15m", "5m"):
            raw = fetch_klines(symbol, tf, size=180)
            frames[tf] = build_tf(raw, tf)

        d4h, d1h, d15, d5 = frames["4h"], frames["1h"], frames["15m"], frames["5m"]

        price = fetch_price(symbol)
        if price is None or price <= 0:
            price = safe_float(d5.get("close"), 0.0)
        if price <= 0:
            _drop("no_price")
            return None

        trend4 = _trend_label(d4h)
        trend1 = _trend_label(d1h)
        trend5 = _trend_label(d5)

        bullish4 = any(x in trend4 for x in ("BULL", "UP", "LONG"))
        bearish4 = any(x in trend4 for x in ("BEAR", "DOWN", "SHORT"))
        bullish1 = any(x in trend1 for x in ("BULL", "UP", "LONG"))
        bearish1 = any(x in trend1 for x in ("BEAR", "DOWN", "SHORT"))

        if bullish4 and bullish1:
            side = "LONG"
        elif bearish4 and bearish1:
            side = "SHORT"
        else:
            _drop("trend_mismatch")
            return None

        sweep = detect_sweep(
            d15,
            side,
            lookback=8,
            pen_atr=coin_volatility_profile(symbol, d15)["sweep_pen_atr"],
        )
        if not sweep:
            _drop("no_sweep")
            return None

        mss = detect_displacement_mss(d15, side, sweep)
        if not mss:
            _drop("no_mss")
            return None

        zone = pick_ict_zone(d15, side, price=price, mss=mss)
        if not zone:
            _drop("no_zone")
            return None

        entry = safe_float(zone.get("mid"), 0.0)
        if entry <= 0:
            _drop("no_zone")
            return None

        entry_distance = _percent_change(entry, price)
        if entry_distance > MAX_ENTRY_DIST_PCT:
            _drop("dist_filter")
            return None

        stop = structural_stop(side, entry, zone, sweep=sweep, atr=safe_float(d15.get("atr"), 0.0))
        if stop <= 0:
            _drop("stop_filter")
            return None

        stop_pct = _percent_change(entry, stop)
        if stop_pct < MIN_STOP_PCT or stop_pct > MAX_STOP_PCT:
            _drop("stop_filter")
            return None
        if (side == "LONG" and stop >= entry) or (side == "SHORT" and stop <= entry):
            _drop("stop_filter")
            return None

        targets = calculate_targets(side, entry, stop)
        rr1 = net_reward_risk(side, entry, stop, targets["tp1"])
        if rr1 < MIN_RR1_NET:
            _drop("rr_filter")
            return None

        opposite5 = (
            side == "LONG" and any(x in trend5 for x in ("BEAR", "DOWN", "SHORT"))
        ) or (
            side == "SHORT" and any(x in trend5 for x in ("BULL", "UP", "LONG"))
        )

        book_ratio = fetch_book_ratio(symbol, price)
        score, reasons = _score_setup(side, d4h, d1h, d15, sweep, mss, zone, book_ratio=book_ratio)
        if opposite5:
            score -= 8
            reasons.append("هشدار: روند ۵ دقیقه مخالف جهت ستاپ است")

        risk = evaluate_risk(side, entry, stop, capital=CAPITAL_USDT, risk_pct=RISK_PCT)
        if not risk.get("valid"):
            _drop("risk_filter")
            return None

        if score < MIN_SCORE:
            _drop("score_filter")
            return None

        structure = _safe_engine_call(detect_key_sr_levels, d1h) or {}
        fib = _safe_engine_call(compute_fib_levels, d1h) or {}
        lit = _safe_engine_call(detect_lit_setup, d15, side) or {}
        phase_raw = _safe_engine_call(detect_market_phase, d1h)
        phase = (
            str(phase_raw.get("phase") or phase_raw.get("name") or "UNKNOWN")
            if isinstance(phase_raw, dict)
            else str(phase_raw or "UNKNOWN")
        )

        return {
            "symbol": symbol,
            "side": side,
            "signal": side,
            "score": int(clamp(score, 0, 100)),
            "reasons": reasons,
            "price": _round_price(price),
            "entry": _round_price(entry),
            "entry_low": _round_price(safe_float(zone.get("low"), entry)),
            "entry_high": _round_price(safe_float(zone.get("high"), entry)),
            "stop": _round_price(stop),
            "sl": _round_price(stop),
            "tp1": targets["tp1"],
            "tp2": targets["tp2"],
            "tp3": targets["tp3"],
            "rr1_net": round(rr1, 2),
            "stop_pct": round(stop_pct, 3),
            "entry_distance_pct": round(entry_distance, 3),
            "risk_usdt": round(risk["risk_usdt"], 2),
            "position_usdt": round(risk["position_usdt"], 2),
            "quantity": risk["quantity"],
            "leverage": min(TARGET_LEVERAGE, MAX_LEVERAGE),
            "timeframe": "15m",
            "trend_4h": trend4,
            "trend_1h": trend1,
            "trend_5m": trend5,
            "market_phase": phase,
            "zone": zone,
            "sweep": sweep,
            "mss": mss,
            "book_ratio": book_ratio,
            "volatility": coin_volatility_profile(symbol, d15),
            "structure": structure,
            "fib": fib,
            "lit_setup": lit,
            "analyzed_at": local_now(),
        }

    except ScanError as exc:
        _drop("scan_error")
        log.warning("Scan failed for %s: %s", symbol, exc)
        return None
    except Exception:
        _drop("exception")
        log.exception("Unexpected analysis error for %s", symbol)
        return None


def analyze_symbols(
    symbols: List[str],
    limit: int = MAX_SETUPS_IN_REPORT,
) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    drop_stats: Dict[str, int] = {}

    for raw_symbol in symbols:
        symbol = normalize_symbol(raw_symbol)
        if not symbol or symbol in seen:
            continue
        seen.add(symbol)
        result = analyze_symbol(symbol, drop_stats=drop_stats)
        if result:
            results.append(result)

    if drop_stats:
        log.debug("Drop stats: %s", drop_stats)

    results.sort(
        key=lambda item: (
            safe_float(item.get("score"), 0),
            safe_float(item.get("rr1_net"), 0),
        ),
        reverse=True,
    )
    return results[: max(1, int(limit))]


# ============================================================
# REPORTS, TELEGRAM & CLI
# ============================================================

def split_telegram_blocks(blocks: List[str], limit: int = MAX_TELEGRAM_LENGTH) -> List[str]:
    limit = max(500, int(limit))
    messages, current = [], ""

    for raw_block in blocks:
        block = str(raw_block or "").strip()
        if not block:
            continue

        pieces = []
        while len(block) > limit:
            cut = block.rfind("\n", 0, limit)
            if cut < limit // 2:
                cut = block.rfind(" ", 0, limit)
            if cut < limit // 2:
                cut = limit
            pieces.append(block[:cut].strip())
            block = block[cut:].strip()
        if block:
            pieces.append(block)

        for piece in pieces:
            candidate = piece if not current else current + "\n\n" + piece
            if len(candidate) <= limit:
                current = candidate
            else:
                if current:
                    messages.append(current)
                current = piece

    if current:
        messages.append(current)
    return messages


def split_message(report: str, limit: int = MAX_TELEGRAM_LENGTH) -> List[str]:
    return split_telegram_blocks(str(report or "").split("\n\n"), limit=limit)


def _format_signal(signal: Dict[str, Any], number: int) -> str:
    side = str(signal.get("side", "?")).upper()
    symbol = str(signal.get("symbol", "?"))
    emoji = "🟢" if side == "LONG" else "🔴"

    lines = [
        f"{number}) {emoji} {symbol} — {side}",
        f"امتیاز: {signal.get('score', 0)}/100",
        f"قیمت فعلی: {fmt_price(signal.get('price', 0))}",
        f"ناحیه ورود: {fmt_price(signal.get('entry_low', 0))} تا {fmt_price(signal.get('entry_high', 0))}",
        f"ورود محاسباتی: {fmt_price(signal.get('entry', 0))}",
        f"حد ضرر: {fmt_price(signal.get('stop', 0))}",
        f"هدف اول: {fmt_price(signal.get('tp1', 0))}",
        f"هدف دوم: {fmt_price(signal.get('tp2', 0))}",
        f"هدف سوم: {fmt_price(signal.get('tp3', 0))}",
        f"نسبت سود به زیان خالص هدف اول: {signal.get('rr1_net', 0)}",
        f"فاصله حد ضرر: {signal.get('stop_pct', 0)}٪",
        f"فاصله قیمت تا ورود: {signal.get('entry_distance_pct', 0)}٪",
        f"ریسک محاسباتی: {signal.get('risk_usdt', 0)} USDT",
        f"ارزش اسمی پوزیشن: {signal.get('position_usdt', 0)} USDT",
        f"اهرم محاسباتی: {signal.get('leverage', TARGET_LEVERAGE)}x",
        f"تایم‌فریم ستاپ: {signal.get('timeframe', '15m')}",
        f"روند 4h: {signal.get('trend_4h', 'UNKNOWN')}",
        f"روند 1h: {signal.get('trend_1h', 'UNKNOWN')}",
        f"روند 5m: {signal.get('trend_5m', 'UNKNOWN')}",
        f"فاز بازار: {signal.get('market_phase', 'UNKNOWN')}",
    ]

    zone = signal.get("zone") or {}
    if zone:
        lines.append(f"نوع ناحیه: {zone.get('kind', 'UNKNOWN')} ({zone.get('tf', '?')})")

    sweep = signal.get("sweep") or {}
    if sweep:
        lines.append(f"Sweep: {sweep.get('pool_type', 'liquidity')} در سطح {fmt_price(sweep.get('level', 0))}")

    mss = signal.get("mss") or {}
    if mss:
        lines.append(f"MSS: کندل {mss.get('idx', '?')} | قدرت بدنه: {safe_float(mss.get('body_atr'), 0):.2f} ATR")

    reasons = signal.get("reasons") or []
    if reasons:
        lines.append("دلایل تأیید:")
        lines.extend(f"  • {reason}" for reason in reasons)

    return "\n".join(lines)


def build_report(signals: List[Dict[str, Any]], scanned_count: Optional[int] = None) -> str:
    header = [
        "📊 LBank AI Market Scanner",
        f"زمان گزارش: {local_now()}",
        f"تعداد ستاپ معتبر: {len(signals)}",
    ]
    if scanned_count is not None:
        header.append(f"تعداد نمادهای بررسی‌شده: {scanned_count}")

    header.extend([
        "",
        "⚠️ این گزارش صرفاً تحلیل و پایش بازار است؛ هیچ سفارش خرید یا فروشی ثبت نمی‌کند.",
        "",
        "=" * 32,
        "",
    ])

    if not signals:
        header.append("در این دور اسکن، ستاپی با شرایط تعیین‌شده پیدا نشد.")
        return "\n".join(header)

    sections = [_format_signal(signal, i + 1) for i, signal in enumerate(signals)]
    return "\n".join(header) + "\n\n".join(sections)


def write_report_file(report: str, path: Optional[str] = None) -> str:
    output_path = path or REPORT_FILE
    directory = os.path.dirname(os.path.abspath(output_path))
    os.makedirs(directory, exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as file:
        file.write(str(report or "").rstrip() + "\n")
    log.info("Report saved: %s", output_path)
    return output_path


def send_telegram(
    message: str,
    chat_id: Optional[str] = None,
    token: Optional[str] = None,
) -> bool:
    bot_token = token or TELEGRAM_BOT_TOKEN
    target_chat = chat_id or TELEGRAM_CHAT_ID
    if not bot_token or not target_chat:
        log.warning("Telegram credentials are not configured; message not sent.")
        return False

    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    chunks = split_message(str(message or ""))
    if not chunks:
        return False

    for chunk in chunks:
        payload = urllib.parse.urlencode({
            "chat_id": target_chat,
            "text": chunk,
            "disable_web_page_preview": "true",
        }).encode("utf-8")
        request = urllib.request.Request(
            url,
            data=payload,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": "LBank-AI-Scanner/13.1",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                result = json.loads(response.read().decode("utf-8", errors="replace"))
            if not result.get("ok"):
                log.error("Telegram API rejected message: %s", result)
                return False
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, json.JSONDecodeError) as exc:
            log.error("Telegram send failed: %s", exc)
            return False
        time.sleep(0.4)

    log.info("Telegram report sent successfully.")
    return True


def _load_send_state() -> Dict[str, Any]:
    try:
        with open(SEND_STATE_FILE, "r", encoding="utf-8") as file:
            state = json.load(file)
        return state if isinstance(state, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_send_state(timestamp: Optional[float] = None) -> None:
    try:
        with open(SEND_STATE_FILE, "w", encoding="utf-8") as file:
            json.dump({"last_sent": timestamp or time.time()}, file)
    except OSError as exc:
        log.warning("Could not save Telegram send state: %s", exc)


def telegram_send_allowed(force: bool = False) -> bool:
    if force:
        return True
    last_sent = safe_float(_load_send_state().get("last_sent"), 0.0)
    return time.time() - last_sent >= max(0.0, SEND_EVERY_HOURS) * 3600


def get_scan_symbols() -> List[str]:
    source = SCAN_SYMBOLS_ENV.strip() or DEFAULT_SYMBOLS_LIST
    if source:
        raw_symbols = source.replace(";", ",").split(",")
        symbols = [normalize_symbol(x) for x in raw_symbols if normalize_symbol(x)]
        if symbols:
            return list(dict.fromkeys(symbols))

    pairs = fetch_pairs() or set()
    symbols = [
        normalize_symbol(item)
        for item in pairs
        if normalize_symbol(item).endswith("USDT")
    ]
    return list(dict.fromkeys(symbols))[:100]


def run_once(
    symbols: Optional[List[str]] = None,
    force_telegram: bool = False,
    send_report: bool = True,
) -> str:
    if NEWS_PAUSE:
        log.info("NEWS_PAUSE is active; skipping scan.")
        report = build_report([], scanned_count=0)
        write_report_file(report)
        return report

    scan_list = symbols if symbols is not None else get_scan_symbols()
    scan_list = list(dict.fromkeys(normalize_symbol(s) for s in scan_list if normalize_symbol(s)))

    if not scan_list:
        report = build_report([], scanned_count=0)
        write_report_file(report)
        return report

    log.info("Starting scan of %d symbols.", len(scan_list))
    signals = analyze_symbols(scan_list, limit=MAX_SETUPS_IN_REPORT)
    report = build_report(signals, scanned_count=len(scan_list))
    write_report_file(report)

    if send_report:
        if telegram_send_allowed(force=force_telegram):
            if send_telegram(report):
                _save_send_state()
        else:
            log.info("Telegram report skipped: send interval has not elapsed.")

    log.info("Scan completed. Valid setups: %d / %d", len(signals), len(scan_list))
    return report


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="LBank AI Market Scanner — analysis only")
    parser.add_argument("--symbols", type=str, default="", help="نمادها با کاما جدا شوند؛ مثال BTCUSDT,ETHUSDT")
    parser.add_argument("--no-telegram", action="store_true", help="گزارش ذخیره شود ولی به تلگرام ارسال نشود")
    parser.add_argument("--force-telegram", action="store_true", help="نادیده گرفتن محدودیت فاصله زمانی ارسال")
    parser.add_argument("--verbose", action="store_true", help="فعال کردن گزارش‌های Debug")

    args = parser.parse_args(argv)
    configure_logging(args.verbose)

    symbols = None
    if args.symbols.strip():
        symbols = [
            normalize_symbol(x)
            for x in args.symbols.replace(";", ",").split(",")
            if normalize_symbol(x)
        ]

    try:
        report = run_once(
            symbols=symbols,
            force_telegram=args.force_telegram,
            send_report=not args.no_telegram,
        )
        print(report)
        return 0
    except KeyboardInterrupt:
        log.warning("Scan interrupted by user.")
        return 130
    except Exception:
        log.exception("Scanner execution failed.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
