
import asyncio
import json
from datetime import date, datetime

from providers.nse_mcp_client import NSEMCPClient
from utils.logger import get_logger


logger = get_logger(__name__)


class NSEHistoricalProvider:

    CHUNK_MONTHS = 1
    MAX_CHUNKS = 18
    REQUEST_DELAY_SECONDS = 1.0

    def __init__(self, client=None, request_delay_seconds=None):
        self.client = client or NSEMCPClient()

        if request_delay_seconds is None:
            request_delay_seconds = self.REQUEST_DELAY_SECONDS

        self.request_delay_seconds = max(
            0.0,
            float(request_delay_seconds),
        )

    @staticmethod
    def _to_date(value):

        if isinstance(value, datetime):
            return value.date()

        if isinstance(value, date):
            return value

        return date.fromisoformat(str(value)[:10])

    @staticmethod
    def _decode_result(result):

        if not isinstance(result, dict):
            raise RuntimeError("Invalid NSE MCP response.")

        if result.get("isError"):
            raise RuntimeError(
                f"NSE MCP returned an error: {result.get('content')}"
            )

        structured = result.get("structuredContent")

        if structured is not None:
            return structured

        content = result.get("content") or []

        text_content = next(
            (
                item.get("text")
                for item in content
                if isinstance(item, dict) and item.get("text")
            ),
            None,
        )

        if not text_content:
            raise RuntimeError(
                "NSE MCP returned no historical response content."
            )

        try:
            return json.loads(text_content)

        except json.JSONDecodeError as exc:
            raise RuntimeError(
                "NSE MCP returned invalid JSON."
            ) from exc


    @staticmethod
    def _extract_records(payload):

        if isinstance(payload, list):
            return payload, None

        if not isinstance(payload, dict):
            logger.error(
                "NSE RESPONSE | Unexpected payload type=%s | Payload=%r",
                type(payload).__name__,
                payload,
            )
            raise RuntimeError(
                "Unexpected NSE historical response structure."
            )

        if "HISTORICAL_DATA" in payload:

            historical = payload["HISTORICAL_DATA"]

            if not isinstance(historical, dict):
                logger.error(
                    "NSE RESPONSE | Invalid HISTORICAL_DATA type=%s | "
                    "Payload=%r",
                    type(historical).__name__,
                    historical,
                )
                raise RuntimeError(
                    "Invalid HISTORICAL_DATA response."
                )

            if historical.get("status") not in (None, "SUCCESS"):
                logger.error(
                    "NSE RESPONSE | Historical request status=%s | "
                    "Response=%r",
                    historical.get("status"),
                    historical,
                )
                raise RuntimeError(
                    f"NSE historical request failed: {historical}"
                )

            payload = historical.get("data")

        if isinstance(payload, list):
            return payload, None

        if not isinstance(payload, dict):
            logger.error(
                "NSE RESPONSE | Invalid data payload type=%s | Payload=%r",
                type(payload).__name__,
                payload,
            )
            raise RuntimeError(
                "NSE historical data payload is invalid."
            )

        if isinstance(payload.get("data"), dict):
            payload = payload["data"]

        records = payload.get("data")

        if not isinstance(records, list):
            logger.error(
                "NSE RESPONSE | Unexpected historical format | "
                "Keys=%s | Payload=%r",
                list(payload.keys()),
                payload,
            )
            raise RuntimeError(
                "NSE historical records were not returned as a list."
            )

        next_end_date = payload.get("next_end_date")

        return records, next_end_date



    @staticmethod
    def _convert_record(record):

        if not isinstance(record, dict):
            return None

        series = str(record.get("series") or "").strip().upper()

        if series != "EQ":
            return None

        try:
            trading_date = str(record["date"])[:10]
            date.fromisoformat(trading_date)

            return [
                trading_date,
                float(record["open"]),
                float(record["high"]),
                float(record["low"]),
                float(record["close"]),
                float(record["volume"]),
            ]

        except (KeyError, TypeError, ValueError):
            return None

    async def _fetch_chunk(self, symbol, end_date):

        result = await self.client.call_tool(
            "bhavcopy",
            "get_stock_history",
            {
                "symbol": symbol,
                "months": self.CHUNK_MONTHS,
                "endDate": end_date,
            },
        )

        payload = self._decode_result(result)

        return self._extract_records(payload)


    async def _fetch_history(
        self,
        symbol,
        from_date,
        to_date,
    ):

        cursor = to_date
        collected = {}

        for chunk_number in range(1, self.MAX_CHUNKS + 1):

            if chunk_number > 1 and self.request_delay_seconds:
                await asyncio.sleep(self.request_delay_seconds)

            logger.info(
                "NSE history chunk | Symbol: %s | Chunk: %s | End date: %s",
                symbol,
                chunk_number,
                cursor,
            )

            records, next_end_date = await self._fetch_chunk(
                symbol,
                cursor.isoformat(),
            )

            valid_dates = []

            for record in records:

                candle = self._convert_record(record)

                if not candle:
                    continue

                candle_date = self._to_date(candle[0])

                # Track valid EQ dates even outside the requested range.
                valid_dates.append(candle_date)

                if from_date <= candle_date <= to_date:
                    collected[candle[0]] = candle

            # Stop when the returned EQ history has reached
            # or crossed the requested start date.
            if valid_dates and min(valid_dates) <= from_date:
                break

            # A chunk may contain only non-EQ records.
            # Continue pagination when the server supplies a cursor.
            if not next_end_date:
                raise RuntimeError(
                    f"NSE pagination cursor unavailable for {symbol}. "
                    f"Historical data may be incomplete. "
                    f"Collected candles: {len(collected)}."
                )

            next_cursor = self._to_date(next_end_date)

            if next_cursor >= cursor:
                raise RuntimeError(
                    f"NSE pagination did not move backwards for {symbol}."
                )

            cursor = next_cursor

        else:
            raise RuntimeError(
                f"Maximum NSE history chunks reached for {symbol}. "
                f"Historical data may be incomplete."
            )

        if not collected:
            raise RuntimeError(
                f"No valid EQ historical candles returned for {symbol}."
            )

        return [
            collected[key]
            for key in sorted(collected)
        ]

    def get_daily_candles(
        self,
        symbol,
        from_date,
        to_date,
    ):

        symbol = str(symbol or "").strip().upper()

        if symbol.endswith("-EQ"):
            symbol = symbol[:-3]

        if not symbol:
            raise ValueError("Stock symbol cannot be empty.")

        start = self._to_date(from_date)
        end = self._to_date(to_date)

        if start > end:
            raise ValueError(
                "Historical start date cannot be after end date."
            )

        logger.info(
            "NSE historical request | Symbol: %s | From: %s | To: %s",
            symbol,
            start,
            end,
        )

        try:
            try:
                asyncio.get_running_loop()

            except RuntimeError:
                pass

            else:
                raise RuntimeError(
                    "NSE synchronous adapter cannot run inside an "
                    "active asyncio event loop."
                )

            candles = asyncio.run(
                self._fetch_history(
                    symbol,
                    start,
                    end,
                )
            )

            logger.info(
                "NSE history completed | Symbol: %s | Candles: %s",
                symbol,
                len(candles),
            )

            return candles

        except Exception:
            logger.exception(
                "NSE historical retrieval failed for %s",
                symbol,
            )
            raise
