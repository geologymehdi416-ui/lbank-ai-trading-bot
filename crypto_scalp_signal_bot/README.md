Crypto Scalp Signal Bot

A Python-based cryptocurrency futures scalping signal bot.

Features

- Scans BTC/USDT and ETH/USDT
- Uses 1m, 5m and 15m candles
- Calculates EMA, RSI, ATR and VWAP
- Generates LONG and SHORT signals
- Calculates stop loss and take profit levels
- Saves signals in signals.csv

Installation

pip install -r requirements.txt

Run

python bot.py

Configuration

Edit config.json to change:

- Trading symbols
- Account balance
- Risk percentage
- Maximum leverage
- Polling interval

Important

This bot only generates trading signals.
It does not place real orders or execute trades.

Use at your own risk. Always test signals before trading with real money.