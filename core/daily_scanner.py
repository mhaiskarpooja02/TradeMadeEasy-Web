
import time

from config.trading_config import HISTORY_DELAY
from core.indicator_calculator import IndicatorCalculator
from core.market_data_processor import MarketDataProcessor
from core.scan_result_builder import ScanResultBuilder
from repositories.stock_repository import StockRepository
from repositories.watchlist_repository import WatchlistRepository
from repositories.swing_plan_repository import SwingPlanRepository
from providers.angel_client import AngelOneClient
from providers.market_data_provider import MarketDataProvider
from providers.symbol_resolver import SymbolResolver
from utils.logger import get_logger


logger = get_logger(__name__)


class DailyScanner:

    def __init__(
        self,
        stock_repo=None,
        watchlist_repo=None,
        market_data_provider=None,
        symbol_resolver=None,
        indicator_calculator=None,
        result_builder=None,
        plan_repo=None,
    ):
        self.stock_repo = stock_repo or StockRepository()
        self.watchlist_repo = watchlist_repo or WatchlistRepository()
        self.plan_repo = plan_repo or SwingPlanRepository()

        self._owns_stock_repo = stock_repo is None
        self._owns_watchlist_repo = watchlist_repo is None
        self._owns_plan_repo = plan_repo is None

        self.angel_client = None

        if market_data_provider is None:
            self.angel_client = AngelOneClient()
            market_data_provider = MarketDataProvider(
                self.angel_client
            )

        self.symbol_resolver = (
            symbol_resolver or SymbolResolver(self.stock_repo)
        )

        self.market_data_processor = MarketDataProcessor(
            market_data_provider,
            self.symbol_resolver,
        )

        self.indicator_calculator = (
            indicator_calculator or IndicatorCalculator()
        )

        self.result_builder = (
            result_builder or ScanResultBuilder()
        )

    def run(self):
        results = []
        scanned = 0
        skipped = 0
        failed = 0

        try:
            stocks = self.stock_repo.get_active_symbols()

            logger.info(
                "Daily scanner started. Active symbols: %s",
                len(stocks),
            )

            if self.angel_client is not None:
                self.angel_client.login()

            for stock in stocks:
                symbol = stock["symbol"]

                try:
                    candles = (
                        self.market_data_processor.fetch_daily_candles(
                            stock
                        )
                    )

                    if not candles:
                        skipped += 1
                        continue

                    indicators = self.indicator_calculator.calculate(
                        candles
                    )

                    result = self.result_builder.build(
                        symbol,
                        candles,
                        indicators,
                    )

                    if not result:
                        skipped += 1
                        continue

                    # Persist each valid plan so DecisionRunner can process it.
                    result["atr"] = indicators.get("atr")
                    plan_id = self.plan_repo.save_plan(result)
                    result["swing_plan_id"] = plan_id

                    self.watchlist_repo.upsert(
                        symbol=result["symbol"],
                        strategy=result["strategy"],
                        bias=result["bias"],
                        score=result["score"],
                    )

                    results.append(result)
                    scanned += 1

                    logger.info(
                        "Scanner accepted %s with confidence %s",
                        symbol,
                        result["confidence"],
                    )

                except Exception:
                    failed += 1
                    logger.exception(
                        "Scanner failed for %s",
                        symbol,
                    )

                time.sleep(HISTORY_DELAY)

            summary = {
                "status": "COMPLETED",
                "total_symbols": len(stocks),
                "scanned": scanned,
                "skipped": skipped,
                "failed": failed,
                "results": results,
            }

            logger.info(
                "Daily scanner completed: %s",
                {
                    key: value
                    for key, value in summary.items()
                    if key != "results"
                },
            )

            return summary

        except Exception:
            logger.exception("Daily scanner failed.")
            raise

        finally:
            self.close()

    def close(self):
        if self._owns_stock_repo:
            self.stock_repo.close()

        if self._owns_watchlist_repo:
            self.watchlist_repo.close()

        if self._owns_plan_repo:
            self.plan_repo.close()

        if self.angel_client is not None:
            try:
                if self.angel_client.is_connected():
                    self.angel_client.logout()
            except Exception:
                logger.exception("Angel One logout failed.")
