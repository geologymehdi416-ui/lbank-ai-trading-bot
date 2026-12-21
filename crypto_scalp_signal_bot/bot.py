
import csv
import json
import logging
import os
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
    format="%(asctime)s | %(levelname)s | %(message)s",
    force=True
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
            raise RuntimeError(f"LBank API error: {result}")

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
                f"Linear market not found: {market_symbol}"
            )

        if markets[0].get("status") != "online":
            raise ValueError(
                f"Market is not online: {market_symbol}"
            )

        log.info("Market verified: %s", market_symbol)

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
                f"No candles: {market_symbol} {timeframe}"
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

        candles.sort(
            key=lambda candle: candle["timestamp"]
        )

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

    config["poll_seconds"] = max(
        60,
        int(config["poll_seconds"])
    )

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
        "open",
        "high",
        "low",
        "close",
        "volume"
    ]:
        df[column] = pd.to_numeric(
            df[column],
            errors="coerce"
        )

    df = df.dropna().reset_index(drop=True)

    # Ignore the currently forming candle.
    df = df.iloc[:-1].reset_index(drop=True)

    if df.empty:
        raise ValueError(
            f"No completed candles for {symbol} {timeframe}"
        )

    return df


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


def send_telegram(signal):
    token = os.getenv(
        "TELEGRAM_BOT_TOKEN", ""
    ).strip()

    chat_id = os.getenv(
        "TELEGRAM_CHAT_ID", ""
    ).strip()

    if not token or not chat_id:
        log.error("Telegram secrets are missing.")
        return False

    message = (
        "NEW CRYPTO SCALP SIGNAL\n\n"
        f"Symbol: {signal.get('symbol', '')}\n"
        f"Side: {signal.get('side', '')}\n"
        f"Entry: {signal.get('entry', '')}\n"
        f"Stop Loss: {signal.get('stop_loss', '')}\n"
        f"Take Profit 1: {signal.get('take_profit_1', '')}\n"
        f"Take Profit 2: {signal.get('take_profit_2', '')}\n"
        f"Risk USD: {signal.get('risk_usd', '')}\n"
        f"Position USD: {signal.get('position_notional_usd', '')}\n"
        f"Reason: {signal.get('reason', '')}\n\n"
        "Signal only. No order was placed."
    )

    url = (
        f"https://api.telegram.org/bot{token}/sendMessage"
    )

    try:
        response = requests.post(
            url,
            json={
                "chat_id": chat_id,
                "text": message,
                "disable_web_page_preview": True
            },
            timeout=20
        )

        response.raise_for_status()
        result = response.json()

        if not result.get("ok"):
            log.error(
                "Telegram rejected message: %s",
                result
            )
            return False

        log.info("Telegram message sent successfully")
        return True

    except requests.RequestException:
        log.exception("Telegram sending failed")
        return False


def run_once(exchange, config, state):
    for symbol in config["symbols"]:
        log.info("Checking symbol: %s", symbol)

        try:
            frames = {}

            for timeframe in TIMEFRAMES:
                frames[timeframe] = fetch_frame(
                    exchange,
                    symbol,
                    timeframe,
                    config["candle_limit"]
                )

                log.info(
                    "%s %s: received %s completed candles",
                    symbol,
                    timeframe,
                    len(frames[timeframe])
                )

            signal = generate_signal(
                symbol,
                frames,
                config
            )

            if not signal:
                log.info(
                    "%s: no valid signal in this scan",
                    symbol
                )
                continue

            key = (
                f"{symbol}:{signal['side']}:"
                f"{signal['signal_candle_utc']}"
            )

            if (
                state["last_signal_keys"].get(symbol)
                == key
            ):
                log.info(
                    "%s: signal already reported",
                    symbol
                )
                continue

            signal["timestamp_utc"] = (
                datetime.now(timezone.utc).isoformat()
            )

            log.info(
                "New signal found: %s %s",
                symbol,
                signal["side"]
            )

            sent = send_telegram(signal)

            if sent:
                save_signal(signal)

                state["last_signal_keys"][symbol] = key
                save_state(state)

                log.info(
                    "%s: signal saved successfully",
                    symbol
                )
            else:
                log.error(
                    "%s: Telegram failed; signal will be retried",
                    symbol
                )

        except Exception:
            log.exception(
                "%s processing error",
                symbol
            )


def main():
    log.info("Starting continuous LBank signal bot")

    config = load_config()
    state = load_state()
    exchange = LBankClient()

    log.info("Connecting to official LBank V3 API")

    for symbol in config["symbols"]:
        exchange.validate_symbol(symbol)

    log.info("LBank connection verified")
    log.info("Symbols: %s", config["symbols"])

    log.info(
        "Scan interval: %s seconds",
        config["poll_seconds"]
    )

    scan_number = 0

    while True:
        scan_number += 1
        started = time.monotonic()

        log.info(
            "========== SCAN CYCLE %s STARTED ==========",
            scan_number
        )

        run_once(exchange, config, state)

        elapsed = time.monotonic() - started

        wait_time = max(
            1,
            config["poll_seconds"] - elapsed
        )

        log.info(
            "SCAN CYCLE %s COMPLETED | "
            "Duration: %.1f seconds | "
            "Next scan in: %.1f seconds",
            scan_number,
            elapsed,
            wait_time
        )

        time.sleep(wait_time)


if __name__ == "__main__":
    try:
        main()

    except KeyboardInterrupt:
        log.info("Bot stopped manually")

    except Exception:
        log.exception("Bot startup failed")
        raise
