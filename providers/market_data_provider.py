
import asyncio
import logging
import math

from core.nse_market_provider import NSEMarketProvider

logger = logging.getLogger(__name__)


class MarketDataProvider:

    def __init__(self, nse_provider=None):
        self.nse_provider = nse_provider or NSEMarketProvider()

    def _run_async(self, coroutine):
        return asyncio.run(coroutine)

    def get_ltp(self, exchange, trading_symbol, symbol_token):
        try:
            quote = self._run_async(
                self.nse_provider.get_live_quote(trading_symbol)
            )

            if not isinstance(quote, dict):
                raise RuntimeError(
                    f"Invalid NSE quote for {trading_symbol}"
                )

            ltp = float(quote["lastTradedPrice"])

            if not math.isfinite(ltp) or ltp <= 0:
                raise RuntimeError(
                    f"Invalid NSE LTP for {trading_symbol}: {ltp}"
                )

            return {
                "ltp": ltp,
                "data": quote,
                "source": "NSE_MCP",
            }

        except Exception:
            logger.exception(
                "NSE MCP LTP request failed for %s",
                trading_symbol,
            )
            raise
