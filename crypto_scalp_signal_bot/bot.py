
import csv
import json
import logging
import time
from datetime import datetime, timezone
from pathlib import Path

import ccxt
import pandas as pd

from strategy import generate_signal

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"
SIGNALS_PATH = ROOT / "signals.csv"
STATE_PATH = ROOT / "state.json"

TIMEFRAMES = ["1m", "5m", "15m"]

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)
log = logging.getLogger("scalp-bot")


def load_config():
    with CONFIG_PATH.open(encoding="utf-8") as f:
        config = json.load(f)

    required = [
        "symbols",
        "candle_limit",
        "poll_seconds",
        "account_balance",
        "risk_fraction",
        "max_leverage",
    ]

    missing = [key for key in required if key not in config]
    if missing:
        raise ValueError(
            f"Missing config settings: {', '.join(missing)}"
        )

    if not config["symbols"]:
        raise ValueError("No symbols configured")

    return config


def load_state():
    if STATE_PATH.exists():
        try:
            state = json.loads(
                STATE_PATH.read_text(encoding="utf-8")
            )
            if "last_signal_keys" in state:
                return state
        except (json.JSONDecodeError, OSError):
            log.warning("Could not read state.json; starting fresh")

    return {"last_signal_keys": {}}


def save_state(state):
    STATE_PATH.write_text(
        json.dumps(state, indent=2),
        encoding="utf-8"
    )


def make_exchange():
    exchange = ccxt.lbank({
        "enableRateLimit": True,
        "options": {
            "defaultType": "swap"
        }
    })

    return exchange


def fetch_frame(exchange, symbol, timeframe, limit):
    candles = exchange.fetch_ohlcv(
        symbol,
        timeframe=timeframe,
        limit=limit
    )

    if not candles or len(candles) < 3:
        raise ValueError(
            f"Not enough candles for {symbol} {timeframe}"
        )

    df = pd.DataFrame(
        candles,
        columns=[
            "timestamp",
            "open",
            "high",
            "low",
            "close",
            "volume"
        ]
    )

    df["timestamp"] = pd.to_datetime(
        df["timestamp"],
        unit="ms",
        utc=True
    )

    for column in ["open", "high", "low", "close", "volume"]:
        df[column] = pd.to_numeric(
            df[column],
            errors="coerce"
        )

    df = df.dropna().reset_index(drop=True)

    # Ignore the currently forming candle.
    return df.iloc[:-1].reset_index(drop=True)


def save_signal(signal):
    fields = [
        "timestamp_utc",
        "symbol",
        "side",
        "entry",
        "stop_loss",
        "take_profit_1",
        "take_profit_2",
        "risk_usd",
        "position_notional_usd",
        "stop_pct",
        "reason"
    ]

    exists = SIGNALS_PATH.exists()

    with SIGNALS_PATH.open(
        "a",
        newline="",
        encoding="utf-8"
    ) as f:
        writer = csv.DictWriter(
            f,
            fieldnames=fields
        )

        if not exists:
            writer.writeheader()

        writer.writerow({
            key: signal.get(key, "")
            for key in fields
        })


def validate_markets(exchange, symbols):
    exchange.load_markets()

    for symbol in symbols:
        market = exchange.markets.get(symbol)

        if market is None:
            raise ValueError(
                f"Market not found on LBank: {symbol}"
            )

        if not market.get("swap"):
            raise ValueError(
                f"{symbol} is not recognized as a swap market"
            )

        log.info("Market verified: %s", symbol)


def run_once(exchange, config, state):
    for symbol in config["symbols"]:
        try:
            frames = {}

            for timeframe in TIMEFRAMES:
                frames[timeframe] = fetch_frame(
                    exchange,
                    symbol,
                    timeframe,
                    config["candle_limit"]
                )

            signal = generate_signal(
                symbol,
                frames,
                config
            )

            if not signal:
                log.info("%s: no signal", symbol)
                continue

            key = (
                f"{symbol}:{signal['side']}:"
                f"{signal['signal_candle_utc']}"
            )

            if (
                state["last_signal_keys"].get(symbol)
                == key
            ):
                log.info("%s: signal already reported", symbol)
                continue

            signal["timestamp_utc"] = (
                datetime.now(timezone.utc).isoformat()
            )

            save_signal(signal)

            print("\n========== NEW SIGNAL ==========")
            print("Symbol:", signal["symbol"])
            print("Side:", signal["side"])
            print("Entry:", signal["entry"])
            print("Stop Loss:", signal["stop_loss"])
            print("TP1:", signal["take_profit_1"])
            print("TP2:", signal["take_profit_2"])
            print("Risk USD:", signal["risk_usd"])
            print(
                "Position USD:",
                signal["position_notional_usd"]
            )
            print("Reason:", signal["reason"])
            print("================================\n")

            state["last_signal_keys"][symbol] = key
            save_state(state)

        except Exception:
            log.exception("%s processing error", symbol)


def main():
    config = load_config()
    state = load_state()
    exchange = make_exchange()

    log.info("Connecting to LBank...")

    validate_markets(
        exchange,
        config["symbols"]
    )

    log.info("LBank Crypto Scalp Signal Bot started")
    log.info("Configured symbols: %s", config["symbols"])

    while True:
        started = time.time()

        run_once(
            exchange,
            config,
            state
        )

        elapsed = time.time() - started

        sleep_seconds = max(
            5,
            config["poll_seconds"] - elapsed
        )

        time.sleep(sleep_seconds)


if __name__ == "__main__":
    main()
