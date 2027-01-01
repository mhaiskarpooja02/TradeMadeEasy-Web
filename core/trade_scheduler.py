
import logging
import math
import threading
import time
from datetime import time as clock_time, timedelta

import config.trading_config as trading_config
from config.trading_config import MORNING_CONFIRM_TIMES

from core.daily_scanner import DailyScanner
from core.decision_runner import DecisionRunner
from core.morning_confirmation import MorningConfirmation
from core.order_reconciler import OrderReconciler
from core.paper_monitor_cycle import serialized_paper_monitor_cycle
from core.trade_finalizer import TradeFinalizer
from core.trade_monitor import TradeMonitor
from core.exit_executor import ExitExecutor
from core.trailing_stop_manager import TrailingStopManager

from providers.angel_client import AngelOneClient
from providers.angel_order_status_provider import AngelOrderStatusProvider
from providers.nse_quote_provider import NSEQuoteProvider

from repositories.order_repository import OrderRepository
from repositories.stock_repository import StockRepository
from repositories.trade_repository import TradeRepository
from repositories.settings_repository import SettingsRepository
from repositories.trade_history_repository import TradeHistoryRepository

from utils.trading_time import (
    current_market_time,
    is_market_open,
    is_trading_day,
)


logger = logging.getLogger(__name__)


class TradeScheduler:

    SCAN_START = clock_time(7, 0)
    SCAN_END = clock_time(8, 51)

    DECISION_START = clock_time(9, 15)
    DECISION_END = clock_time(10, 7)

    MARKET_START = clock_time(9, 15)
    MARKET_END = clock_time(15, 30)

    EOD_REPORT_START = clock_time(15, 35)
    EOD_REPORT_END = clock_time(18, 55)

    MONITOR_INTERVAL_SECONDS = 60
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
            "eod_reports": None,
        }

        self._next_retry = {}
        self._last_results = {}
        self._last_errors = {}

    # ------------------------------------------------------------------
    # Scheduler lifecycle
    # ------------------------------------------------------------------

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

            # Morning confirmation: retry when not yet scheduled.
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

            # Daily scanner: PARTIAL and FAILED remain retryable.
            if name == "daily_scan":
                scan_status = (
                    str(
                        result.get(
                            "scan_status",
                            result.get("status", ""),
                        )
                    ).upper()
                    if isinstance(result, dict)
                    else "FAILED"
                )

                if scan_status != "COMPLETED":
                    error_message = (
                        f"Daily scan returned status: {scan_status}"
                    )

                    with self._lock:
                        self._last_results[name] = result
                        self._last_errors[name] = error_message
                        self._next_retry[name] = (
                            time.monotonic()
                            + self.RETRY_DELAY_SECONDS
                        )

                    logger.warning(
                        "%s; daily scan will be retried.",
                        error_message,
                    )
                    return

            # Successful job completion.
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

    # ------------------------------------------------------------------
    # PAPER exit-order recovery
    # ------------------------------------------------------------------

    @staticmethod
    def _paper_exit_fill_status(order):
        try:
            requested_qty = int(order.get("qty") or 0)
            filled_qty = int(order.get("paper_fill_qty") or 0)
            fill_price = float(order.get("paper_fill_price"))
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(
                "Persisted PAPER exit fill quantity or price is incomplete."
            ) from exc

        if (
            requested_qty <= 0
            or filled_qty != requested_qty
            or not math.isfinite(fill_price)
            or fill_price <= 0
        ):
            raise ValueError(
                "Persisted PAPER exit fill details are invalid or incomplete."
            )

        return {
            "status": "complete",
            "filled_qty": filled_qty,
            "avg_price": fill_price,
        }

    @classmethod
    def _reconcile_pending_paper_exit_orders(
        cls,
        order_repo,
        trade_repo,
        reconciler,
    ):
        """
        Recover persisted PAPER exit orders.

        This method deliberately has no market-hours restriction.
        Pending order recovery must remain available outside market hours.
        """
        limit = 100

        while True:
            pending_orders = order_repo.fetch_pending_paper_reconciliation(
                limit=limit
            )

            if len(pending_orders) < limit:
                break

            if limit >= 1_000_000_000:
                raise RuntimeError(
                    "Pending PAPER order count exceeds the safe recovery "
                    "scan limit. New exit orders are blocked."
                )

            limit *= 2

        exit_orders = [
            order
            for order in pending_orders
            if str(order.get("leg_type") or "").strip().upper()
            in cls.PAPER_EXIT_LEG_TYPES
        ]

        grouped_trade_ids = {}
        trades_with_existing_orders = set()

        for order in exit_orders:
            trade_id = order.get("trade_id")

            try:
                normalized_trade_id = int(trade_id)
            except (TypeError, ValueError, OverflowError):
                continue

            grouped_trade_ids.setdefault(
                normalized_trade_id,
                [],
            ).append(order)

            trades_with_existing_orders.add(normalized_trade_id)

        result = {
            "orders": exit_orders,
            "reconciled": 0,
            "manual_review": [],
            "failed": [],
            "trades_with_existing_orders": trades_with_existing_orders,
            "block_new_exit_orders": False,
        }

        ambiguous_trade_ids = {
            trade_id
            for trade_id, orders in grouped_trade_ids.items()
            if len(orders) != 1
        }

        for order in exit_orders:
            order_id = order.get("id")

            try:
                trade_id = int(order.get("trade_id"))
            except (TypeError, ValueError, OverflowError):
                result["block_new_exit_orders"] = True

                result["manual_review"].append({
                    "order_id": order_id,
                    "trade_id": order.get("trade_id"),
                    "reason": (
                        "Order has a missing or invalid trade reference."
                    ),
                })
                continue

            if order_id is None:
                result["manual_review"].append({
                    "order_id": None,
                    "trade_id": trade_id,
                    "reason": (
                        "Pending PAPER exit order has no order ID."
                    ),
                })
                continue

            if trade_id in ambiguous_trade_ids:
                result["manual_review"].append({
                    "order_id": order_id,
                    "trade_id": trade_id,
                    "reason": (
                        "Multiple pending PAPER exit orders reference "
                        "this trade."
                    ),
                })
                continue

            trade = trade_repo.fetch_by_id(trade_id)

            try:
                matched_trade_id = (
                    int(trade.get("id")) if trade else None
                )
            except (TypeError, ValueError, OverflowError):
                matched_trade_id = None

            if not trade or matched_trade_id != trade_id:
                result["block_new_exit_orders"] = True

                result["manual_review"].append({
                    "order_id": order_id,
                    "trade_id": trade_id,
                    "reason": (
                        "Referenced trade does not exist or does not match."
                    ),
                })
                continue

            trade_status = str(
                trade.get("status") or ""
            ).strip().upper()

            if trade_status not in {"OPEN", "PARTIAL", "EXITED"}:
                result["manual_review"].append({
                    "order_id": order_id,
                    "trade_id": trade_id,
                    "reason": (
                        f"Trade status {trade_status or 'UNKNOWN'} is not "
                        "valid for pending exit recovery."
                    ),
                })
                continue

            try:
                fill_status = cls._paper_exit_fill_status(order)
            except ValueError as exc:
                result["manual_review"].append({
                    "order_id": order_id,
                    "trade_id": trade_id,
                    "reason": str(exc),
                })
                continue

            if trade_status == "EXITED":
                fill_ledger = trade_repo.fetch_applied_order_fill(
                    order_id
                )

                if not fill_ledger:
                    result["manual_review"].append({
                        "order_id": order_id,
                        "trade_id": trade_id,
                        "reason": (
                            "Trade is EXITED but this order has no "
                            "applied-fill ledger entry."
                        ),
                    })
                    continue

                persisted_value = round(
                    fill_status["filled_qty"]
                    * fill_status["avg_price"],
                    2,
                )

                ledger_value = round(
                    float(fill_ledger.get("cumulative_value") or 0),
                    2,
                )

                if (
                    int(fill_ledger.get("cumulative_qty") or 0)
                    != fill_status["filled_qty"]
                    or abs(ledger_value - persisted_value) > 0.02
                ):
                    result["manual_review"].append({
                        "order_id": order_id,
                        "trade_id": trade_id,
                        "reason": (
                            "Persisted PAPER fill does not match the "
                            "applied trade-fill ledger."
                        ),
                    })
                    continue

            try:
                reconciler.reconcile_order(order)
                result["reconciled"] += 1

            except Exception as exc:
                logger.exception(
                    "Pending PAPER exit recovery failed for order %s",
                    order_id,
                )

                result["failed"].append({
                    "order_id": order_id,
                    "trade_id": trade_id,
                    "reason": str(exc),
                })

        return result

    # ------------------------------------------------------------------
    # PAPER trade monitoring and exit execution
    # ------------------------------------------------------------------

    @staticmethod
    @serialized_paper_monitor_cycle
    def _run_paper_trade_monitoring(dependencies=None):
        """
        Monitor open PAPER trades and simulate/reconcile exit fills.

        Pending exit reconciliation is permitted at all times.

        Quote monitoring and new PAPER exit orders are permitted only
        during 09:15–15:30 IST on trading days.
        """
        if not trading_config.PAPER_TRADE:
            return {
                "status": "DISABLED",
                "reason": "PAPER_MODE_NOT_ENABLED",
            }

        dependencies = dependencies or {}
        stock_repo = dependencies.get("stock_repo") or StockRepository()
        trade_repo = dependencies.get("trade_repo") or TradeRepository()
        order_repo = dependencies.get("order_repo") or OrderRepository()
        settings_repo = dependencies.get("settings_repo") or SettingsRepository()
        trade_history_repo = (
            dependencies.get("trade_history_repo")
            or TradeHistoryRepository()
        )
        status_provider = (
            dependencies.get("status_provider")
            or TradeScheduler._paper_exit_fill_status
        )

        try:
            trade_finalizer = TradeFinalizer(
                trade_repo=trade_repo,
                trade_history_repo=trade_history_repo,
            )

            reconciler = OrderReconciler(
                order_repo=order_repo,
                trade_repo=trade_repo,
                status_provider=status_provider,
                settings_repo=settings_repo,
                trade_finalizer=trade_finalizer,
            )

            # ----------------------------------------------------------
            # Step 1: Recover pending PAPER exits first.
            # This must remain before the market-hours check.
            # ----------------------------------------------------------
            recovery = (
                TradeScheduler._reconcile_pending_paper_exit_orders(
                    order_repo,
                    trade_repo,
                    reconciler,
                )
            )

            existing_orders = recovery["orders"]

            existing_order_ids = {
                order.get("id")
                for order in existing_orders
            }

            trades_with_existing_orders = recovery[
                "trades_with_existing_orders"
            ]

            # ----------------------------------------------------------
            # Step 2: Block quote monitoring and new exits outside
            # market hours. Recovery above has already been attempted.
            # ----------------------------------------------------------
            now = current_market_time()

            if not is_market_open(now):
                errors = (
                    len(recovery["failed"])
                    + len(recovery["manual_review"])
                )

                summary = {
                    "status": "PARTIAL" if errors else "COMPLETED",
                    "monitored": 0,
                    "existing_orders": len(existing_orders),
                    "existing_fills": recovery["reconciled"],
                    "exit_orders_created": 0,
                    "new_paper_fills": 0,
                    "manual_review_orders": recovery["manual_review"],
                    "reconciliation_failures": recovery["failed"],
                    "new_exit_orders_blocked": recovery[
                        "block_new_exit_orders"
                    ],
                    "quote_monitoring_deferred": True,
                    "market_open": False,
                    "errors": errors,
                    "message": (
                        "Market closed. Pending PAPER exit orders were "
                        "checked for recovery. Quote monitoring and new "
                        "exit orders are deferred until 09:15–15:30 IST "
                        "on a trading day."
                    ),
                }

                logger.info(
                    "PAPER recovery completed outside market hours: %s",
                    summary,
                )

                return summary

            # ----------------------------------------------------------
            # Step 3: Market is open. Fetch open trades and monitor quotes.
            # ----------------------------------------------------------
            open_trades = trade_repo.fetch_open_trades()

            if not open_trades:
                errors = (
                    len(recovery["failed"])
                    + len(recovery["manual_review"])
                )

                summary = {
                    "status": "PARTIAL" if errors else "COMPLETED",
                    "monitored": 0,
                    "existing_orders": len(existing_orders),
                    "existing_fills": recovery["reconciled"],
                    "exit_orders_created": 0,
                    "new_paper_fills": 0,
                    "manual_review_orders": recovery["manual_review"],
                    "reconciliation_failures": recovery["failed"],
                    "new_exit_orders_blocked": recovery[
                        "block_new_exit_orders"
                    ],
                    "quote_monitoring_deferred": False,
                    "market_open": True,
                    "errors": errors,
                    "message": "No open trades to monitor.",
                }

                logger.info(
                    "PAPER monitoring completed: %s",
                    summary,
                )

                return summary

            market_data_provider = (
                dependencies.get("market_data_provider")
                or NSEQuoteProvider()
            )

            trailing_manager = TrailingStopManager(
                trade_repo
            )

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

            # ----------------------------------------------------------
            # Step 4: Validate and collect monitored prices.
            # ----------------------------------------------------------
            prices = {}

            for result in monitored_results:
                if not isinstance(result, dict):
                    continue

                if result.get("status") == "ERROR":
                    continue

                trade_id = result.get("trade_id")
                ltp = result.get("ltp")

                if trade_id is None or ltp is None:
                    continue

                try:
                    normalized_trade_id = int(trade_id)
                    price = float(ltp)
                except (TypeError, ValueError, OverflowError):
                    logger.warning(
                        "Ignoring invalid PAPER monitoring result: %s",
                        result,
                    )
                    continue

                if math.isfinite(price) and price > 0:
                    prices[normalized_trade_id] = price

            # ----------------------------------------------------------
            # Step 5: Execute new PAPER exit orders.
            # ----------------------------------------------------------
            created_orders = 0

            if recovery["block_new_exit_orders"]:
                logger.error(
                    "PAPER exit order creation blocked: a pending PAPER "
                    "EXIT order has no verifiable trade relationship."
                )

            results_for_exit = (
                []
                if recovery["block_new_exit_orders"]
                else monitored_results
            )

            for result in results_for_exit:
                if not isinstance(result, dict):
                    continue

                if result.get("status") == "ERROR":
                    continue

                if result.get("trade_id") is None:
                    continue

                try:
                    trade_id = int(result["trade_id"])
                except (TypeError, ValueError, OverflowError):
                    continue

                if trade_id not in prices:
                    continue

                # Never create a second exit while an existing exit order
                # for the same trade is awaiting reconciliation.
                if trade_id in trades_with_existing_orders:
                    continue

                partial_booking = result.get("partial_booking")
                exit_signal = result.get("exit_signal")

                try:
                    if partial_booking:
                        quantity = int(
                            partial_booking["quantity"]
                        )

                        if quantity <= 0:
                            continue

                        order_result = (
                            exit_executor.execute_partial_exit(
                                trade_id=trade_id,
                                qty=quantity,
                                reason=partial_booking.get(
                                    "reason",
                                    "PARTIAL_BOOK",
                                ),
                                paper_fill_price=prices[trade_id],
                                action_type=partial_booking.get("action"),
                            )
                        )

                        if (
                            isinstance(order_result, dict)
                            and order_result.get("success")
                        ):
                            created_orders += 1
                            attach = getattr(
                                trade_repo,
                                "attach_adverse_reduction_order",
                                None,
                            )
                            if partial_booking.get("action") == "ADVERSE_REDUCTION" and callable(attach):
                                attach(trade_id, order_result["order_id"])
                            elif partial_booking.get("action") == "PROFIT_BOOKING":
                                attach_profit = getattr(trade_repo, "attach_profit_milestone_order", None)
                                if callable(attach_profit):
                                    attach_profit(trade_id, 50, order_result["order_id"], quantity)
                        elif partial_booking.get("action") == "PROFIT_BOOKING":
                            release_profit = getattr(trade_repo, "release_profit_milestone", None)
                            if callable(release_profit):
                                release_profit(trade_id, 50)

                    elif (
                        exit_signal
                        in TradeScheduler.FULL_EXIT_SIGNALS
                    ):
                        order_result = (
                            exit_executor.execute_full_exit(
                                trade_id=trade_id,
                                reason=exit_signal,
                                paper_fill_price=prices[trade_id],
                            )
                        )

                        if (
                            isinstance(order_result, dict)
                            and order_result.get("success")
                        ):
                            created_orders += 1

                except Exception:
                    if partial_booking and partial_booking.get("action") == "ADVERSE_REDUCTION":
                        release = getattr(trade_repo, "release_adverse_reduction", None)
                        if callable(release):
                            release(trade_id)
                    elif partial_booking and partial_booking.get("action") == "PROFIT_BOOKING":
                        release_profit = getattr(trade_repo, "release_profit_milestone", None)
                        if callable(release_profit):
                            release_profit(trade_id, 50)
                    logger.exception(
                        "PAPER exit execution failed for trade %s",
                        trade_id,
                    )

            # ----------------------------------------------------------
            # Step 6: Reconcile newly created PAPER exit orders.
            # ----------------------------------------------------------
            pending_after_creation = (
                order_repo.fetch_pending_paper_reconciliation()
            )

            new_orders = [
                order
                for order in pending_after_creation
                if (
                    str(order.get("leg_type") or "").strip().upper()
                    in TradeScheduler.PAPER_EXIT_LEG_TYPES
                    and order.get("id") not in existing_order_ids
                )
            ]

            new_fills = 0
            new_failures = []

            for order in new_orders:
                try:
                    reconciler.reconcile_order(order)
                    new_fills += 1

                except Exception as exc:
                    logger.exception(
                        "New PAPER fill reconciliation failed for order %s",
                        order.get("id"),
                    )

                    new_failures.append({
                        "order_id": order.get("id"),
                        "trade_id": order.get("trade_id"),
                        "reason": str(exc),
                    })

            # ----------------------------------------------------------
            # Step 7: Build final monitoring summary.
            # ----------------------------------------------------------
            failures = (
                recovery["failed"] + new_failures
            )

            monitoring_errors = sum(
                1
                for result in monitored_results
                if (
                    isinstance(result, dict)
                    and result.get("status") == "ERROR"
                )
            )

            errors = (
                monitoring_errors
                + len(failures)
                + len(recovery["manual_review"])
            )

            summary = {
                "status": "PARTIAL" if errors else "COMPLETED",
                "monitored": len(monitored_results),
                "existing_orders": len(existing_orders),
                "existing_fills": recovery["reconciled"],
                "exit_orders_created": created_orders,
                "new_paper_fills": new_fills,
                "manual_review_orders": recovery["manual_review"],
                "reconciliation_failures": failures,
                "new_exit_orders_blocked": recovery[
                    "block_new_exit_orders"
                ],
                "quote_monitoring_deferred": False,
                "market_open": True,
                "errors": errors,
            }

            logger.info(
                "PAPER monitoring completed: %s",
                summary,
            )

            return summary

        finally:
            try:
                settings_repo.connection.close()
            except Exception:
                logger.exception(
                    "Settings repository cleanup failed"
                )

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

    # ------------------------------------------------------------------
    # LIVE broker reconciliation
    # ------------------------------------------------------------------

    @staticmethod
    def _run_order_reconciliation():
        """
        Reconcile LIVE broker orders only.

        PAPER monitoring must never connect to Angel One.
        """
        if (
            trading_config.PAPER_TRADE
            or not trading_config.LIVE_TRADING_ENABLED
        ):
            return {
                "status": "DISABLED",
                "reason": "LIVE_TRADING_NOT_ENABLED",
            }

        angel_client = AngelOneClient()

        order_repo = OrderRepository()
        trade_repo = TradeRepository()
        settings_repo = SettingsRepository()
        trade_history_repo = TradeHistoryRepository()

        try:
            trade_finalizer = TradeFinalizer(
                trade_repo=trade_repo,
                trade_history_repo=trade_history_repo,
            )

            angel_client.login()

            if not angel_client.is_connected():
                raise RuntimeError(
                    "Angel One connection failed for LIVE reconciliation."
                )

            status_provider = AngelOrderStatusProvider(
                angel_client
            )

            reconciler = OrderReconciler(
                order_repo=order_repo,
                trade_repo=trade_repo,
                status_provider=status_provider,
                settings_repo=settings_repo,
                trade_finalizer=trade_finalizer,
            )

            pending_orders = (
                order_repo.fetch_pending_reconciliation()
            )

            reconciled = 0
            errors = 0

            for order in pending_orders:
                try:
                    reconciler.reconcile_order(order)
                    reconciled += 1

                except Exception:
                    errors += 1

                    logger.exception(
                        "LIVE order reconciliation failed for order %s",
                        order.get("id"),
                    )

            return {
                "status": "COMPLETED" if errors == 0 else "PARTIAL",
                "pending_orders": len(pending_orders),
                "reconciled": reconciled,
                "errors": errors,
            }

        finally:
            try:
                angel_client.logout()
            except Exception:
                logger.exception(
                    "Angel One logout failed"
                )

            try:
                settings_repo.connection.close()
            except Exception:
                logger.exception(
                    "Settings repository cleanup failed"
                )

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

    # ------------------------------------------------------------------
    # Scheduled job handlers
    # ------------------------------------------------------------------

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
            repository = getattr(
                runner,
                attribute,
                None,
            )

            if repository is None or id(repository) in closed:
                continue

            closed.add(id(repository))

            close = getattr(
                repository,
                "close",
                None,
            )

            if callable(close):
                close()

    @classmethod
    def _run_decision(cls):
        runner = None

        try:
            runner = DecisionRunner()
            runner.run()

            return {
                "status": "COMPLETED",
            }

        finally:
            cls._close_runner(runner)

    @staticmethod
    def _run_morning_confirmation(now):
        confirmation = MorningConfirmation()

        try:
            return confirmation.run(now=now)

        finally:
            repository = confirmation.trade_repo

            close = getattr(
                repository,
                "close",
                None,
            )

            if callable(close):
                close()

    @staticmethod
    def _run_eod_reports(report_date):
        """
        Generate the completed-trade PDF from archived trade history.

        This method does not archive or modify trades.
        """
        trade_history_repo = TradeHistoryRepository()

        try:
            date_string = report_date.isoformat()

            trades = trade_history_repo.fetch_by_date_range(
                date_string,
                date_string,
            )

            if not trades:
                logger.info(
                    "No archived trades available for EOD report: %s",
                    date_string,
                )

                return {
                    "status": "NO_TRADES",
                    "report_date": date_string,
                    "trade_count": 0,
                }

            from reports.trade_report_generator import (
                TradeReportGenerator,
            )

            report_path = TradeReportGenerator().generate(
                trades=trades,
                report_date=date_string,
            )

            if not report_path:
                raise RuntimeError(
                    "Trade history PDF generation returned no file."
                )

            logger.info(
                "EOD trade history PDF generated: %s",
                report_path,
            )

            return {
                "status": "COMPLETED",
                "report_date": date_string,
                "trade_count": len(trades),
                "report_path": report_path,
            }

        finally:
            trade_history_repo.close()

    # ------------------------------------------------------------------
    # Scheduler job selection
    # ------------------------------------------------------------------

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
            scan_completed = (
                self._completed["daily_scan"] == today
            )

        if (
            scan_completed
            and self.DECISION_START
            <= current_time
            <= self.DECISION_END
        ):
            self._launch(
                "decision",
                today,
                self._run_decision,
            )

        # Morning confirmation retry window.
        for hour, minute in MORNING_CONFIRM_TIMES:
            job_name = (
                f"morning_confirmation_{hour:02d}_{minute:02d}"
            )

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
                        self._run_morning_confirmation(
                            scheduled_time
                        )
                    ),
                )

        # LIVE broker reconciliation only.
        if (
            self.MARKET_START
            <= current_time
            <= self.MARKET_END
            and not trading_config.PAPER_TRADE
            and trading_config.LIVE_TRADING_ENABLED
        ):
            reconciliation_slot = int(
                now.timestamp() // 30
            )

            self._launch(
                "order_reconciliation",
                f"{today}:{reconciliation_slot}",
                self._run_order_reconciliation,
            )

        # End-of-day completed trade history report.
        if (
            self.EOD_REPORT_START
            <= current_time
            <= self.EOD_REPORT_END
        ):
            self._launch(
                "eod_reports",
                today,
                lambda: self._run_eod_reports(now.date()),
            )

    # ------------------------------------------------------------------
    # PAPER monitoring schedule
    # ------------------------------------------------------------------

    def _process_paper_monitoring(self, now):
        if not trading_config.PAPER_TRADE:
            return

        if not is_trading_day(now):
            return

        # Use the shared market-hours rule rather than maintaining
        # a separate time comparison here.
        if not is_market_open(now):
            return

        today = now.date().isoformat()

        monitoring_slot = int(
            now.timestamp()
            // self.MONITOR_INTERVAL_SECONDS
        )

        self._launch(
            "paper_trade_monitoring",
            f"{today}:{monitoring_slot}",
            self._run_paper_trade_monitoring,
        )

    # ------------------------------------------------------------------
    # Main scheduler loop
    # ------------------------------------------------------------------

    def _loop(self):
        logger.info("Trade scheduler loop started")

        while not self._stop_event.is_set():
            try:
                now = current_market_time()

                self._process(now)
                self._process_paper_monitoring(now)

            except Exception:
                logger.exception(
                    "Trade scheduler loop error"
                )

            self._stop_event.wait(1)

        logger.info("Trade scheduler loop stopped")
