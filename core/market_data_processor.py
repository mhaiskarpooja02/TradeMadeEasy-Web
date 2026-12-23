
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import math

from config.trading_config import MIN_DAILY_CANDLES
from utils.logger import get_logger


logger = get_logger(__name__)


class MarketDataProcessor:

    INTERVAL = "ONE_DAY"
    IST = ZoneInfo("Asia/Kolkata")

    def __init__(self, market_data_provider, symbol_resolver):
        self.market_data_provider = market_data_provider
        self.symbol_resolver = symbol_resolver

        logger.info(
            "MARKET DATA PROCESSOR | Initialized | Provider=%s",
            type(market_data_provider).__name__,
        )

    @staticmethod
    def _normalize_candle(row):

        try:
            if isinstance(row, dict):
                raw_timestamp = (
                    row.get("date")
                    or row.get("timestamp")
                    or row.get("datetime")
                )

                raw_values = (
                    row.get("open"),
                    row.get("high"),
                    row.get("low"),
                    row.get("close"),
                    row.get("volume"),
                )

            elif isinstance(row, (list, tuple)) and len(row) >= 6:
                raw_timestamp = row[0]
                raw_values = (
                    row[1],
                    row[2],
                    row[3],
                    row[4],
                    row[5],
                )

            else:
                return None

            if raw_timestamp is None:
                return None

            if isinstance(raw_timestamp, datetime):
                timestamp = raw_timestamp.strftime("%Y-%m-%d")
            else:
                timestamp = str(raw_timestamp).strip()[:10]

            datetime.strptime(timestamp, "%Y-%m-%d")

            candle = {
                "timestamp": timestamp,
                "open": float(raw_values[0]),
                "high": float(raw_values[1]),
                "low": float(raw_values[2]),
                "close": float(raw_values[3]),
                "volume": float(raw_values[4]),
            }

            values = [
                candle["open"],
                candle["high"],
                candle["low"],
                candle["close"],
                candle["volume"],
            ]

            if not all(math.isfinite(value) for value in values):
                return None

            if min(
                candle["open"],
                candle["high"],
                candle["low"],
                candle["close"],
            ) <= 0:
                return None

            if candle["volume"] < 0:
                return None

            if candle["high"] < max(
                candle["open"],
                candle["close"],
                candle["low"],
            ):
                return None

            if candle["low"] > min(
                candle["open"],
                candle["close"],
                candle["high"],
            ):
                return None

            return candle

        except (TypeError, ValueError, OverflowError):
            return None

    def fetch_daily_candles(self, stock):

        symbol = str(
            stock.get("symbol") or ""
        ).strip().upper()

        logger.info(
            "MARKET DATA | Fetch requested | Symbol=%s",
            symbol,
        )

        if not symbol:
            logger.warning(
                "MARKET DATA | Rejected | Reason=Empty symbol"
            )
            return []

        end_date = datetime.now(self.IST)
        start_date = end_date - timedelta(days=400)

        logger.info(
            "MARKET DATA | Date range | Symbol=%s | From=%s | To=%s",
            symbol,
            start_date.date(),
            end_date.date(),
        )

        if hasattr(
            self.market_data_provider,
            "get_daily_candles",
        ):

            logger.info(
                "MARKET DATA | Provider method=get_daily_candles | "
                "Symbol=%s",
                symbol,
            )

            raw_data = self.market_data_provider.get_daily_candles(
                symbol=symbol,
                from_date=start_date,
                to_date=end_date,
            )

        else:
            logger.info(
                "MARKET DATA | Provider method=get_historical_data | "
                "Resolving symbol=%s",
                symbol,
            )

            resolved = self.symbol_resolver.resolve(symbol)

            if not resolved:
                logger.warning(
                    "MARKET DATA | Symbol resolution failed | Symbol=%s",
                    symbol,
                )
                return []

            logger.info(
                "MARKET DATA | Symbol resolved | Symbol=%s",
                symbol,
            )

            raw_data = self.market_data_provider.get_historical_data(
                exchange="NSE",
                symbol_token=resolved["symbol_token"],
                interval=self.INTERVAL,
                from_date=start_date,
                to_date=end_date,
            )

        if not isinstance(raw_data, list):
            logger.error(
                "MARKET DATA | Invalid provider response | "
                "Symbol=%s | ResponseType=%s",
                symbol,
                type(raw_data).__name__,
            )
            raise RuntimeError(
                f"Invalid historical data for {symbol}."
            )

        logger.info(
            "MARKET DATA | Raw response received | "
            "Symbol=%s | RawRows=%s",
            symbol,
            len(raw_data),
        )

        candles = []
        rejected_count = 0

        for row in raw_data:
            candle = self._normalize_candle(row)

            if candle:
                candles.append(candle)
            else:
                rejected_count += 1

        logger.info(
            "MARKET DATA | Normalization completed | "
            "Symbol=%s | Valid=%s | Rejected=%s",
            symbol,
            len(candles),
            rejected_count,
        )

        candles.sort(
            key=lambda item: item["timestamp"]
        )

        unique = {}

        for candle in candles:
            unique[candle["timestamp"]] = candle

        duplicate_count = len(candles) - len(unique)
        candles = list(unique.values())

        logger.info(
            "MARKET DATA | Deduplication completed | "
            "Symbol=%s | Duplicates=%s | Final=%s",
            symbol,
            duplicate_count,
            len(candles),
        )

        if len(candles) < MIN_DAILY_CANDLES:
            logger.info(
                "MARKET DATA | Skipping symbol | "
                "Symbol=%s | ValidCandles=%s | Required=%s",
                symbol,
                len(candles),
                MIN_DAILY_CANDLES,
            )
            return []

        logger.info(
            "MARKET DATA | Fetch completed | "
            "Symbol=%s | Candles=%s | FirstDate=%s | LastDate=%s",
            symbol,
            len(candles),
            candles[0]["timestamp"],
            candles[-1]["timestamp"],
        )

        return candles
