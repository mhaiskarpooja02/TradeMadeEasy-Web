"""Read-only historical candle retrieval through the configured Angel One client."""

import math
import re
from datetime import date, datetime, time, timedelta, timezone

from providers.angel_client import AngelOneClient
from providers.symbol_resolver import SymbolResolver


IST = timezone(timedelta(hours=5, minutes=30))


class AngelOneHistoricalDataError(RuntimeError):
    """Base error for Angel One historical market-data failures."""


class AngelOneAuthenticationError(AngelOneHistoricalDataError):
    """The configured Angel One session is expired or unauthenticated."""


class AngelOneRateLimitError(AngelOneHistoricalDataError):
    """Angel One rejected the request because of rate limiting."""


class InvalidInstrumentMappingError(AngelOneHistoricalDataError):
    """The symbol resolver did not return a usable NSE instrument mapping."""


class InvalidHistoricalResponseError(AngelOneHistoricalDataError):
    """Angel One returned a malformed or internally inconsistent response."""


class AngelOneHistoricalDataProvider:
    accepts_resolved_symbol = True

    INTERVALS = {
        "ONE_DAY": "ONE_DAY",
        "DAILY": "ONE_DAY",
        "1D": "ONE_DAY",
        "FIVE_MINUTE": "FIVE_MINUTE",
        "5_MINUTE": "FIVE_MINUTE",
        "5MINUTE": "FIVE_MINUTE",
        "5M": "FIVE_MINUTE",
    }

    def __init__(self, angel_client=None, symbol_resolver=None):
        self.angel_client = (
            angel_client if angel_client is not None else AngelOneClient()
        )
        self.symbol_resolver = (
            symbol_resolver
            if symbol_resolver is not None
            else SymbolResolver(read_only=True)
        )
        self._owns_symbol_resolver = symbol_resolver is None

    def close(self):
        if self._owns_symbol_resolver:
            self.symbol_resolver.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()

    @staticmethod
    def _to_datetime(value, end=False):
        if isinstance(value, datetime):
            result = value
        elif isinstance(value, date):
            result = datetime.combine(
                value,
                time.max if end else time.min,
            )
        else:
            text = str(value).strip()
            try:
                if len(text) == 10:
                    parsed_date = date.fromisoformat(text)
                    result = datetime.combine(
                        parsed_date,
                        time.max if end else time.min,
                    )
                else:
                    result = datetime.fromisoformat(
                        text.replace("Z", "+00:00")
                    )
            except ValueError as exc:
                raise ValueError(
                    "Historical dates must be ISO dates or datetimes."
                ) from exc

        if result.tzinfo is None:
            return result.replace(tzinfo=IST)
        return result.astimezone(IST)

    @classmethod
    def _normalize_interval(cls, interval):
        normalized = str(interval).strip().upper().replace("-", "_")
        try:
            return cls.INTERVALS[normalized]
        except KeyError as exc:
            raise ValueError(
                "Supported intervals are ONE_DAY and FIVE_MINUTE."
            ) from exc

    def _resolve_instrument(self, symbol, exchange, symbol_token=None):
        resolved = self.symbol_resolver.resolve(symbol)
        if not isinstance(resolved, dict):
            raise InvalidInstrumentMappingError(
                "No active instrument mapping was found for the requested symbol."
            )

        trading_symbol = str(
            resolved.get("trading_symbol") or resolved.get("symbol") or ""
        ).strip().upper()
        token = str(resolved.get("symbol_token") or "").strip()
        mapped_exchange = str(resolved.get("exchange") or "").strip().upper()
        supplied_token = (
            str(symbol_token).strip()
            if symbol_token is not None
            else token
        )

        requested_symbol = str(symbol).strip().upper()
        accepted_symbols = {requested_symbol}
        if not requested_symbol.endswith("-EQ"):
            accepted_symbols.add(f"{requested_symbol}-EQ")

        if (
            not trading_symbol
            or trading_symbol not in accepted_symbols
            or not token.isdigit()
            or not supplied_token.isdigit()
            or supplied_token != token
            or mapped_exchange != exchange
        ):
            raise InvalidInstrumentMappingError(
                "The resolved mapping does not match the requested symbol, "
                "token and exchange."
            )

        return trading_symbol, supplied_token

    def _get_session_client(self):
        if not self.angel_client.is_connected():
            self.angel_client.login()
        return self.angel_client.get_client()

    @staticmethod
    def _safe_error_detail(message):
        text = str(message or "").strip()
        if not text:
            return ""
        text = re.sub(
            (
                r"(?i)((?:jwt|refresh|feed|access)[-_ ]?)?"
                r"token\s*[:=]\s*[^,\s;]+"
            ),
            r"\1=<redacted>",
            text,
        )
        text = re.sub(
            (
                r"(?i)(api[_ -]?key|client[_ -]?(?:code|id)|password|"
                r"pin|totp|session)\s*[:=]\s*[^,\s;]+"
            ),
            r"\1=<redacted>",
            text,
        )
        return text[:200]

    @classmethod
    def _error_for_message(cls, message, status_code=None):
        text = str(message or "").lower()
        detail = cls._safe_error_detail(message)
        suffix = f" API message: {detail}" if detail else ""
        if status_code == 429 or any(
            marker in text
            for marker in (
                "rate limit",
                "too many request",
                "request limit",
                "exceed rate",
            )
        ):
            return AngelOneRateLimitError(
                "Angel One rejected the historical request due to rate limiting."
                + suffix
            )
        if status_code in (401, 403) or any(
            marker in text
            for marker in (
                "token expired",
                "token has expired",
                "expired token",
                "jwt expired",
                "jwt has expired",
                "invalid token",
                "session expired",
                "session is expired",
                "unauthorized",
                "authentication",
                "token is invalid",
                "invalid api key",
            )
        ):
            return AngelOneAuthenticationError(
                "Angel One rejected the configured authentication or API authorization."
                + suffix
            )
        return AngelOneHistoricalDataError(
            "Angel One historical candle retrieval failed."
            + suffix
        )

    @staticmethod
    def _number(value, field):
        if isinstance(value, bool):
            raise InvalidHistoricalResponseError(
                f"Historical candle has an invalid {field} value."
            )
        try:
            number = float(value)
        except (TypeError, ValueError) as exc:
            raise InvalidHistoricalResponseError(
                f"Historical candle has an invalid {field} value."
            ) from exc
        if not math.isfinite(number):
            raise InvalidHistoricalResponseError(
                f"Historical candle has an invalid {field} value."
            )
        return number

    @classmethod
    def _normalize_candle(cls, row, symbol, exchange, start, end):
        if not isinstance(row, (list, tuple)) or len(row) != 6:
            raise InvalidHistoricalResponseError(
                "Angel One returned a candle with an invalid structure."
            )

        try:
            timestamp_text = str(row[0]).strip().replace("Z", "+00:00")
            timestamp = datetime.fromisoformat(timestamp_text)
        except (TypeError, ValueError) as exc:
            raise InvalidHistoricalResponseError(
                "Angel One returned a candle with an invalid timestamp."
            ) from exc

        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=IST)
        if timestamp < start or timestamp > end:
            raise InvalidHistoricalResponseError(
                "Angel One returned a candle outside the requested date range."
            )

        open_price, high, low, close = (
            cls._number(value, field)
            for value, field in zip(
                row[1:5],
                ("open", "high", "low", "close"),
            )
        )
        volume_value = cls._number(row[5], "volume")

        if (
            min(open_price, high, low, close) <= 0
            or high < open_price
            or high < close
            or low > open_price
            or low > close
            or high < low
            or volume_value < 0
            or not volume_value.is_integer()
        ):
            raise InvalidHistoricalResponseError(
                "Angel One returned a candle with invalid OHLC or volume values."
            )

        return {
            "symbol": symbol,
            "exchange": exchange,
            "timestamp": timestamp.isoformat(),
            "open": open_price,
            "high": high,
            "low": low,
            "close": close,
            "volume": int(volume_value),
        }

    def get_historical_data(
        self,
        symbol,
        interval,
        from_date,
        to_date,
        exchange="NSE",
        symbol_token=None,
    ):
        requested_symbol = str(symbol or "").strip().upper()
        requested_exchange = str(exchange or "").strip().upper()
        if not requested_symbol or not requested_exchange:
            raise ValueError("A symbol and exchange are required.")

        start = self._to_datetime(from_date)
        end = self._to_datetime(to_date, end=True)
        if start > end:
            raise ValueError("from_date must not be later than to_date.")

        api_interval = self._normalize_interval(interval)
        trading_symbol, token = self._resolve_instrument(
            requested_symbol,
            requested_exchange,
            symbol_token=symbol_token,
        )
        request = {
            "exchange": requested_exchange,
            "symboltoken": token,
            "interval": api_interval,
            "fromdate": start.strftime("%Y-%m-%d %H:%M"),
            "todate": end.strftime("%Y-%m-%d %H:%M"),
        }

        try:
            response = self._get_session_client().getCandleData(request)
        except Exception as exc:
            status_code = getattr(exc, "status_code", None)
            if status_code is None:
                status_code = getattr(
                    getattr(exc, "response", None),
                    "status_code",
                    None,
                )
            mapped_error = self._error_for_message(exc, status_code)
            raise mapped_error from exc

        if not isinstance(response, dict):
            raise InvalidHistoricalResponseError(
                "Angel One returned an invalid historical response."
            )
        if response.get("status") is not True:
            raise self._error_for_message(
                response.get("message"),
                response.get("statusCode"),
            )

        rows = response.get("data")
        if not isinstance(rows, list):
            raise InvalidHistoricalResponseError(
                "Angel One returned an invalid historical candle list."
            )

        candles_by_timestamp = {}
        for row in rows:
            candle = self._normalize_candle(
                row,
                trading_symbol,
                requested_exchange,
                start,
                end,
            )
            timestamp = datetime.fromisoformat(
                candle["timestamp"]
            ).astimezone(timezone.utc)
            previous = candles_by_timestamp.get(timestamp)
            if previous is not None:
                if any(
                    previous[field] != candle[field]
                    for field in (
                        "symbol",
                        "exchange",
                        "open",
                        "high",
                        "low",
                        "close",
                        "volume",
                    )
                ):
                    raise InvalidHistoricalResponseError(
                        "Angel One returned conflicting candles for one timestamp."
                    )
                continue
            candles_by_timestamp[timestamp] = candle

        return [
            candles_by_timestamp[timestamp]
            for timestamp in sorted(candles_by_timestamp)
        ]
