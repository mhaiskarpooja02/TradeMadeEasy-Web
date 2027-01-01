
import threading
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from config.trading_config import HISTORY_DELAY

from core.indicator_calculator import IndicatorCalculator
from core.market_data_processor import MarketDataProcessor
from core.scan_result_builder import ScanResultBuilder

from repositories.stock_repository import StockRepository
from repositories.watchlist_repository import WatchlistRepository
from repositories.swing_plan_repository import SwingPlanRepository
from repositories.trade_repository import TradeRepository

from providers.symbol_resolver import SymbolResolver

from utils.logger import get_logger


logger = get_logger(__name__)

_DAILY_SCAN_LOCK = threading.Lock()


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
        trade_repo=None,
    ):
        self._owns_stock_repo = stock_repo is None
        self._owns_watchlist_repo = watchlist_repo is None
        self._owns_plan_repo = plan_repo is None
        self._owns_trade_repo = trade_repo is None

        self.stock_repo = (
            stock_repo if stock_repo is not None else StockRepository()
        )
        self.watchlist_repo = (
            watchlist_repo if watchlist_repo is not None
            else WatchlistRepository()
        )
        self.plan_repo = (
            plan_repo if plan_repo is not None else SwingPlanRepository()
        )
        self.trade_repo = (
            trade_repo if trade_repo is not None else TradeRepository()
        )

        self.market_data_provider = market_data_provider

        self.symbol_resolver = (
            symbol_resolver
            if symbol_resolver is not None
            else SymbolResolver(self.stock_repo)
        )

        self.indicator_calculator = (
            indicator_calculator
            if indicator_calculator is not None
            else IndicatorCalculator()
        )

        self.result_builder = (
            result_builder
            if result_builder is not None
            else ScanResultBuilder()
        )

        self.market_data_processor = None

        if self.market_data_provider is not None:
            self.market_data_processor = MarketDataProcessor(
                self.market_data_provider,
                self.symbol_resolver,
            )

        self._closed = False

        logger.info(
            "DAILY SCAN | Scanner initialized | "
            "StockRepository=%s | WatchlistRepository=%s | "
            "PlanRepository=%s | TradeRepository=%s",
            type(self.stock_repo).__name__,
            type(self.watchlist_repo).__name__,
            type(self.plan_repo).__name__,
            type(self.trade_repo).__name__,
        )

    @staticmethod
    def _normalize_symbol(symbol):
        return str(symbol or "").strip().upper()

    @staticmethod
    def _safe_count(data):
        if data is None:
            return 0

        try:
            return len(data)
        except TypeError:
            return -1

    @staticmethod
    def _get_symbols(records):
        symbols = []

        for record in records:
            if isinstance(record, dict):
                symbol = record.get("symbol")
            else:
                symbol = None

            if symbol:
                symbols.append(str(symbol).strip().upper())

        return symbols

    def _initialize_market_data_provider(self):

        if self.market_data_processor is not None:
            logger.info(
                "DAILY SCAN | Market data processor already initialized."
            )
            return

        logger.info(
            "DAILY SCAN | Initializing NSE MCP historical provider."
        )

        # Lazy import: MCP must not be imported during FastAPI startup.
        from providers.nse_historical_provider import NSEHistoricalProvider

        self.market_data_provider = NSEHistoricalProvider()

        self.market_data_processor = MarketDataProcessor(
            self.market_data_provider,
            self.symbol_resolver,
        )

        logger.info(
            "DAILY SCAN | NSE MCP historical provider initialized."
        )

    @staticmethod
    def _generate_reports(summary, generated_at):

        report_result = {
            "report_generation_status": "FAILED",
            "pdf_status": "NOT_GENERATED",
            "csv_status": "NOT_GENERATED",
            "pdf_path": None,
            "csv_path": None,
            "email_status": "NOT_ATTEMPTED",
            "report_error": None,
        }

        # PDF generation
        try:
            from reports.scan_report_generator import ScanReportGenerator

            report_result["pdf_path"] = (
                ScanReportGenerator().generate(summary, generated_at)
            )

            report_result["pdf_status"] = "SUCCESS"

            logger.info(
                "DAILY SCAN | PDF report generated: %s",
                report_result["pdf_path"],
            )

        except Exception as exc:
            report_result["report_error"] = f"PDF: {exc}"

            logger.exception(
                "DAILY SCAN | PDF report generation failed."
            )

        # CSV generation
        try:
            from reports.scan_csv_exporter import ScanCSVExporter

            report_result["csv_path"] = (
                ScanCSVExporter().generate(summary, generated_at)
            )

            report_result["csv_status"] = "SUCCESS"

            logger.info(
                "DAILY SCAN | CSV report generated: %s",
                report_result["csv_path"],
            )

        except Exception as exc:
            error = f"CSV: {exc}"

            report_result["report_error"] = (
                f"{report_result['report_error']}; {error}"
                if report_result["report_error"]
                else error
            )

            logger.exception(
                "DAILY SCAN | CSV report generation failed."
            )

        # Combined report status
        successful_reports = sum([
            report_result["pdf_status"] == "SUCCESS",
            report_result["csv_status"] == "SUCCESS",
        ])

        if successful_reports == 2:
            report_result["report_generation_status"] = "SUCCESS"

        elif successful_reports == 1:
            report_result["report_generation_status"] = "PARTIAL"

        # Email only successfully generated files.
        attachments = [
            report_result["pdf_path"],
            report_result["csv_path"],
        ]

        attachments = [
            path for path in attachments if path
        ]

        if not attachments:
            logger.warning(
                "DAILY SCAN | Email skipped because no report was generated."
            )
            return report_result

        try:
            from config.email_config import EMAIL_ENABLED

            if not EMAIL_ENABLED:
                report_result["email_status"] = "DISABLED"

                logger.info(
                    "DAILY SCAN | Email delivery disabled in configuration."
                )

                return report_result

            from services.email_service import EmailService

            sent = EmailService.send(
                subject=(
                    f"Daily Scan Report - {generated_at:%Y-%m-%d}"
                ),
                body=(
                    "Daily scan completed.\n\n"
                    f"Status: {summary.get('status')}\n"
                    f"Total stocks: {summary.get('total_symbols', 0)}\n"
                    f"Eligible stocks: {summary.get('eligible_symbols', 0)}\n"
                    f"Qualified opportunities: {summary.get('scanned', 0)}\n"
                    f"Skipped: {summary.get('skipped', 0)}\n"
                    f"Failed: {summary.get('failed', 0)}\n"
                ),
                attachments=attachments,
            )

            report_result["email_status"] = (
                "SENT" if sent else "FAILED"
            )

            logger.info(
                "DAILY SCAN | Email delivery status: %s",
                report_result["email_status"],
            )

        except Exception as exc:
            report_result["email_status"] = "FAILED"

            error = f"Email: {exc}"

            report_result["report_error"] = (
                f"{report_result['report_error']}; {error}"
                if report_result["report_error"]
                else error
            )

            logger.exception(
                "DAILY SCAN | Email delivery failed."
            )

        return report_result

    def _read_scan_universe(self):

        logger.info(
            "DAILY SCAN | STEP 1 | Reading active Nifty 500 stocks."
        )

        active_stocks = self.stock_repo.get_active_nifty500_symbols()

        if active_stocks is None:
            raise RuntimeError(
                "StockRepository.get_active_nifty500_symbols() "
                "returned None."
            )

        logger.info(
            "DAILY SCAN | STEP 1 | Database returned %s active "
            "Nifty 500 stocks.",
            len(active_stocks),
        )

        stocks = active_stocks

        logger.info(
            "DAILY SCAN | STEP 1 | Selected all %s active Nifty 500 "
            "stocks for scanning.",
            len(stocks),
        )

        logger.info(
            "DAILY SCAN | STEP 1 | Selected symbols: %s",
            self._get_symbols(stocks),
        )

        return stocks

    def _read_exclusions(self):

        logger.info(
            "DAILY SCAN | STEP 2 | Reading existing watchlist from database."
        )

        watchlist_rows = self.watchlist_repo.fetch_all()

        if watchlist_rows is None:
            raise RuntimeError(
                "WatchlistRepository.fetch_all() returned None."
            )

        watchlist_symbols = {
            self._normalize_symbol(row["symbol"])
            for row in watchlist_rows
            if str(row.get("status") or "").strip().upper()
            in {"WATCH", "APPROVED"}
        }

        logger.info(
            "DAILY SCAN | STEP 2 | Watchlist DB records: %s",
            len(watchlist_rows),
        )

        logger.info(
            "DAILY SCAN | STEP 2 | Watchlist symbols: %s",
            sorted(watchlist_symbols),
        )

        logger.info(
            "DAILY SCAN | STEP 3 | Reading active trades from database."
        )

        active_trades = self.trade_repo.fetch_active_trades()

        if active_trades is None:
            raise RuntimeError(
                "TradeRepository.fetch_active_trades() returned None."
            )

        active_trade_symbols = {
            self._normalize_symbol(trade["symbol"])
            for trade in active_trades
        }

        logger.info(
            "DAILY SCAN | STEP 3 | Active trade DB records: %s",
            len(active_trades),
        )

        logger.info(
            "DAILY SCAN | STEP 3 | Active trade symbols: %s",
            sorted(active_trade_symbols),
        )

        return watchlist_symbols, active_trade_symbols

    def _filter_stocks(
        self,
        stocks,
        watchlist_symbols,
        active_trade_symbols,
    ):

        logger.info(
            "DAILY SCAN | STEP 4 | Applying stock exclusions."
        )

        excluded_symbols = (
            watchlist_symbols | active_trade_symbols
        )

        eligible_stocks = [
            stock for stock in stocks
            if self._normalize_symbol(stock.get("symbol"))
            not in excluded_symbols
        ]

        excluded_watchlist_count = sum(
            1 for stock in stocks
            if self._normalize_symbol(stock.get("symbol"))
            in watchlist_symbols
        )

        # Disjoint count: a symbol already counted as watchlist-excluded
        # is not counted again as active-trade-excluded.
        excluded_trade_count = sum(
            1 for stock in stocks
            if self._normalize_symbol(stock.get("symbol"))
            in active_trade_symbols
            and self._normalize_symbol(stock.get("symbol"))
            not in watchlist_symbols
        )

        excluded_count = len(stocks) - len(eligible_stocks)

        logger.info(
            "DAILY SCAN | STEP 4 | Filtering completed."
        )

        logger.info(
            "DAILY SCAN | FILTER SUMMARY | "
            "Initial: %s | Watchlist excluded: %s | "
            "Active trade excluded: %s | Total excluded: %s | "
            "Eligible: %s",
            len(stocks),
            excluded_watchlist_count,
            excluded_trade_count,
            excluded_count,
            len(eligible_stocks),
        )

        logger.info(
            "DAILY SCAN | FILTERED OUT SYMBOLS: %s",
            [
                self._normalize_symbol(stock.get("symbol"))
                for stock in stocks
                if self._normalize_symbol(stock.get("symbol"))
                in excluded_symbols
            ],
        )

        logger.info(
            "DAILY SCAN | ELIGIBLE SYMBOLS: %s",
            self._get_symbols(eligible_stocks),
        )

        return (
            eligible_stocks,
            excluded_watchlist_count,
            excluded_trade_count,
        )

    def run(self, progress_callback=None):

        logger.info(
            "DAILY SCAN | Run requested."
        )

        if not _DAILY_SCAN_LOCK.acquire(blocking=False):
            logger.warning(
                "DAILY SCAN | Another scan is already running."
            )
            raise RuntimeError("Daily scan is already running.")

        try:
            generated_at = datetime.now(
                ZoneInfo("Asia/Kolkata")
            )

            logger.info(
                "DAILY SCAN | Started at %s",
                generated_at.isoformat(),
            )

            results = []
            scanned = 0
            skipped = 0
            failed = 0

            insufficient_data = 0
            no_signal = 0
            failed_symbols = []

            # STEP 0: Initialize market-data provider.
            self._initialize_market_data_provider()

            # STEP 1: Read all active Nifty 500 constituents.
            stocks = self._read_scan_universe()

            # STEP 2 and 3: Read watchlist and active trades.
            (
                watchlist_symbols,
                active_trade_symbols,
            ) = self._read_exclusions()

            # STEP 4: Filter stocks.
            (
                eligible_stocks,
                excluded_watchlist_count,
                excluded_trade_count,
            ) = self._filter_stocks(
                stocks,
                watchlist_symbols,
                active_trade_symbols,
            )

            skipped = len(stocks) - len(eligible_stocks)
            total = len(eligible_stocks)

            logger.info(
                "DAILY SCAN | SCAN INITIALIZED | "
                "Total selected: %s | Eligible: %s | Excluded: %s",
                len(stocks),
                total,
                skipped,
            )

            def report_progress(processed):

                if progress_callback is None:
                    return

                progress_callback({
                    "processed": processed,
                    "total": total,
                    "eligible_symbols": total,
                    "scanned": scanned,
                    "skipped": skipped,
                    "failed": failed,
                    "excluded_watchlist": excluded_watchlist_count,
                    "excluded_active_trade": excluded_trade_count,
                    "insufficient_data": insufficient_data,
                    "no_signal": no_signal,
                    "results": results.copy(),
                    "failed_symbols": failed_symbols.copy(),
                })

            report_progress(0)

            # STEP 5: Fetch historical candles and evaluate eligible stocks.
            for index, stock in enumerate(eligible_stocks, start=1):

                symbol = self._normalize_symbol(stock.get("symbol"))

                logger.info(
                    "DAILY SCAN | [%s/%s] STARTED | "
                    "Stock: %s | Qualified: %s | Skipped: %s | Failed: %s",
                    index,
                    total,
                    symbol,
                    scanned,
                    skipped,
                    failed,
                )

                try:
                    logger.info(
                        "DAILY SCAN | [%s/%s] FETCHING HISTORICAL DATA | "
                        "Symbol: %s",
                        index,
                        total,
                        symbol,
                    )

                    candles = self.market_data_processor.fetch_daily_candles(
                        stock
                    )

                    candle_count = self._safe_count(candles)

                    logger.info(
                        "DAILY SCAN | [%s/%s] HISTORICAL DATA RETURNED | "
                        "Symbol: %s | Type: %s | Records: %s",
                        index,
                        total,
                        symbol,
                        type(candles).__name__,
                        candle_count,
                    )

                    if not candles:
                        skipped += 1
                        insufficient_data += 1

                        logger.warning(
                            "DAILY SCAN | [%s/%s] SKIPPED | "
                            "Symbol: %s | Reason: No historical candles.",
                            index,
                            total,
                            symbol,
                        )
                        continue

                    # Calculate indicators.
                    logger.info(
                        "DAILY SCAN | [%s/%s] CALCULATING INDICATORS | "
                        "Symbol: %s",
                        index,
                        total,
                        symbol,
                    )

                    indicators = self.indicator_calculator.calculate(candles)

                    logger.info(
                        "DAILY SCAN | [%s/%s] INDICATORS COMPLETED | "
                        "Symbol: %s | Values: %s",
                        index,
                        total,
                        symbol,
                        indicators,
                    )

                    # Build scan result.
                    logger.info(
                        "DAILY SCAN | [%s/%s] BUILDING SCAN RESULT | "
                        "Symbol: %s",
                        index,
                        total,
                        symbol,
                    )

                    result = self.result_builder.build(
                        symbol,
                        candles,
                        indicators,
                    )

                    if not result:
                        skipped += 1
                        no_signal += 1

                        logger.info(
                            "DAILY SCAN | [%s/%s] SKIPPED | "
                            "Symbol: %s | Reason: No qualifying setup.",
                            index,
                            total,
                            symbol,
                        )
                        continue

                    result["atr"] = indicators.get("atr")

                    logger.info(
                        "DAILY SCAN | [%s/%s] QUALIFIED | "
                        "Symbol: %s | Result: %s",
                        index,
                        total,
                        symbol,
                        result,
                    )

                    # Save swing plan.
                    logger.info(
                        "DAILY SCAN | [%s/%s] SAVING SWING PLAN | "
                        "Symbol: %s",
                        index,
                        total,
                        symbol,
                    )

                    plan_id = self.plan_repo.save_plan(result)

                    result["swing_plan_id"] = plan_id

                    logger.info(
                        "DAILY SCAN | [%s/%s] SWING PLAN SAVED | "
                        "Symbol: %s | Plan ID: %s",
                        index,
                        total,
                        symbol,
                        plan_id,
                    )

                    # Save/update watchlist.
                    logger.info(
                        "DAILY SCAN | [%s/%s] UPSERTING WATCHLIST | "
                        "Symbol: %s",
                        index,
                        total,
                        symbol,
                    )

                    watchlist_saved = self.watchlist_repo.upsert(
                        symbol=result["symbol"],
                        strategy=result["strategy"],
                        bias=result["bias"],
                        score=result["score"],
                        swing_plan_id=plan_id,
                    )

                    logger.info(
                        "DAILY SCAN | [%s/%s] WATCHLIST UPSERT RESULT | "
                        "Symbol: %s | Return: %s",
                        index,
                        total,
                        symbol,
                        watchlist_saved,
                    )

                    results.append(result)
                    scanned += 1

                    logger.info(
                        "DAILY SCAN | [%s/%s] COMPLETED | "
                        "Symbol: %s | Confidence: %s",
                        index,
                        total,
                        symbol,
                        result.get("confidence"),
                    )

                except Exception as exc:
                    failed += 1

                    failure = {
                        "symbol": symbol,
                        "error": str(exc),
                    }

                    failed_symbols.append(failure)

                    logger.exception(
                        "DAILY SCAN | [%s/%s] FAILED | "
                        "Symbol: %s | Error: %s",
                        index,
                        total,
                        symbol,
                        exc,
                    )

                finally:
                    logger.info(
                        "DAILY SCAN | [%s/%s] FINISHED | "
                        "Stock: %s | Qualified: %s | "
                        "Skipped: %s | Failed: %s",
                        index,
                        total,
                        symbol,
                        scanned,
                        skipped,
                        failed,
                    )

                    report_progress(index)

                    if index < total:
                        time.sleep(HISTORY_DELAY)

            # STEP 6: Build final scan summary.
            summary = {
                "status": (
                    "COMPLETED" if failed == 0 else "PARTIAL"
                ),
                "total_symbols": len(stocks),
                "eligible_symbols": total,
                "excluded_watchlist": excluded_watchlist_count,
                "excluded_active_trade": excluded_trade_count,
                "scanned": scanned,
                "skipped": skipped,
                "insufficient_data": insufficient_data,
                "no_signal": no_signal,
                "failed": failed,
                "failed_symbols": failed_symbols,
                "results": results,
            }

            logger.info(
                "DAILY SCAN | SCAN LOOP FINISHED | "
                "Total: %s | Eligible: %s | Qualified: %s | "
                "Skipped: %s | Failed: %s",
                len(stocks),
                total,
                scanned,
                skipped,
                failed,
            )

            # STEP 7: Generate reports and email.
            logger.info(
                "DAILY SCAN | STEP 7 | Generating PDF and CSV reports."
            )

            report_result = self._generate_reports(
                summary,
                generated_at,
            )

            summary.update(report_result)

            # Scan status reflects scanning and persistence only.
            summary["scan_status"] = (
                "PARTIAL" if failed > 0 else "COMPLETED"
            )

            # Reporting and email status remain independent.
            summary["status"] = summary["scan_status"]

            logger.info(
                "DAILY SCAN | FINAL SUMMARY | "
                "Total: %s | Eligible: %s | Qualified: %s | "
                "Skipped: %s | Insufficient data: %s | "
                "No signal: %s | Failed: %s | "
                "Scan status: %s | Report status: %s | "
                "Email status: %s",
                len(stocks),
                total,
                scanned,
                skipped,
                insufficient_data,
                no_signal,
                failed,
                summary["scan_status"],
                summary["report_generation_status"],
                summary["email_status"],
            )

            logger.info(
                "DAILY SCAN | Run completed."
            )

            return summary

        except Exception:
            logger.exception(
                "DAILY SCAN | Fatal error during scan."
            )
            raise

        finally:
            try:
                self.close()
            finally:
                _DAILY_SCAN_LOCK.release()

    def close(self):

        if self._closed:
            return

        self._closed = True

        if self._owns_stock_repo:
            self.stock_repo.close()

        if self._owns_watchlist_repo:
            self.watchlist_repo.close()

        if self._owns_plan_repo:
            self.plan_repo.close()

        if self._owns_trade_repo:
            self.trade_repo.close()

        logger.info(
            "DAILY SCAN | Owned repositories closed."
        )
