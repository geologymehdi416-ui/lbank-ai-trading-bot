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

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)
log = logging.getLogger("scalp-bot")


def load_config():
    with CONFIG_PATH.open(encoding="utf-8") as f:
        return json.load(f)


def load_state():
    if STATE_PATH.exists():
        try:
            return json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    return {"last_signal_keys": {}}


def save_state(state):
    STATE_PATH.write_text(
        json.dumps(state, indent=2),
        encoding="utf-8"
    )


def make_exchange():
    return ccxt.binanceusdm({
        "enableRateLimit": True
    })


def fetch_frame(exchange, symbol, timeframe, limit):
    candles = exchange.fetch_ohlcv(
        symbol, timeframe=timeframe, limit=limit
    )
    df = pd.DataFrame(
        candles,
        columns=[
            "timestamp", "open", "high",
            "low", "close", "volume"
        ]
    )
    df["timestamp"] = pd.to_datetime(
        df["timestamp"], unit="ms", utc=True
    )
    return df.iloc[:-1].reset_index(drop=True)


def save_signal(signal):
    fields = [
        "timestamp_utc", "symbol", "side",
        "entry", "stop_loss",
        "take_profit_1", "take_profit_2",
        "risk_usd", "position_notional_usd",
        "stop_pct", "reason"
    ]
    exists = SIGNALS_PATH.exists()

    with SIGNALS_PATH.open(
        "a", newline="", encoding="utf-8"
    ) as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        if not exists:
            writer.writeheader()
        writer.writerow({
            key: signal.get(key, "") for key in fields
        })


def run_once(exchange, config, state):
    for symbol in config["symbols"]:
        try:
            frames = {
                tf: fetch_frame(
                    exchange, symbol, tf,
                    config["candle_limit"]
                )
                for tf in ["1m", "5m", "15m"]
            }

            signal = generate_signal(symbol, frames, config)

            if not signal:
                log.info("%s: no signal", symbol)
                continue

            key = (
                f"{symbol}:{signal['side']}:"
                f"{signal['signal_candle_utc']}"
            )

            if state["last_signal_keys"].get(symbol) == key:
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
            print("Position USD:", signal["position_notional_usd"])
            print("Reason:", signal["reason"])
            print("================================\n")

            state["last_signal_keys"][symbol] = key
            save_state(state)

        except Exception as error:
            log.exception("%s error: %s", symbol, error)


def main():
    config = load_config()
    state = load_state()
    exchange = make_exchange()

    log.info("Crypto Scalp Signal Bot started")

    while True:
        started = time.time()
        run_once(exchange, config, state)
        elapsed = time.time() - started
        time.sleep(max(5, config["poll_seconds"] - elapsed))


if __name__ == "__main__":
    main()
