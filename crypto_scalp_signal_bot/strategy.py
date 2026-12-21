
import logging

import numpy as np
import pandas as pd

log = logging.getLogger("lbank-scalp-bot")


def ema(series, period):
    return series.ewm(span=period, adjust=False).mean()


def rsi(series, period=14):
    delta = series.diff()

    gain = delta.clip(lower=0).ewm(
        alpha=1 / period,
        adjust=False
    ).mean()

    loss = (-delta.clip(upper=0)).ewm(
        alpha=1 / period,
        adjust=False
    ).mean()

    rs = gain / loss.replace(0, np.nan)

    return 100 - (100 / (1 + rs))


def atr(df, period=14):
    previous = df["close"].shift(1)

    tr = pd.concat([
        df["high"] - df["low"],
        (df["high"] - previous).abs(),
        (df["low"] - previous).abs()
    ], axis=1).max(axis=1)

    return tr.ewm(
        alpha=1 / period,
        adjust=False
    ).mean()


def vwap(df):
    typical = (
        df["high"] + df["low"] + df["close"]
    ) / 3

    day = df["timestamp"].dt.strftime("%Y-%m-%d")
    pv = typical * df["volume"]

    cumulative_pv = pv.groupby(day).cumsum()
    cumulative_volume = df["volume"].groupby(day).cumsum()

    return cumulative_pv / cumulative_volume.replace(0, np.nan)


def indicators(df):
    df = df.copy()

    df["ema20"] = ema(df["close"], 20)
    df["ema50"] = ema(df["close"], 50)
    df["rsi"] = rsi(df["close"], 14)
    df["atr"] = atr(df, 14)
    df["vwap"] = vwap(df)

    return df


def generate_signal(symbol, frames, config):
    trend = indicators(frames["15m"])
    setup = indicators(frames["5m"])
    trigger = frames["1m"].copy()

    if min(len(trend), len(setup), len(trigger)) < 60:
        log.warning(
            "%s DIAGNOSTIC: insufficient candle history",
            symbol
        )
        return None

    t = trend.iloc[-1]
    s = setup.iloc[-1]
    previous_s = setup.iloc[-2]
    c = trigger.iloc[-1]

    if (
        pd.isna(t["ema20"])
        or pd.isna(t["ema50"])
        or pd.isna(s["vwap"])
        or pd.isna(s["ema20"])
        or pd.isna(s["rsi"])
    ):
        log.warning(
            "%s DIAGNOSTIC: indicator data missing",
            symbol
        )
        return None

    bullish = (
        t["ema20"] > t["ema50"]
        and t["close"] > t["ema20"]
    )

    bearish = (
        t["ema20"] < t["ema50"]
        and t["close"] < t["ema20"]
    )

    long_pullback = (
        s["low"] <= max(s["ema20"], s["vwap"])
        and s["close"] > s["ema20"]
        and s["rsi"] > 50
        and previous_s["rsi"] <= s["rsi"]
    )

    short_pullback = (
        s["high"] >= min(s["ema20"], s["vwap"])
        and s["close"] < s["ema20"]
        and s["rsi"] < 50
        and previous_s["rsi"] >= s["rsi"]
    )

    previous_candles = trigger.iloc[-6:-1]

    prior_high = previous_candles["high"].max()
    prior_low = previous_candles["low"].min()

    avg_volume = trigger["volume"].iloc[-21:-1].mean()

    volume_ok = (
        pd.notna(avg_volume)
        and c["volume"] >
        config["volume_multiplier"] * avg_volume
    )

    long_breakout = c["close"] > prior_high
    short_breakout = c["close"] < prior_low

    log.info(
        "%s DIAGNOSTIC | "
        "bullish=%s bearish=%s | "
        "long_pullback=%s short_pullback=%s | "
        "long_breakout=%s short_breakout=%s | "
        "volume_ok=%s | RSI=%.2f | "
        "volume=%.4f avg_volume=%.4f",
        symbol,
        bullish,
        bearish,
        long_pullback,
        short_pullback,
        long_breakout,
        short_breakout,
        volume_ok,
        float(s["rsi"]),
        float(c["volume"]),
        float(avg_volume) if pd.notna(avg_volume) else 0
    )

    side = None

    if (
        bullish
        and long_pullback
        and long_breakout
        and volume_ok
    ):
        side = "LONG"

    elif (
        bearish
        and short_pullback
        and short_breakout
        and volume_ok
    ):
        side = "SHORT"

    if side is None:
        log.info(
            "%s DIAGNOSTIC: no complete entry setup",
            symbol
        )
        return None

    entry = float(c["close"])

    recent = trigger.iloc[-8:-1]
    current_atr = float(atr(trigger, 14).iloc[-1])

    buffer = config["stop_atr_buffer"] * current_atr

    if side == "LONG":
        stop = float(recent["low"].min() - buffer)
        distance = entry - stop
    else:
        stop = float(recent["high"].max() + buffer)
        distance = stop - entry

    if distance <= 0:
        log.warning("%s DIAGNOSTIC: invalid stop distance", symbol)
        return None

    stop_pct = distance / entry

    if stop_pct > config["max_stop_pct"]:
        log.info(
            "%s DIAGNOSTIC: stop distance rejected (%.3f%%)",
            symbol,
            stop_pct * 100
        )
        return None

    balance = config["account_balance"]
    risk = balance * config["risk_fraction"]
    fee = 2 * config["assumed_fee_per_side"]

    notional = risk / (stop_pct + fee)

    notional = min(
        notional,
        balance * config["max_leverage"]
    )

    if side == "LONG":
        tp1 = entry + 2 * distance
        tp2 = entry + 3 * distance
    else:
        tp1 = entry - 2 * distance
        tp2 = entry - 3 * distance

    log.info("%s DIAGNOSTIC: valid %s signal created", symbol, side)

    return {
        "symbol": symbol,
        "side": side,
        "entry": entry,
        "stop_loss": stop,
        "take_profit_1": float(tp1),
        "take_profit_2": float(tp2),
        "risk_usd": float(risk),
        "position_notional_usd": float(notional),
        "stop_pct": float(stop_pct * 100),
        "reason": "EMA + VWAP + RSI + BOS + Volume",
        "signal_candle_utc": c["timestamp"].isoformat()
    }
