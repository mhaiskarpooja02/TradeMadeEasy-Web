
import asyncio
import math
from datetime import datetime
from niftyterminal import get_stock_quote

from utils.logger import get_logger


logger = get_logger(__name__)


class NSEQuoteProvider:
    """NSE quote provider for PAPER trade monitoring."""

    def __init__(self):
        self.source = "NIFTYTERMINAL_NSE"

    @staticmethod
    def _fetch_quote(symbol):
        return asyncio.run(get_stock_quote(symbol))

    def get_ltp(self, exchange, trading_symbol, symbol_token=None):
        if str(exchange).upper() != "NSE":
            raise ValueError(
                f"Unsupported exchange for NSE quote provider: {exchange}"
            )

        symbol = str(trading_symbol).strip().upper()

        if not symbol:
            raise ValueError("Trading symbol cannot be empty.")

        try:
            quote = self._fetch_quote(symbol)

            if not isinstance(quote, dict):
                raise RuntimeError("Invalid NSE quote response.")

            response_symbol = str(
                quote.get("symbol") or ""
            ).strip().upper()

            if response_symbol != symbol:
                raise RuntimeError(
                    f"Quote symbol mismatch: requested {symbol}, "
                    f"received {response_symbol or 'UNKNOWN'}."
                )

            ltp = float(quote.get("ltp", 0))

            if not math.isfinite(ltp) or ltp <= 0:
                raise RuntimeError(
                    f"Invalid LTP received for {symbol}: {ltp}"
                )

            result = {
                "ltp": ltp,
                "symbol": symbol,
                "source": self.source,
                "retrieved_at": datetime.now().astimezone().isoformat(),
                "exchange_timestamp": (
                    quote.get("lastUpdateTime")
                    or quote.get("timestamp")
                ),
            }

            logger.info(
                "NSE quote received: %s | LTP: %.2f",
                symbol,
                ltp,
            )

            return result

        except Exception:
            logger.exception(
                "NSE quote request failed for %s",
                symbol,
            )
            raise
