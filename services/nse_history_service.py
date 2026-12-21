
import logging

from providers.nse_historical_provider import NSEHistoricalProvider


logger = logging.getLogger(__name__)


class NSEHistoryService:

    def __init__(self):
        self.provider = NSEHistoricalProvider()

    async def get_historical_data(
        self,
        symbol,
        months=1,
        end_date="today"
    ):

        symbol = symbol.strip().upper()

        logger.info(
            "History service started | Symbol: %s | Months: %s",
            symbol,
            months
        )

        try:
            history = await self.provider.get_historical_data(
                symbol=symbol,
                months=months,
                end_date=end_date
            )

            logger.info(
                "History service completed | Symbol: %s",
                symbol
            )

            return history

        except Exception:
            logger.exception(
                "History service failed | Symbol: %s",
                symbol
            )
            raise
