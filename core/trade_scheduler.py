
import logging
import threading
import time
from datetime import time as clock_time, timedelta

import config.trading_config as trading_config
from config.trading_config import MORNING_CONFIRM_TIMES

from core.daily_scanner import DailyScanner
from core.decision_runner import DecisionRunner
from core.morning_confirmation import MorningConfirmation
from core.order_reconciler import OrderReconciler
from core.trade_finalizer import TradeFinalizer
from core.trade_monitor import TradeMonitor
from core.exit_executor import ExitExecutor
from core.trailing_stop_manager import TrailingStopManager

from providers.angel_client import AngelOneClient
from providers.angel_order_status_provider import AngelOrderStatusProvider
from providers.market_data_provider import MarketDataProvider

from repositories.order_repository import OrderRepository
from repositories.stock_repository import StockRepository
from repositories.trade_repository import TradeRepository
from repositories.settings_repository import SettingsRepository
from repositories.trade_history_repository import TradeHistoryRepository


from utils.trading_time import current_market_time, is_trading_day


logger = logging.getLogger(__name__)


class TradeScheduler:

    SCAN_START = clock_time(7, 0)
    SCAN_END = clock_time(8, 51)

    DECISION_START = clock_time(9, 15)
    DECISION_END = clock_time(10, 7)

    MARKET_START = clock_time(9, 15)
    MARKET_END = clock_time(15, 30)

    MONITOR_INTERVAL_SECONDS = 30
    RETRY_DELAY_SECONDS = 60
    CONFIRMATION_RETRY_WINDOW_MINUTES = 5

    FULL_EXIT_SIGNALS = {
        "INITIAL_SL_HIT",
        "BREAKEVEN_SL_HIT",
        "PROFIT_LOCK_SL_HIT",
        "TRAILING_SL_HIT",
        "TARGET_HIT_FULL",
        "HARD_EXIT_2R",
        "STOP_LOSS",
    }

    PAPER_EXIT_LEG_TYPES = {
        "EXIT",
        "PARTIAL_EXIT",
    }

    def __init__(self):
        self._stop_event = threading.Event()
        self._thread = None
        self._lock = threading.RLock()

        self._running_jobs = set()
        self._job_threads = {}

        self._completed = {
            "daily_scan": None,
            "decision": None,
        }

        self._next_retry = {}
        self._last_results = {}
        self._last_errors = {}

    def start(self):
        with self._lock:
            if self._thread and self._thread.is_alive():
                return

            self._stop_event.clear()

            self._thread = threading.Thread(
                target=self._loop,
                name="TradeScheduler",
                daemon=True,
            )

            self._thread.start()
            logger.info("Trade scheduler started")

    def stop(self):
        self._stop_event.set()

        thread = self._thread

        if thread and thread.is_alive():
            thread.join(timeout=5)

        with self._lock:
            job_threads = list(self._job_threads.values())

        for job_thread in job_threads:
            if job_thread.is_alive():
                job_thread.join(timeout=1)

        logger.info("Trade scheduler stopped")

    def _launch(self, name, run_date, target):
        with self._lock:
            if name in self._running_jobs:
                return False

            if self._completed.get(name) == run_date:
                return False

            if time.monotonic() < self._next_retry.get(name, 0):
                return False

            self._running_jobs.add(name)

            worker = threading.Thread(
                target=self._execute,
                args=(name, run_date, target),
                name=f"Scheduler-{name}",
                daemon=True,
            )

            self._job_threads[name] = worker
            worker.start()

            return True

    def _execute(self, name, run_date, target):
        try:
            result = target()

            if (
                name.startswith("morning_confirmation_")
                and isinstance(result, dict)
                and str(result.get("status", "")).upper()
                == "NOT_SCHEDULED"
            ):
                with self._lock:
                    self._last_results[name] = result
                    self._last_errors[name] = (
                        "Confirmation returned NOT_SCHEDULED"
                    )
                    self._next_retry[name] = (
                        time.monotonic() + self.RETRY_DELAY_SECONDS
                    )

                logger.warning(
                    "Morning confirmation not scheduled; retrying: %s",
                    name,
                )
                return

            with self._lock:
                self._last_results[name] = result
                self._last_errors.pop(name, None)
                self._next_retry.pop(name, None)
                self._completed[name] = run_date

            logger.info("Scheduled job completed: %s", name)

        except Exception as exc:
            with self._lock:
                self._last_errors[name] = str(exc)
                self._next_retry[name] = (
                    time.monotonic() + self.RETRY_DELAY_SECONDS
                )

            logger.exception("Scheduled job failed: %s", name)

        finally:
            with self._lock:
                self._running_jobs.discard(name)

    @staticmethod
    def _run_order_reconciliation():
        # Never connect to the broker for reconciliation in PAPER mode.
        if (
            trading_config.PAPER_TRADE
            or not trading_config.LIVE_TRADING_ENABLED
        ):
            return {
                "status": "DISABLED",
                "reason": "PAPER_MODE",
            }

        order_repo = OrderRepository()
        trade_repo = TradeRepository()
        settings_repo = SettingsRepository()
        trade_history_repo = TradeHistoryRepository()

        trade_finalizer = TradeFinalizer(
            trade_repo=trade_repo,
            trade_history_repo=trade_history_repo,
        )

        angel_client = AngelOneClient()

        try:
            angel_client.login()

            if not angel_client.is_connected():
                raise RuntimeError("Angel One connection failed.")

            status_provider = AngelOrderStatusProvider(angel_client)

            reconciler = OrderReconciler(
                order_repo=order_repo,
                trade_repo=trade_repo,
                status_provider=status_provider,
                settings_repo=settings_repo,
                trade_finalizer=trade_finalizer,
            )

            return reconciler.reconcile_pending()

        finally:
            try:
                settings_repo.connection.close()
            except Exception:
                logger.exception("Settings repository cleanup failed")

            for repository in (
                order_repo,
                trade_repo,
                trade_history_repo,
            ):
                close = getattr(repository, "close", None)

                if callable(close):
                    try:
                        close()
                    except Exception:
                        logger.exception(
                            "Repository cleanup failed: %s",
                            type(repository).__name__,
                        )

            try:
                angel_client.logout()
            except Exception:
                logger.exception(
                    "Angel One logout failed after reconciliation"
                )

    @staticmethod
    def _run_paper_trade_monitoring():
        """
        Monitor open PAPER trades and simulate exit fills.

        Angel One is used only for market data.
        No Angel One order API is called here.
        """
        if not trading_config.PAPER_TRADE:
            return {
                "status": "DISABLED",
                "reason": "PAPER_MODE_NOT_ENABLED",
            }

        stock_repo = StockRepository()
        trade_repo = TradeRepository()
        order_repo = OrderRepository()
        settings_repo = SettingsRepository()
        trade_history_repo = TradeHistoryRepository()

        trade_finalizer = TradeFinalizer(
            trade_repo=trade_repo,
            trade_history_repo=trade_history_repo,
        )

        angel_client = AngelOneClient()

        try:
            open_trades = trade_repo.fetch_open_trades()

            if not open_trades:
                return {
                    "status": "COMPLETED",
                    "monitored": 0,
                    "exit_orders_created": 0,
                    "paper_fills": 0,
                    "message": "No open trades to monitor.",
                }

            # Connect only for market data.
            angel_client.login()

            if not angel_client.is_connected():
                raise RuntimeError(
                    "Angel One market-data connection failed."
                )

            market_data_provider = MarketDataProvider(angel_client)

            trailing_manager = TrailingStopManager(trade_repo)

            monitor = TradeMonitor(
                trade_repo=trade_repo,
                stock_repo=stock_repo,
                market_data_provider=market_data_provider,
                trailing_stop_manager=trailing_manager,
            )

            exit_executor = ExitExecutor(
                trade_repo=trade_repo,
                order_repo=order_repo,
            )

            monitored_results = monitor.monitor_open_trades()

            # Only use valid prices returned by this monitoring cycle.
            prices = {}

            for result in monitored_results:
                if result.get("status") == "ERROR":
                    continue

                trade_id = result.get("trade_id")
                ltp = result.get("ltp")

                if trade_id is None or ltp is None:
                    continue

                price = float(ltp)

                if price <= 0:
                    continue

                prices[int(trade_id)] = price

            reconciler = OrderReconciler(
                order_repo=order_repo,
                trade_repo=trade_repo,
                status_provider=lambda order: {
                    "status": "complete",
                    "filled_qty": int(order["qty"]),
                    "avg_price": prices[int(order["trade_id"])],
                },
                settings_repo=settings_repo,
                trade_finalizer=trade_finalizer,
            )

            # Fetch pending PAPER exit orders from before this cycle.
            pending_orders = (
                order_repo.fetch_pending_paper_reconciliation()
            )

            existing_orders = [
                order
                for order in pending_orders
                if str(order.get("leg_type", "")).upper()
                in TradeScheduler.PAPER_EXIT_LEG_TYPES
            ]

            existing_order_ids = {
                order["id"] for order in existing_orders
            }

            trades_with_existing_orders = {
                int(order["trade_id"])
                for order in existing_orders
                if order.get("trade_id") is not None
            }

            existing_fills = 0

            # Reconcile previous pending orders using current LTP.
            for order in existing_orders:
                trade_id = order.get("trade_id")

                if trade_id is None:
                    continue

                trade_id = int(trade_id)

                if trade_id not in prices:
                    logger.warning(
                        "No current market price for pending PAPER "
                        "order %s",
                        order["id"],
                    )
                    continue

                try:
                    reconciler.reconcile_order(order)
                    existing_fills += 1

                except Exception:
                    logger.exception(
                        "PAPER reconciliation failed for order %s",
                        order["id"],
                    )

            # Do not create another exit for a trade that already had
            # a pending PAPER exit order at the start of this cycle.
            created_orders = 0

            for result in monitored_results:
                if result.get("status") == "ERROR":
                    continue

                if result.get("trade_id") is None:
                    continue

                trade_id = int(result["trade_id"])

                if trade_id not in prices:
                    continue

                if trade_id in trades_with_existing_orders:
                    continue

                partial_booking = result.get("partial_booking")
                exit_signal = result.get("exit_signal")

                try:
                    if partial_booking:
                        quantity = int(partial_booking["quantity"])

                        if quantity <= 0:
                            continue

                        order_result = exit_executor.execute_partial_exit(
                            trade_id=trade_id,
                            qty=quantity,
                            reason=partial_booking.get(
                                "reason",
                                "PARTIAL_BOOK",
                            ),
                        )

                        if order_result.get("success"):
                            created_orders += 1

                    elif exit_signal in TradeScheduler.FULL_EXIT_SIGNALS:
                        order_result = exit_executor.execute_full_exit(
                            trade_id=trade_id,
                            reason=exit_signal,
                        )

                        if order_result.get("success"):
                            created_orders += 1

                except Exception:
                    logger.exception(
                        "PAPER exit execution failed for trade %s",
                        trade_id,
                    )

            # Fetch again to include newly created PAPER exit orders.
            # Do not retry previous orders a second time in this cycle.
            pending_after_creation = (
                order_repo.fetch_pending_paper_reconciliation()
            )

            new_orders = [
                order
                for order in pending_after_creation
                if (
                    str(order.get("leg_type", "")).upper()
                    in TradeScheduler.PAPER_EXIT_LEG_TYPES
                    and order["id"] not in existing_order_ids
                )
            ]

            new_fills = 0

            for order in new_orders:
                trade_id = order.get("trade_id")

                if trade_id is None:
                    continue

                trade_id = int(trade_id)

                if trade_id not in prices:
                    logger.warning(
                        "No current market price for new PAPER order %s",
                        order["id"],
                    )
                    continue

                try:
                    reconciler.reconcile_order(order)
                    new_fills += 1

                except Exception:
                    logger.exception(
                        "New PAPER fill reconciliation failed for order %s",
                        order["id"],
                    )

            summary = {
                "status": "COMPLETED",
                "monitored": len(monitored_results),
                "existing_orders": len(existing_orders),
                "existing_fills": existing_fills,
                "exit_orders_created": created_orders,
                "new_paper_fills": new_fills,
                "errors": sum(
                    1
                    for result in monitored_results
                    if result.get("status") == "ERROR"
                ),
            }

            logger.info("PAPER monitoring completed: %s", summary)

            return summary

        finally:
            try:
                settings_repo.connection.close()
            except Exception:
                logger.exception("Settings repository cleanup failed")

            for repository in (
                stock_repo,
                trade_repo,
                order_repo,
                trade_history_repo,
            ):
                close = getattr(repository, "close", None)

                if callable(close):
                    try:
                        close()
                    except Exception:
                        logger.exception(
                            "Repository cleanup failed: %s",
                            type(repository).__name__,
                        )

            try:
                angel_client.logout()
            except Exception:
                logger.exception(
                    "Angel One market-data logout failed"
                )

    @staticmethod
    def _run_daily_scan():
        scanner = DailyScanner()
        return scanner.run()

    @staticmethod
    def _close_runner(runner):
        if runner is None:
            return

        closed = set()

        for attribute in (
            "swing_plan_repo",
            "trade_repo",
            "settings_repo",
        ):
            repository = getattr(runner, attribute, None)

            if repository is None or id(repository) in closed:
                continue

            closed.add(id(repository))

            close = getattr(repository, "close", None)

            if callable(close):
                close()

    @classmethod
    def _run_decision(cls):
        runner = None

        try:
            runner = DecisionRunner()
            runner.run()
            return {"status": "COMPLETED"}

        finally:
            cls._close_runner(runner)

    @staticmethod
    def _run_morning_confirmation(now):
        confirmation = MorningConfirmation()

        try:
            return confirmation.run(now=now)

        finally:
            repository = confirmation.trade_repo
            close = getattr(repository, "close", None)

            if callable(close):
                close()

    def _process(self, now):
        if not is_trading_day(now):
            return

        today = now.date().isoformat()
        current_time = now.time().replace(tzinfo=None)

        # Daily scan: once per trading day.
        if self.SCAN_START <= current_time <= self.SCAN_END:
            self._launch(
                "daily_scan",
                today,
                self._run_daily_scan,
            )

        # Decision processing starts after today's scan succeeds.
        with self._lock:
            scan_completed = self._completed["daily_scan"] == today

        if (
            scan_completed
            and self.DECISION_START <= current_time <= self.DECISION_END
        ):
            self._launch(
                "decision",
                today,
                self._run_decision,
            )

        # Morning confirmation retry window.
        for hour, minute in MORNING_CONFIRM_TIMES:
            job_name = f"morning_confirmation_{hour:02d}_{minute:02d}"

            slot_start = now.replace(
                hour=hour,
                minute=minute,
                second=0,
                microsecond=0,
            )

            slot_end = slot_start + timedelta(
                minutes=self.CONFIRMATION_RETRY_WINDOW_MINUTES
            )

            if slot_start <= now < slot_end:
                self._launch(
                    job_name,
                    today,
                    lambda scheduled_time=slot_start: (
                        self._run_morning_confirmation(scheduled_time)
                    ),
                )

        # Existing LIVE broker reconciliation schedule.
        if (
            self.MARKET_START <= current_time <= self.MARKET_END
            and not trading_config.PAPER_TRADE
            and trading_config.LIVE_TRADING_ENABLED
        ):
            reconciliation_slot = int(now.timestamp() // 30)

            self._launch(
                "order_reconciliation",
                f"{today}:{reconciliation_slot}",
                self._run_order_reconciliation,
            )

    def _process_paper_monitoring(self, now):
        if not trading_config.PAPER_TRADE:
            return

        if not is_trading_day(now):
            return

        current_time = now.time().replace(tzinfo=None)

        if not self.MARKET_START <= current_time <= self.MARKET_END:
            return

        today = now.date().isoformat()

        monitoring_slot = int(
            now.timestamp() // self.MONITOR_INTERVAL_SECONDS
        )

        self._launch(
            "paper_trade_monitoring",
            f"{today}:{monitoring_slot}",
            self._run_paper_trade_monitoring,
        )

    def _loop(self):
        logger.info("Trade scheduler loop started")

        while not self._stop_event.is_set():
            try:
                now = current_market_time()

                self._process(now)
                self._process_paper_monitoring(now)

            except Exception:
                logger.exception("Trade scheduler loop error")

            self._stop_event.wait(1)

        logger.info("Trade scheduler loop stopped")
