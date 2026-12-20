
import csv
import json
import logging
import time
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import requests

from strategy import generate_signal

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"
SIGNALS_PATH = ROOT / "signals.csv"
STATE_PATH = ROOT / "state.json"

BASE_URL = "https://openapi.lbank.com"
TIMEFRAMES = ["1m", "5m", "15m"]

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)
log = logging.getLogger("lbank-scalp-bot")


class LBankClient:
    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({
            "Content-Type": "application/json"
        })

    def post_public(self, endpoint, payload):
        headers = {
            "ex-timestamp": str(time.time_ns())
        }

        response = self.session.post(
            BASE_URL + endpoint,
            json=payload,
            headers=headers,
            timeout=20
        )

        response.raise_for_status()
        result = response.json()

        if str(result.get("code")) != "200":
            raise RuntimeError(
                f"LBank API error: {result}"
            )

        return result.get("data", {})

    def validate_symbol(self, symbol):
        market_symbol = to_lbank_symbol(symbol)

        data = self.post_public(
            "/api/v3/market/symbols",
            {
                "category": "linear",
                "symbol": market_symbol
            }
        )

        markets = data.get("list", [])

        if not markets:
            raise ValueError(
                f"LBank linear market not found: {market_symbol}"
            )

        market = markets[0]

        if market.get("status") != "online":
            raise ValueError(
                f"Market is not online: {market_symbol}"
            )

        log.info(
            "LBank linear market verified: %s",
            market_symbol
        )

    def fetch_ohlcv(self, symbol, timeframe, limit):
        market_symbol = to_lbank_symbol(symbol)

        data = self.post_public(
            "/api/v3/market/kline",
            {
                "category": "linear",
                "symbol": market_symbol,
                "interval": timeframe,
                "limit": min(int(limit), 1000),
                "type": "market"
            }
        )

        rows = data.get("list", [])

        if not rows:
            raise ValueError(
                f"No candles returned for {market_symbol} {timeframe}"
            )

        candles = []

        for row in rows:
            candles.append({
                "timestamp": int(row["timestamp"]),
                "open": float(row["open"]),
                "high": float(row["high"]),
                "low": float(row["low"]),
                "close": float(row["close"]),
                "volume": float(row.get("qty", 0))
            })

        candles.sort(key=lambda candle: candle["timestamp"])

        return candles


def to_lbank_symbol(symbol):
    return (
        symbol.replace("/", "")
        .replace(":USDT", "")
        .upper()
    )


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
        "assumed_fee_per_side",
        "max_stop_pct",
        "stop_atr_buffer",
        "volume_multiplier"
    ]

    missing = [
        key for key in required
        if key not in config
    ]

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
            log.warning("Could not read state.json")

    return {"last_signal_keys": {}}


def save_state(state):
    STATE_PATH.write_text(
        json.dumps(state, indent=2),
        encoding="utf-8"
    )


def fetch_frame(exchange, symbol, timeframe, limit):
    candles = exchange.fetch_ohlcv(
        symbol,
        timeframe,
        limit
    )

    df = pd.DataFrame(candles)

    df["timestamp"] = pd.to_datetime(
        df["timestamp"],
        unit="ms",
        utc=True
    )

    for column in [
        "open", "high", "low", "close", "volume"
    ]:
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

            if state["last_signal_keys"].get(symbol) == key:
                continue

            signal["timestamp_utc"] = (
                datetime.now(timezone.utc).isoformat()
            )

            save_signal(signal)

            print("\n========== NEW LBank SIGNAL ==========")
            print("Symbol:", signal["symbol"])
            print("Side:", signal["side"])
            print("Entry:", signal["entry"])
            print("Stop Loss:", signal["stop_loss"])
            print("TP1:", signal["take_profit_1"])
            print("TP2:", signal["take_profit_2"])
            print("Risk USD:", signal["risk_usd"])
            print("Position USD:", signal["position_notional_usd"])
            print("Reason:", signal["reason"])
            print("======================================\n")

            state["last_signal_keys"][symbol] = key
            save_state(state)

        except Exception:
            log.exception("%s processing error", symbol)


def main():
    config = load_config()
    state = load_state()
    exchange = LBankClient()

    log.info("Connecting to official LBank V3 API")

    for symbol in config["symbols"]:
        exchange.validate_symbol(symbol)

    log.info("LBank connection verified")
    log.info("Symbols: %s", config["symbols"])

    while True:
        started = time.time()

        run_once(exchange, config, state)

        elapsed = time.time() - started

        time.sleep(
            max(5, config["poll_seconds"] - elapsed)
        )


if __name__ == "__main__":
    main()
