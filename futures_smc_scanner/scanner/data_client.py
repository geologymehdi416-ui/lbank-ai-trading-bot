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

            start_time_seconds = int(
                (self._clock_ms_fn() - candle_limit * tf_ms) // 1000
            )

            params = {
                "symbol": spot_symbol,
                "size": candle_limit,
                "type": interval,
                "time": start_time_seconds,
            }

            try:
                response = self._http_get(
                    self.SPOT_BASE_URL + self.SPOT_KLINE_ENDPOINT,
                    params,
                )

                rows = self._lbank_unwrap(response)

            except Exception as exc:
                if is_ltf:
                    logger.debug(
                        "Optional LTF fetch skipped for %s %s: %s",
                        spot_symbol,
                        timeframe,
                        exc,
                    )
                    continue
                raise ExchangeDataError(
                    f"LBank SPOT Kline failed "
                    f"({spot_symbol}, {timeframe}): {exc}"
                ) from exc

            if isinstance(rows, dict):
                rows = (
                    rows.get("data")
                    or rows.get("list")
                    or rows.get("klines")
                    or []
                )

            if not isinstance(rows, list):
                if is_ltf:
                    continue
                raise ExchangeDataError(
                    f"LBank Spot invalid Kline response: {timeframe}"
                )

            parsed: List[Candle] = []

            for row in rows:
                candle = self._parse_spot_candle(
                    row,
                    timeframe,
                )
                if candle is not None:
                    parsed.append(candle)

            valid, candle_issues = (
                self.validate_and_filter_candles(
                    parsed,
                    timeframe,
                    self._clock_ms_fn(),
                    min_required,
                    max_gaps,
                )
            )

            result[timeframe] = valid
            if not is_ltf:
                issues.extend(candle_issues)

        fatal = [i for i in issues if "insufficient" in i.lower()]

        if fatal:
            raise ExchangeDataError("; ".join(fatal))

        return result, issues
