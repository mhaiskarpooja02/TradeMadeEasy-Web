
from datetime import datetime

from utils.logger import get_logger


logger = get_logger(__name__)


class MarketDataProvider:

    def __init__(self, angel_client):
        self.angel_client = angel_client

    def _get_client(self):
        return self.angel_client.get_client()

    @staticmethod
    def _validate_response(response, operation):
        if not isinstance(response, dict):
            raise RuntimeError(
                f"Invalid Angel One {operation} response."
            )

        if not response.get("status"):
            raise RuntimeError(
                response.get("message")
                or f"Angel One {operation} failed."
            )

        data = response.get("data")

        if data is None:
            raise RuntimeError(
                f"Angel One returned no data for {operation}."
            )

        return data

    def get_ltp(self, exchange, trading_symbol, symbol_token):
        try:
            response = self._get_client().ltpData(
                exchange,
                trading_symbol,
                str(symbol_token),
            )

            return self._validate_response(
                response,
                "LTP",
            )

        except Exception:
            logger.exception(
                "LTP request failed for %s",
                trading_symbol,
            )
            raise

    def get_historical_data(
        self,
        exchange,
        symbol_token,
        interval,
        from_date,
        to_date,
    ):
        if isinstance(from_date, datetime):
            from_date = from_date.strftime("%Y-%m-%d %H:%M")

        if isinstance(to_date, datetime):
            to_date = to_date.strftime("%Y-%m-%d %H:%M")

        params = {
            "exchange": exchange,
            "symboltoken": str(symbol_token),
            "interval": interval,
            "fromdate": from_date,
            "todate": to_date,
        }

        try:
            response = self._get_client().getCandleData(
                params
            )

            data = self._validate_response(
                response,
                "historical data",
            )

            return data

        except Exception:
            logger.exception(
                "Historical data request failed for token %s",
                symbol_token,
            )
            raise
