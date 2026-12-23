#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
LBank AI Signal Scanner
Version: 13.5 (Safe Engine Signature Adapter + Full Diagnostics)

Analysis only. No order execution.
"""

from __future__ import annotations

import argparse
import inspect
import json
import logging
import math
import os
import time
import urllib.error
import urllib.parse
import urllib.request

from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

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

LBANK_BASE = os.getenv("LBANK_BASE_URL", "https://api.lbkex.com").rstrip("/")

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
MAX_SETUPS_IN_REPORT = env_int("MAX_SETUPS_IN_REPORT", 5)

SEND_EVERY_HOURS = env_float("SEND_EVERY_HOURS", 2.0)
SEND_STATE_FILE = os.getenv("SEND_STATE_FILE", ".last_send_state.json")

CAPITAL_USDT = env_float("ACCOUNT_EQUITY_USDT", 1000.0)

MSS_MAX_DELAY = env_int("MSS_MAX_DELAY", 8)
MSS_MIN_BODY = env_float("MSS_MIN_BODY", 0.70)

FVG_MIN_ATR = env_float("FVG_MIN_ATR", 0.14)
FVG_MAX_AGE = env_int("FVG_MAX_AGE", 35)

NEWS_PAUSE = os.getenv("NEWS_PAUSE", "").strip().lower() in ("1", "true", "yes")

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

TREND_FA = {
    "BULLISH": "صعودی",
    "UP": "صعودی",
    "BEARISH": "نزولی",
    "DOWN": "نزولی",
    "NEUTRAL": "خنثی",
    "RANGE": "رنج",
    "UNKNOWN": "نامشخص",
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
    symbol = str(raw).strip().upper().replace("-", "_").replace("/", "_")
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
    def __init__(self, rows: List[Tuple[float, float, float, float, float, float]]):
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
        "User-Agent": "LBank-AI-Scanner/13.5",
        "Accept": "application/json",
    }
    last_error = "unknown"

    for attempt in range(1, retries + 1):
        throttle()
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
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
# MARKET DATA FETCHERS
# ============================================================

def fetch_klines(symbol: str, tf: str, size: int = 160) -> Candles:
    if tf not in TF_MAP:
        raise ScanError(f"Unsupported timeframe: {tf}")

    typ, seconds = TF_MAP[tf]
    now = int(time.time())
    start = now - size * seconds

    payload = http_json(
        LBANK_BASE + "/v2/kline.do",
        {"symbol": symbol.lower(), "size": size, "type": typ, "time": start},
    )

    if not isinstance(payload, dict) or str(payload.get("result", "")).lower() != "true":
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
        if min(o, h, low, c) <= 0 or volume < 0 or h < max(o, c, low) or low > min(o, c, h):
            continue
        parsed[ts] = (ts, o, h, low, c, volume)

    rows = [parsed[k] for k in sorted(parsed)]
    if rows and rows[-1][0] + seconds > time.time():
        rows.pop()

    if len(rows) < MIN_CANDLES:
        raise ScanError(f"{symbol} {tf}: only {len(rows)} closed candles")

    return Candles(rows)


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

        lower, upper = price * 0.99, price * 1.01
        bids = data.get("bids", [])
        asks = data.get("asks", [])
        bid_val = sum(safe_float(p) * safe_float(q) for p, q in bids if safe_float(p) >= lower)
        ask_val = sum(safe_float(p) * safe_float(q) for p, q in asks if safe_float(p) <= upper)
        if bid_val <= 0 or ask_val <= 0:
            return None
        return bid_val / ask_val
    except Exception as exc:
        log.warning("Order book unavailable: %s", exc)
        return None


def fetch_pairs() -> Optional[Set[str]]:
    try:
        payload = http_json(LBANK_BASE + "/v2/currencyPairs.do", retries=2, timeout=6)
        items = payload.get("data") if isinstance(payload, dict) else payload
        if not isinstance(items, list):
            return None
        pairs = {str(x).lower() for x in items if isinstance(x, str)}
        return pairs if "btc_usdt" in pairs else None
    except Exception as exc:
        log.warning("Pair list unavailable: %s", exc)
        return None


# ============================================================
# INDICATORS & STRUCTURE
# ============================================================

def calculate_atr(candles: Candles, period: int = 14) -> float:
    n = len(candles)
    if n < period + 2:
        return 0.0
    tr_values = [
        max(
            candles.h[i] - candles.l[i],
            abs(candles.h[i] - candles.c[i - 1]),
            abs(candles.l[i] - candles.c[i - 1]),
        )
        for i in range(1, n)
    ]
    tr_values = [x for x in tr_values if math.isfinite(x) and x > 0]
    if len(tr_values) < period:
        return 0.0
    atr = sum(tr_values[:period]) / period
    for v in tr_values[period:]:
        atr = (atr * (period - 1) + v) / period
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
    cur = sum(tr[:period]) / period
    result[period] = cur
    for i in range(period, len(tr)):
        cur = (cur * (period - 1) + tr[i]) / period
        result[i + 1] = cur
    return result


def coin_volatility_profile(symbol: str, d: Any) -> Dict[str, float]:
    cs = d["cs"] if isinstance(d, dict) else d.cs
    atr = safe_float(d.get("atr")) if isinstance(d, dict) else 0.0
    if atr <= 0:
        atr = calculate_atr(cs)
    price = cs.c[-1] if len(cs) else 0.0
    atr_pct = (atr / price * 100) if price > 0 else 0.0

    if atr_pct >= 2.0:
        cat, pen, buf, disp = "high", 0.08, 0.45, 0.85
    elif atr_pct >= 0.8:
        cat, pen, buf, disp = "medium", 0.06, 0.38, 0.75
    else:
        cat, pen, buf, disp = "low", 0.05, 0.30, 0.65

    return {
        "atr_pct": atr_pct,
        "sweep_pen_atr": pen,
        "sl_buf_atr": buf,
        "displacement_atr": disp,
        "category": cat,
    }


def ema(values: List[float], period: int) -> List[float]:
    if not values or period <= 0:
        return []
    alpha = 2.0 / (period + 1.0)
    out = [float(values[0])]
    for v in values[1:]:
        out.append(alpha * float(v) + (1.0 - alpha) * out[-1])
    return out


def detect_trend(candles: Candles) -> Dict[str, Any]:
    closes = candles.c
    if len(closes) < 50:
        return {"trend": "unknown", "strength": 0.0}
    fast, slow = ema(closes, 20), ema(closes, 50)
    price = closes[-1]
    if fast[-1] > slow[-1] and price > fast[-1]:
        direction = "bullish"
    elif fast[-1] < slow[-1] and price < fast[-1]:
        direction = "bearish"
    else:
        direction = "neutral"

    denom = max(abs(price), 1e-12)
    sep = abs(fast[-1] - slow[-1]) / denom * 100
    slope = (fast[-1] - fast[-6]) / denom * 100
    strength = clamp(sep * 20 + abs(slope) * 10, 0, 100)
    return {"trend": direction, "strength": strength, "ema20": fast[-1], "ema50": slow[-1], "ema20_slope": slope}


def detect_swings(candles: Candles, left: int = 3, right: int = 3) -> List[Dict[str, Any]]:
    highs, lows = candles.h, candles.l
    n = min(len(highs), len(lows))
    if n < left + right + 3:
        return []
    out = []
    for i in range(left, n - right):
        h, l = highs[i], lows[i]
        if all(h >= x for x in highs[i - left : i]) and all(h > x for x in highs[i + 1 : i + right + 1]):
            out.append({"index": i, "price": h, "type": "high"})
        if all(l <= x for x in lows[i - left : i]) and all(l < x for x in lows[i + 1 : i + right + 1]):
            out.append({"index": i, "price": l, "type": "low"})
    out.sort(key=lambda x: x["index"])
    return out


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
    structure = "bullish" if (hh and hl) else ("bearish" if (lh and ll) else "mixed")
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


def ict_liquidity_pools(d: Dict[str, Any], lookback: int = 60) -> Dict[str, List[Dict[str, Any]]]:
    candles = d["cs"]
    swings = [x for x in detect_swings(candles) if x["index"] >= max(0, len(candles) - lookback)]
    highs = [x for x in swings if x["type"] == "high"]
    lows = [x for x in swings if x["type"] == "low"]
    tol = max(safe_float(d.get("atr")) * 0.18, safe_float(d.get("close")) * 0.0005)

    def _cluster(items: List[Dict[str, Any]], kind: str) -> List[Dict[str, Any]]:
        groups: List[List[Dict[str, Any]]] = []
        for pt in sorted(items, key=lambda x: x["price"]):
            placed = False
            for grp in groups:
                center = sum(x["price"] for x in grp) / len(grp)
                if abs(pt["price"] - center) <= tol:
                    grp.append(pt)
                    placed = True
                    break
            if not placed:
                groups.append([pt])
        return [
            {
                "price": sum(x["price"] for x in grp) / len(grp),
                "kind": kind,
                "touches": len(grp),
                "last_index": max(x["index"] for x in grp),
            }
            for grp in groups
            if len(grp) >= 2
        ]

    return {"buy_side": _cluster(highs, "buy_side"), "sell_side": _cluster(lows, "sell_side")}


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
    min_index = max(0, n - lookback - 10)
    pivots = [x for x in pivots if min_index <= x["index"] < n - 2]
    if not pivots:
        return None

    pivots.sort(key=lambda x: x["index"], reverse=True)
    pen = max(0.0, pen_atr) * atr

    for pivot in pivots:
        level = pivot["price"]
        start = max(pivot["index"] + 1, n - lookback - 2)
        for i in range(n - 2, start - 1, -1):
            if side == "LONG":
                swept, reclaimed, extreme = candles.l[i] < level - pen, candles.c[i] > level, candles.l[i]
            else:
                swept, reclaimed, extreme = candles.h[i] > level + pen, candles.c[i] < level, candles.h[i]
            if not (swept and reclaimed):
                continue

            hold_idx = None
            for j in range(i + 1, n):
                if side == "LONG" and candles.c[j] > level and candles.l[j] > extreme:
                    hold_idx = j
                    break
                if side == "SHORT" and candles.c[j] < level and candles.h[j] < extreme:
                    hold_idx = j
                    break
            if hold_idx is None:
                continue

            return {
                "side": side,
                "tf": d.get("name", "unknown"),
                "idx": i,
                "pivot_idx": pivot["index"],
                "hold_idx": hold_idx,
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
    win = min(60, len(candles))
    high, low = max(candles.h[-win:]), min(candles.l[-win:])
    if high <= low:
        return {"zone": "unknown", "equilibrium": None, "range_high": high, "range_low": low}
    eq = (high + low) / 2.0
    cur = candles.c[-1]
    zone = "discount" if cur < eq else ("premium" if cur > eq else "equilibrium")
    return {"zone": zone, "equilibrium": eq, "range_high": high, "range_low": low, "current_price": cur}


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
        lb_start = max(0, i - 12)
        prior_high = max(h[lb_start:i]) if i > lb_start else h[i]
        prior_low = min(l[lb_start:i]) if i > lb_start else l[i]

        if side == "LONG":
            directional, broken, level = c[i] > o[i], c[i] > prior_high, prior_high
        else:
            directional, broken, level = c[i] < o[i], c[i] < prior_low, prior_low
        if not (directional and broken):
            continue

        rng = max(h[i] - l[i], 1e-12)
        close_pos = (c[i] - l[i]) / rng if side == "LONG" else (h[i] - c[i]) / rng
        if close_pos < 0.65:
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
            "close_position": float(close_pos),
        }
    return None


def find_fvgs(d: Dict[str, Any], side: Optional[str] = None, after_idx: int = 0) -> List[Dict[str, Any]]:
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
            z_low, z_high = float(h[first]), float(l[i])
            if z_high > z_low and not any(x <= z_low for x in l[i + 1 : n]):
                zones.append({
                    "kind": "FVG", "direction": "LONG", "tf": tf, "idx": i,
                    "low": z_low, "high": z_high, "mid": (z_low + z_high) / 2.0,
                    "age": n - 1 - i, "filled": False,
                })
        if side_filter in (None, "SHORT") and h[i] < l[first]:
            z_low, z_high = float(h[i]), float(l[first])
            if z_high > z_low and not any(x >= z_high for x in h[i + 1 : n]):
                zones.append({
                    "kind": "FVG", "direction": "SHORT", "tf": tf, "idx": i,
                    "low": z_low, "high": z_high, "mid": (z_low + z_high) / 2.0,
                    "age": n - 1 - i, "filled": False,
                })
    zones.sort(key=lambda z: z["idx"], reverse=True)
    return zones


def find_obs(d: Dict[str, Any], side: str, after_idx: Optional[int] = None, lookback: int = 8) -> List[Dict[str, Any]]:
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
        z_low, z_high = float(l[i]), float(h[i])
        if z_high <= z_low:
            continue
        invalidated = any(x < z_low for x in l[i + 1 : n]) if side == "LONG" else any(x > z_high for x in h[i + 1 : n])
        if invalidated:
            continue
        zones.append({
            "kind": "OB", "direction": side, "tf": str(d.get("name", "")), "idx": i,
            "low": z_low, "high": z_high, "mid": (z_low + z_high) / 2.0,
            "age": n - 1 - i, "filled": False,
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

    cur = safe_float(price, safe_float(d.get("close"), 0.0))
    for z in candidates:
        mid = safe_float(z.get("mid"), 0.0)
        z["distance_pct"] = abs(cur - mid) / cur * 100.0 if cur > 0 else 999.0
        z["directional"] = (z["mid"] <= cur) if side == "LONG" else (z["mid"] >= cur)

    candidates.sort(key=lambda z: (not z.get("directional", False), z.get("distance_pct", 999.0), z.get("age", 999)))
    selected = candidates[0]
    selected["selection_tf"] = tf
    return selected


# ============================================================
# RISK, SCORING & DIAGNOSTICS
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


def structural_stop(side: str, entry: float, zone: Dict[str, Any], sweep: Optional[Dict[str, Any]] = None, atr: float = 0.0) -> float:
    side = str(side).upper()
    if entry <= 0:
        return 0.0
    z_low, z_high = safe_float(zone.get("low"), entry), safe_float(zone.get("high"), entry)
    buf = max(atr * 0.12, entry * 0.0005)
    if side == "LONG":
        cands = [z_low - buf]
        if sweep and safe_float(sweep.get("extreme")) > 0:
            cands.append(safe_float(sweep["extreme"]) - buf)
        stop = min(cands)
    elif side == "SHORT":
        cands = [z_high + buf]
        if sweep and safe_float(sweep.get("extreme")) > 0:
            cands.append(safe_float(sweep["extreme"]) + buf)
        stop = max(cands)
    else:
        return 0.0
    return _round_price(stop)


def evaluate_risk(side: str, entry: float, stop: float, capital: float = CAPITAL_USDT, risk_pct: float = RISK_PCT) -> Dict[str, float]:
    side = str(side).upper()
    if entry <= 0 or stop <= 0 or side not in ("LONG", "SHORT"):
        return {"stop_pct": 0.0, "risk_usdt": 0.0, "position_usdt": 0.0, "quantity": 0.0, "valid": 0.0}
    valid = (side == "LONG" and stop < entry) or (side == "SHORT" and stop > entry)
    if not valid:
        return {"stop_pct": 0.0, "risk_usdt": 0.0, "position_usdt": 0.0, "quantity": 0.0, "valid": 0.0}

    stop_pct = abs(entry - stop) / entry * 100.0
    risk_usdt = max(0.0, capital) * max(0.0, risk_pct) / 100.0
    pos_usdt = min(risk_usdt / (stop_pct / 100.0), max(0.0, capital) * max(1.0, TARGET_LEVERAGE))
    return {
        "stop_pct": stop_pct,
        "risk_usdt": risk_usdt,
        "position_usdt": pos_usdt,
        "quantity": pos_usdt / entry if entry > 0 else 0.0,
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
        gross_r, gross_risk = target - entry, entry - stop
    elif side == "SHORT":
        gross_r, gross_risk = entry - target, stop - entry
    else:
        return 0.0
    if gross_r <= 0 or gross_risk <= 0:
        return 0.0
    cost = entry * (2.0 * FEE_PCT + 2.0 * SLIPPAGE_PCT) / 100.0
    net_r, net_risk = gross_r - cost, gross_risk + cost
    return net_r / net_risk if net_r > 0 and net_risk > 0 else 0.0


def _call_engine_adapted(
    func: Callable[..., Any],
    d: Dict[str, Any],
    side: Optional[str] = None,
    price: float = 0.0,
) -> Any:
    """Safely adapts pro_trader_engine calls to whatever positional arity the installed version supports."""
    cs = d.get("cs")
    highs = getattr(cs, "h", None) or d.get("highs") or []
    lows = getattr(cs, "l", None) or d.get("lows") or []
    closes = getattr(cs, "c", None) or []
    atr = safe_float(d.get("atr"), 0.0)
    cur_price = price if price > 0 else safe_float(d.get("close"), 0.0)

    try:
        params = inspect.signature(func).parameters
        max_pos = sum(
            1
            for p in params.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        )
        has_var_pos = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params.values())
    except (ValueError, TypeError):
        max_pos = 1
        has_var_pos = False

    candidates: List[Tuple[Any, ...]] = []
    if side is not None:
        candidates.extend([
            (d, side),
            (highs, lows, closes, side),
            (d,),
        ])
    else:
        candidates.extend([
            (d,),
            (highs, lows, closes),
            (highs, lows, closes, cur_price),
        ])

    for args in candidates:
        if not has_var_pos and len(args) > max_pos:
            continue
        try:
            res = func(*args)
            return res if isinstance(res, dict) else ({} if res is None else {"value": res})
        except TypeError:
            continue
        except Exception as exc:
            log.debug("Engine %s failed: %s", getattr(func, "__name__", "?"), exc)
            return {}
    return {}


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
    score, reasons = 0, []
    t4, t1 = _trend_label(d4h), _trend_label(d1h)
    aligned = ("BULL", "UP", "LONG") if side == "LONG" else ("BEAR", "DOWN", "SHORT")

    if any(x in t4 for x in aligned):
        score += 15
        reasons.append("روند 4h هم‌جهت")
    if any(x in t1 for x in aligned):
        score += 15
        reasons.append("روند 1h هم‌جهت")
    if sweep:
        score += 15
        reasons.append("Sweep تاییدشده")
    if mss:
        score += 20
        reasons.append("MSS + Displacement")
    if zone.get("kind") == "FVG":
        score += 12
        reasons.append("FVG معتبر")
    elif zone.get("kind") == "OB":
        score += 9
        reasons.append("OB معتبر")

    pd_zone = str(premium_discount(d15).get("zone", "")).lower()
    if (side == "LONG" and pd_zone == "discount") or (side == "SHORT" and pd_zone == "premium"):
        score += 8
        reasons.append(f"ناحیه {pd_zone}")

    if book_ratio is not None:
        r = safe_float(book_ratio, 1.0)
        if (side == "LONG" and r > 1.15) or (side == "SHORT" and r < 0.87):
            score += 5
            reasons.append("برتری دفتر سفارش")

    if safe_float(mss.get("body_atr"), 0.0) >= 1.0:
        score += 5
        reasons.append("بدنه قوی >= 1 ATR")

    return int(clamp(score, 0, 100)), reasons


def analyze_symbol_full(
    symbol: str,
    drop_stats: Optional[Dict[str, int]] = None,
) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
    def _drop(reason: str) -> None:
        if drop_stats is not None:
            drop_stats[reason] = drop_stats.get(reason, 0) + 1

    sym = normalize_symbol(symbol)
    diag: Dict[str, Any] = {
        "symbol": sym,
        "status": "REJECTED",
        "reason": "نامشخص",
        "price": 0.0,
        "trend_4h": "UNKNOWN",
        "trend_1h": "UNKNOWN",
        "trend_5m": "UNKNOWN",
        "atr_pct": 0.0,
        "pd_zone": "unknown",
        "sweep": None,
        "mss": None,
        "zone": None,
        "dist_pct": None,
        "score": 0,
    }

    try:
        frames = {tf: build_tf(fetch_klines(sym, tf, size=180), tf) for tf in ("4h", "1h", "15m", "5m")}
        d4h, d1h, d15, d5 = frames["4h"], frames["1h"], frames["15m"], frames["5m"]

        price = fetch_price(sym)
        if price is None or price <= 0:
            price = safe_float(d5.get("close"), 0.0)
        diag["price"] = _round_price(price)

        t4, t1, t5 = _trend_label(d4h), _trend_label(d1h), _trend_label(d5)
        diag["trend_4h"], diag["trend_1h"], diag["trend_5m"] = t4, t1, t5

        vol = coin_volatility_profile(sym, d15)
        diag["atr_pct"] = round(safe_float(vol.get("atr_pct")), 2)
        diag["pd_zone"] = str(premium_discount(d15).get("zone", "unknown"))

        if price <= 0:
            _drop("no_price")
            diag["reason"] = "عدم دریافت قیمت"
            return None, diag

        bull4 = any(x in t4 for x in ("BULL", "UP", "LONG"))
        bear4 = any(x in t4 for x in ("BEAR", "DOWN", "SHORT"))
        bull1 = any(x in t1 for x in ("BULL", "UP", "LONG"))
        bear1 = any(x in t1 for x in ("BEAR", "DOWN", "SHORT"))

        if bull4 and bull1:
            side = "LONG"
        elif bear4 and bear1:
            side = "SHORT"
        else:
            _drop("trend_mismatch")
            diag["reason"] = f"عدم هم‌جهتی 4h/1h ({t4}/{t1})"
            return None, diag

        sweep = detect_sweep(d15, side, lookback=8, pen_atr=vol["sweep_pen_atr"])
        diag["sweep"] = sweep
        if not sweep:
            _drop("no_sweep")
            diag["reason"] = f"Sweep برای {side} پیدا نشد"
            return None, diag

        mss = detect_displacement_mss(d15, side, sweep)
        diag["mss"] = mss
        if not mss:
            _drop("no_mss")
            diag["reason"] = "MSS/Displacement تایید نشد"
            return None, diag

        zone = pick_ict_zone(d15, side, price=price, mss=mss)
        diag["zone"] = zone
        if not zone or safe_float(zone.get("mid")) <= 0:
            _drop("no_zone")
            diag["reason"] = "FVG/OB معتبر پیدا نشد"
            return None, diag

        entry = safe_float(zone.get("mid"))
        dist_pct = _percent_change(entry, price)
        diag["dist_pct"] = round(dist_pct, 2)
        if dist_pct > MAX_ENTRY_DIST_PCT:
            _drop("dist_filter")
            diag["status"] = "WATCHLIST"
            diag["reason"] = f"فاصله تا ورود {dist_pct:.2f}% > {MAX_ENTRY_DIST_PCT}%"
            return None, diag

        stop = structural_stop(side, entry, zone, sweep=sweep, atr=safe_float(d15.get("atr")))
        stop_pct = _percent_change(entry, stop)
        if stop <= 0 or stop_pct < MIN_STOP_PCT or stop_pct > MAX_STOP_PCT:
            _drop("stop_filter")
            diag["status"] = "WATCHLIST"
            diag["reason"] = f"حد ضرر {stop_pct:.2f}% خارج از بازه"
            return None, diag
        if (side == "LONG" and stop >= entry) or (side == "SHORT" and stop <= entry):
            _drop("stop_filter")
            diag["reason"] = "حد ضرر نامعتبر"
            return None, diag

        targets = calculate_targets(side, entry, stop)
        rr1 = net_reward_risk(side, entry, stop, targets["tp1"])
        if rr1 < MIN_RR1_NET:
            _drop("rr_filter")
            diag["status"] = "WATCHLIST"
            diag["reason"] = f"RR خالص {rr1:.2f} < {MIN_RR1_NET}"
            return None, diag

        book_ratio = fetch_book_ratio(sym, price)
        score, reasons = _score_setup(side, d4h, d1h, d15, sweep, mss, zone, book_ratio=book_ratio)
        opp5 = (side == "LONG" and any(x in t5 for x in ("BEAR", "DOWN", "SHORT"))) or (
            side == "SHORT" and any(x in t5 for x in ("BULL", "UP", "LONG"))
        )
        if opp5:
            score -= 8
            reasons.append("هشدار: روند 5m مخالف")

        diag["score"] = int(clamp(score, 0, 100))
        risk = evaluate_risk(side, entry, stop, capital=CAPITAL_USDT, risk_pct=RISK_PCT)
        if not risk.get("valid"):
            _drop("risk_filter")
            diag["reason"] = "محاسبه ریسک نامعتبر"
            return None, diag

        if score < MIN_SCORE:
            _drop("score_filter")
            diag["status"] = "WATCHLIST"
            diag["reason"] = f"امتیاز {diag['score']}/{int(MIN_SCORE)}"
            return None, diag

        structure = _call_engine_adapted(detect_key_sr_levels, d1h, price=price)
        fib = _call_engine_adapted(compute_fib_levels, d1h, price=price)
        lit = _call_engine_adapted(detect_lit_setup, d15, side=side, price=price)
        phase_raw = _call_engine_adapted(detect_market_phase, d1h, price=price)
        phase = (
            str(phase_raw.get("phase") or phase_raw.get("name") or phase_raw.get("value") or "UNKNOWN")
            if isinstance(phase_raw, dict)
            else str(phase_raw or "UNKNOWN")
        )

        setup = {
            "symbol": sym, "side": side, "signal": side, "score": diag["score"],
            "reasons": reasons, "price": _round_price(price), "entry": _round_price(entry),
            "entry_low": _round_price(safe_float(zone.get("low"), entry)),
            "entry_high": _round_price(safe_float(zone.get("high"), entry)),
            "stop": _round_price(stop), "sl": _round_price(stop),
            "tp1": targets["tp1"], "tp2": targets["tp2"], "tp3": targets["tp3"],
            "rr1_net": round(rr1, 2), "stop_pct": round(stop_pct, 3),
            "entry_distance_pct": round(dist_pct, 3),
            "risk_usdt": round(risk["risk_usdt"], 2),
            "position_usdt": round(risk["position_usdt"], 2),
            "quantity": risk["quantity"],
            "leverage": min(TARGET_LEVERAGE, MAX_LEVERAGE),
            "timeframe": "15m", "trend_4h": t4, "trend_1h": t1, "trend_5m": t5,
            "market_phase": phase, "zone": zone, "sweep": sweep, "mss": mss,
            "book_ratio": book_ratio, "volatility": vol,
            "structure": structure, "fib": fib, "lit_setup": lit,
            "analyzed_at": local_now(),
        }
        diag["status"] = "ENTRY"
        diag["reason"] = f"ستاپ معتبر {side} (امتیاز {diag['score']})"
        return setup, diag

    except ScanError as exc:
        _drop("scan_error")
        diag["reason"] = f"خطای داده: {exc}"
        return None, diag
    except Exception as exc:
        _drop("exception")
        diag["reason"] = f"خطای غیرمنتظره: {exc}"
        return None, diag


def analyze_symbol(
    symbol: str,
    drop_stats: Optional[Dict[str, int]] = None,
) -> Optional[Dict[str, Any]]:
    """سازگاری با watchlist_memory_scanner و نسخه‌های قبلی."""
    setup, _ = analyze_symbol_full(symbol, drop_stats=drop_stats)
    return setup


def scan_symbols_full(
    symbols: List[str],
    limit: int = MAX_SETUPS_IN_REPORT,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, int]]:
    signals: List[Dict[str, Any]] = []
    diagnostics: List[Dict[str, Any]] = []
    drop_stats: Dict[str, int] = {}
    seen: Set[str] = set()

    for raw in symbols:
        sym = normalize_symbol(raw)
        if not sym or sym in seen:
            continue
        seen.add(sym)
        setup, diag = analyze_symbol_full(sym, drop_stats=drop_stats)
        diagnostics.append(diag)
        if setup:
            signals.append(setup)

    signals.sort(key=lambda x: (safe_float(x.get("score")), safe_float(x.get("rr1_net"))), reverse=True)
    return signals[: max(1, int(limit))], diagnostics, drop_stats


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
    emoji = "🟢" if side == "LONG" else "🔴"
    zone = signal.get("zone") or {}
    sweep = signal.get("sweep") or {}
    mss = signal.get("mss") or {}

    lines = [
        f"{number}) {emoji} {signal['symbol']} — {side} | امتیاز: {signal['score']}/100",
        f"قیمت: {fmt_price(signal['price'])} | ورود: {fmt_price(signal['entry_low'])} تا {fmt_price(signal['entry_high'])} (میانه {fmt_price(signal['entry'])})",
        f"حد ضرر: {fmt_price(signal['stop'])} ({signal['stop_pct']}٪) | فاصله ورود: {signal['entry_distance_pct']}٪",
        f"اهداف: TP1={fmt_price(signal['tp1'])} | TP2={fmt_price(signal['tp2'])} | TP3={fmt_price(signal['tp3'])} | RR1 خالص: {signal['rr1_net']}",
        f"ریسک: {signal['risk_usdt']} USDT | حجم: {signal['position_usdt']} USDT | اهرم: {signal['leverage']}x",
        f"روند 4h/1h/5m: {signal['trend_4h']}/{signal['trend_1h']}/{signal['trend_5m']} | فاز: {signal['market_phase']}",
        f"ناحیه: {zone.get('kind', '-')} ({zone.get('tf', '-')}) | Sweep: {sweep.get('pool_type', '-')} @ {fmt_price(sweep.get('level', 0))} | MSS: {safe_float(mss.get('body_atr')):.2f} ATR",
    ]
    if signal.get("reasons"):
        lines.append("دلایل: " + "، ".join(signal["reasons"]))
    return "\n".join(lines)


def _format_diag_row(d: Dict[str, Any], idx: int) -> str:
    sw = "Sw✓" if d.get("sweep") else "Sw✗"
    ms = "MSS✓" if d.get("mss") else "MSS✗"
    zk = (d.get("zone") or {}).get("kind", "-")
    dist = f"{d['dist_pct']}%" if d.get("dist_pct") is not None else "-"
    badge = "✅" if d["status"] == "ENTRY" else ("👀" if d["status"] == "WATCHLIST" else "•")
    return (
        f"{idx:02d}. {badge} {d['symbol']} | {fmt_price(d['price'])} | "
        f"{d['trend_4h']}/{d['trend_1h']}/{d['trend_5m']} | ATR {d['atr_pct']}% | {d['pd_zone']} | "
        f"{sw} {ms} {zk} (dist {dist}) | {d['reason']}"
    )


def build_report(
    signals: List[Dict[str, Any]],
    scanned_count: Optional[int] = None,
    diagnostics: Optional[List[Dict[str, Any]]] = None,
    drop_stats: Optional[Dict[str, int]] = None,
) -> str:
    lines = [
        "📊 LBank AI Market Scanner (v13.5)",
        f"زمان گزارش: {local_now()}",
        f"ستاپ معتبر (ENTRY): {len(signals)}",
    ]
    if scanned_count is not None:
        lines.append(f"نمادهای بررسی‌شده: {scanned_count}")
    lines.extend([
        "⚠️ تحلیل صرفاً پایش بازار است (داده اسپات ال‌بنک)؛ بدون ثبت سفارش.",
        "=" * 34,
        "",
        "🎯 بخش اول — ستاپ‌های تاییدشده:",
    ])

    if not signals:
        lines.append("در این دور ستاپ ENTRY با همه شرط‌ها پیدا نشد.")
    else:
        for i, s in enumerate(signals, 1):
            lines.append(_format_signal(s, i))
            lines.append("")

    if drop_stats:
        stats_str = "، ".join(f"{k}: {v}" for k, v in sorted(drop_stats.items()))
        lines.extend(["", f"📉 خلاصه گلوگاه‌ها: {stats_str}"])

    if diagnostics:
        lines.extend(["", "🔎 بخش دوم — کالبدشکافی کامل همه نمادها:"])
        for i, d in enumerate(diagnostics, 1):
            lines.append(_format_diag_row(d, i))

    return "\n".join(lines).strip() + "\n"


def write_report_file(report: str, path: Optional[str] = None) -> str:
    out_path = path or REPORT_FILE
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(str(report or "").rstrip() + "\n")
    log.info("Report saved: %s", out_path)
    return out_path


def send_telegram(message: str, chat_id: Optional[str] = None, token: Optional[str] = None) -> bool:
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
        req = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": "LBank-AI-Scanner/13.5"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                res = json.loads(resp.read().decode("utf-8", errors="replace"))
            if not res.get("ok"):
                log.error("Telegram API rejected message: %s", res)
                return False
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, json.JSONDecodeError) as exc:
            log.error("Telegram send failed: %s", exc)
            return False
        time.sleep(0.4)

    log.info("Telegram report sent successfully.")
    return True


def _load_send_state() -> Dict[str, Any]:
    try:
        with open(SEND_STATE_FILE, "r", encoding="utf-8") as f:
            st = json.load(f)
        return st if isinstance(st, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_send_state(timestamp: Optional[float] = None) -> None:
    try:
        with open(SEND_STATE_FILE, "w", encoding="utf-8") as f:
            json.dump({"last_sent": timestamp or time.time()}, f)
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
        raw_syms = source.replace(";", ",").split(",")
        syms = [normalize_symbol(x) for x in raw_syms if normalize_symbol(x)]
        if syms:
            return list(dict.fromkeys(syms))
    pairs = fetch_pairs() or set()
    syms = [normalize_symbol(x) for x in pairs if normalize_symbol(x).endswith("USDT")]
    return list(dict.fromkeys(syms))[:100]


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
    signals, diagnostics, drop_stats = scan_symbols_full(scan_list, limit=MAX_SETUPS_IN_REPORT)
    report = build_report(
        signals,
        scanned_count=len(scan_list),
        diagnostics=diagnostics,
        drop_stats=drop_stats,
    )
    write_report_file(report)

    if send_report:
        if telegram_send_allowed(force=force_telegram):
            if send_telegram(report):
                _save_send_state()
        else:
            log.info("Telegram report skipped: send interval has not elapsed.")

    log.info("Scan completed. Valid setups: %d / %d | drops: %s", len(signals), len(scan_list), drop_stats)
    return report


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="LBank AI Market Scanner — analysis only")
    parser.add_argument("--symbols", type=str, default="", help="نمادها با کاما جدا شوند")
    parser.add_argument("--no-telegram", action="store_true", help="عدم ارسال به تلگرام")
    parser.add_argument("--force-telegram", action="store_true", help="نادیده گرفتن فاصله زمانی تلگرام")
    parser.add_argument("--verbose", action="store_true", help="فعال کردن لاگ Debug")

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
