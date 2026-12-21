from datetime import datetime, timedelta

from config.trading_config import MIN_DAILY_CANDLES
from utils.logger import get_logger


logger = get_logger(__name__)


class MarketDataProcessor:

    INTERVAL = "ONE_DAY"

    def __init__(self, market_data_provider, symbol_resolver):
        self.market_data_provider = market_data_provider
        self.symbol_resolver = symbol_resolver

    @staticmethod
    def _normalize_candle(row):

        if not isinstance(row, (list, tuple)) or len(row) < 6:
            return None

        try:
            candle = {
                "timestamp": row[0],
                "open": float(row[1]),
                "high": float(row[2]),
                "low": float(row[3]),
                "close": float(row[4]),
                "volume": float(row[5]),
            }

            if min(
                candle["open"],
                candle["high"],
                candle["low"],
                candle["close"],
            ) <= 0:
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

            if candle["volume"] < 0:
                return None

            return candle

        except (TypeError, ValueError):
            return None

    def fetch_daily_candles(self, stock):

        symbol = str(stock.get("symbol") or "").strip().upper()

        if not symbol:
            return []

        end_date = datetime.now()
        start_date = end_date - timedelta(days=400)

        # NSE MCP uses the exchange symbol directly.
        # Angel One continues using its existing token-based contract.
        if hasattr(
            self.market_data_provider,
            "get_daily_candles",
        ):

            raw_data = self.market_data_provider.get_daily_candles(
                symbol=symbol,
                from_date=start_date,
                to_date=end_date,
            )

        else:

            resolved = self.symbol_resolver.resolve(symbol)

            if not resolved:
                logger.warning(
                    "Cannot resolve symbol: %s",
                    symbol,
                )
                return []

            raw_data = self.market_data_provider.get_historical_data(
                exchange="NSE",
                symbol_token=resolved["symbol_token"],
                interval=self.INTERVAL,
                from_date=start_date,
                to_date=end_date,
            )

        if not isinstance(raw_data, list):
            raise RuntimeError(
                f"Invalid historical data for {symbol}."
            )

        candles = []

        for row in raw_data:

            candle = self._normalize_candle(row)

            if candle:
                candles.append(candle)

        candles.sort(
            key=lambda item: str(item["timestamp"])
        )

        unique = {}

        for candle in candles:
            unique[str(candle["timestamp"])] = candle

        candles = list(unique.values())

        if len(candles) < MIN_DAILY_CANDLES:

            logger.info(
                "Skipping %s: only %s valid daily candles.",
                symbol,
                len(candles),
            )

            return []

        return candles