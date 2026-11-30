import logging
import math
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests

from .config import ScannerConfig, TIMEFRAME_MS
from .models import Candle, MarketDerivativeContext

logger = logging.getLogger(__name__)


class ExchangeDataError(Exception):
    """Raised when LBank market data is invalid or unavailable."""


class PerpetualDataClient:
    """
    LBank market data client.

    Candles: LBank Spot
    Derivatives: LBank Perpetual

    Binance and Bybit are not used.
    Order execution is not implemented.
    """

    SPOT_BASE_URL = "https://api.lbank.info"
    SPOT_KLINE_ENDPOINT = "/v2/kline.do"

    LBANK_ENDPOINTS = {
        "instruments": "/cfd/openApi/v1/pub/instrument",
        "market_data": "/cfd/openApi/v1/pub/marketData",
        "orderbook": "/cfd/openApi/v1/pub/marketOrder",
    }

    SPOT_INTERVALS = {
        "1m": "minute1",
        "5m": "minute5",
        "15m": "minute15",
        "1h": "hour1",
        "4h": "hour4",
    }

    def __init__(
        self,
        config: ScannerConfig,
        http_get: Optional[Callable[[str, Dict[str, Any]], Any]] = None,
        clock_ms_fn: Optional[Callable[[], int]] = None,
    ) -> None:
        self.config = config
        self._http_get = http_get or self._default_http_get
        self._clock_ms_fn = clock_ms_fn or (
            lambda: int(time.time() * 1000)
        )

        self._session = requests.Session()
        self._session.headers.update({
            "User-Agent": "PerpetualSMCScanner/3.2"
        })

    # =========================================================
    # BASIC HELPERS
    # =========================================================

    @staticmethod
    def _number(value: Any) -> Optional[float]:
        try:
            result = float(value)
            if math.isfinite(result):
                return result
        except (TypeError, ValueError, OverflowError):
            pass
        return None

    def _default_http_get(
        self,
        url: str,
        params: Dict[str, Any],
    ) -> Any:
        last_error = None

        retries = max(
            1,
            int(getattr(self.config, "max_retries", 3)),
        )

        timeout = getattr(
            self.config,
            "request_timeout",
            15,
        )

        backoff = getattr(
            self.config,
            "retry_backoff_base",
            1,
        )

        for attempt in range(retries):
            try:
                response = self._session.get(
                    url,
                    params=params,
                    timeout=timeout,
                )

                if (
                    response.status_code == 429
                    or response.status_code >= 500
                ):
                    if attempt + 1 < retries:
                        retry_after = self._number(
                            response.headers.get("Retry-After")
                        )
                        delay = (
                            retry_after
                            if retry_after is not None
                            else backoff * (2 ** attempt)
                        )
                        time.sleep(min(delay, 15))
                        continue

                response.raise_for_status()
                return response.json()

            except (
                requests.RequestException,
                ValueError,
            ) as exc:
                last_error = exc

                if attempt + 1 < retries:
                    time.sleep(
                        min(backoff * (2 ** attempt), 15)
                    )

        raise ExchangeDataError(
            f"HTTP request failed: {last_error}"
        )

    @staticmethod
    def _normalize_symbol(symbol: Any) -> str:
        if symbol is None:
            return ""

        return (
            str(symbol)
            .upper()
            .replace("_", "")
            .replace("-", "")
            .replace("/", "")
            .replace(":", "")
            .strip()
        )

    @staticmethod
    def _lbank_unwrap(data: Any) -> Any:
        if not isinstance(data, dict):
            return data

        error_code = data.get("error_code")

        if error_code not in (None, 0, "0"):
            raise ExchangeDataError(
                f"LBank API error: {error_code} - "
                f"{data.get('msg', data.get('message', ''))}"
            )

        if data.get("success") is False:
            raise ExchangeDataError(
                f"LBank request failed: "
                f"{data.get('msg', data.get('message', ''))}"
            )

        if str(data.get("result", "")).lower() == "false":
            raise ExchangeDataError(
                f"LBank request failed: "
                f"{data.get('msg', data.get('message', ''))}"
            )

        if "data" in data:
            return data["data"]

        return data

    @staticmethod
    def _find_lbank_symbol(
        rows: Any,
        target_symbol: str,
    ) -> Optional[Dict[str, Any]]:

        if isinstance(rows, dict):
            rows = (
                rows.get("list")
                or rows.get("instruments")
                or rows.get("marketData")
                or []
            )

        if not isinstance(rows, list):
            return None

        target = PerpetualDataClient._normalize_symbol(
            target_symbol
        )

        for row in rows:
            if not isinstance(row, dict):
                continue

            candidate = PerpetualDataClient._normalize_symbol(
                row.get("symbol")
            )

            if candidate == target:
                return row

        return None

    # =========================================================
    # CANDLE VALIDATION
    # =========================================================

    @staticmethod
    def validate_and_filter_candles(
        candles: List[Candle],
        timeframe: str,
        now_ms: int,
        min_required: int,
        max_gap_count: int = 2,
    ) -> Tuple[List[Candle], List[str]]:

        issues: List[str] = []

        if timeframe not in TIMEFRAME_MS:
            return [], [
                f"Unsupported timeframe: {timeframe}"
            ]

        tf_ms = TIMEFRAME_MS[timeframe]
        valid: List[Candle] = []

        for candle in candles:
            try:
                values = [
                    candle.open,
                    candle.high,
                    candle.low,
                    candle.close,
                    candle.volume,
                ]

                if not all(
                    math.isfinite(float(value))
                    for value in values
                ):
                    continue

                if (
                    not candle.is_closed
                    or candle.close_time_ms > now_ms
                ):
                    continue

                if (
                    candle.open <= 0
                    or candle.high <= 0
                    or candle.low <= 0
                    or candle.close <= 0
                    or candle.volume < 0
                ):
                    continue

                # Normalize minor wick/OHLC inconsistencies from exchange feeds
                norm_high = max(candle.high, candle.open, candle.close)
                norm_low = min(candle.low, candle.open, candle.close)
                if norm_high < norm_low:
                    continue

                if (
                    candle.open_time_ms < 0
                    or candle.close_time_ms < candle.open_time_ms
                ):
                    continue

                valid.append(
                    Candle(
                        open_time_ms=candle.open_time_ms,
                        open=candle.open,
                        high=norm_high,
                        low=norm_low,
                        close=candle.close,
                        volume=candle.volume,
                        close_time_ms=candle.close_time_ms,
                        is_closed=candle.is_closed,
                    )
                )

            except (
                TypeError,
                ValueError,
                AttributeError,
            ):
                continue

        valid.sort(
            key=lambda item: item.open_time_ms
        )

        deduped: List[Candle] = []
        seen = set()

        for candle in valid:
            if candle.open_time_ms not in seen:
                seen.add(candle.open_time_ms)
                deduped.append(candle)

        gaps = 0

        for index in range(1, len(deduped)):
            delta = (
                deduped[index].open_time_ms
                - deduped[index - 1].open_time_ms
            )

            if delta > tf_ms:
                gaps += 1

        effective_max_gaps = max(int(max_gap_count), 2)
        if gaps > effective_max_gaps:
            issues.append(
                f"{timeframe}: {gaps} candle gaps "
                f"(maximum allowed: {effective_max_gaps})"
            )

        if len(deduped) < min_required:
            issues.append(
                f"{timeframe}: insufficient closed candles "
                f"({len(deduped)}/{min_required})"
            )

        return deduped, issues

    # =========================================================
    # LBANK SPOT CANDLES
    # =========================================================

    def _parse_spot_candle(
        self,
        row: Any,
        timeframe: str,
    ) -> Optional[Candle]:
        try:
            if isinstance(row, dict):
                timestamp = (
                    row.get("timestamp")
                    or row.get("time")
                    or row.get("ts")
                )

                open_price = row.get("open")
                high = row.get("high")
                low = row.get("low")
                close = row.get("close")
                volume = row.get("volume")

            elif isinstance(row, (list, tuple)):
                if len(row) < 6:
                    return None

                timestamp = row[0]
                open_price = row[1]
                high = row[2]
                low = row[3]
                close = row[4]
                volume = row[5]

            else:
                return None

            timestamp = int(float(timestamp))

            if timestamp < 10_000_000_000:
                timestamp *= 1000

            open_price = float(open_price)
            high = float(high)
            low = float(low)
            close = float(close)
            volume = float(volume)

            if not all(
                math.isfinite(value)
                for value in (
                    open_price,
                    high,
                    low,
                    close,
                    volume,
                )
            ):
                return None

            tf_ms = TIMEFRAME_MS[timeframe]
            close_time = timestamp + tf_ms - 1

            return Candle(
                open_time_ms=timestamp,
                open=open_price,
                high=max(high, open_price, close),
                low=min(low, open_price, close),
                close=close,
                volume=volume,
                close_time_ms=close_time,
                is_closed=(
                    close_time <= self._clock_ms_fn()
                ),
            )

        except (
            TypeError,
            ValueError,
            IndexError,
            OverflowError,
            KeyError,
        ):
            return None

    def _fetch_lbank_spot_candles(
        self,
        symbol: str,
        timeframes: List[str],
    ) -> Tuple[Dict[str, List[Candle]], List[str]]:

        result: Dict[str, List[Candle]] = {}
        issues: List[str] = []

        spot_symbol = f"{symbol.lower()}_usdt"

        base_limit = min(
            max(
                int(getattr(self.config, "candle_limit", 300)),
                220,
            ),
            2000,
        )

        base_min_required = max(
            int(
                getattr(
                    self.config,
                    "min_candles_required",
                    220,
                )
            ),
            220,
        )

        max_gaps = max(
            int(
                getattr(
                    self.config,
                    "max_candle_gap_count",
                    2,
                )
            ),
            2,
        )

        # Ensure Layer-3 timeframes (5m, 1m) are also fetched for entry refinement
        extended_tfs = list(dict.fromkeys(list(timeframes) + ["5m", "1m"]))

        for timeframe in extended_tfs:
            interval = self.SPOT_INTERVALS.get(timeframe)
            is_ltf = timeframe in ("5m", "1m")

            if interval is None:
                if is_ltf:
                    continue
                raise ExchangeDataError(
                    f"Unsupported LBank Spot timeframe: {timeframe}"
                )

            tf_ms = TIMEFRAME_MS.get(timeframe)
            if not tf_ms:
                if is_ltf:
                    continue
                raise ExchangeDataError(
                    f"Missing timeframe duration: {timeframe}"
                )

            candle_limit = 120 if is_ltf else base_limit
            min_required = 30 if is_ltf else base_min_required

            start_time_seconds = (
                self._clock_ms_fn() - candle
