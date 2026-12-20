import logging
import threading
import time
from datetime import time as clock_time, timedelta

from config.trading_config import MORNING_CONFIRM_TIMES
from core.daily_scanner import DailyScanner
from core.decision_runner import DecisionRunner
from core.morning_confirmation import MorningConfirmation
from utils.trading_time import current_market_time, is_trading_day
import config.trading_config as trading_config

from core.order_reconciler import OrderReconciler
from providers.angel_client import AngelOneClient
from providers.angel_order_status_provider import AngelOrderStatusProvider
from repositories.order_repository import OrderRepository
from repositories.trade_repository import TradeRepository
from repositories.settings_repository import SettingsRepository
from repositories.trade_history_repository import TradeHistoryRepository

logger = logging.getLogger(__name__)


class TradeScheduler:

    SCAN_START = clock_time(7, 0)
    SCAN_END = clock_time(8, 51)

    DECISION_START = clock_time(9, 15)
    DECISION_END = clock_time(10, 7)

    RETRY_DELAY_SECONDS = 60
    CONFIRMATION_RETRY_WINDOW_MINUTES = 5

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

            # NOT_SCHEDULED is not a successful confirmation.
            if (
                name.startswith("morning_confirmation_")
                and isinstance(result, dict)
                and str(result.get("status", "")).upper() == "NOT_SCHEDULED"
            ):
                with self._lock:
                    self._last_results[name] = result
                    self._last_errors[name] = "Confirmation returned NOT_SCHEDULED"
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
        # Never connect to the broker while paper mode is enabled.
        if (
            trading_config.PAPER_TRADE
            or not trading_config.LIVE_TRADING_ENABLED
        ):
            return {"status": "DISABLED", "reason": "PAPER_MODE"}

        order_repo = OrderRepository()
        trade_repo = TradeRepository()
        settings_repo = SettingsRepository()
        angel_client = AngelOneClient()
        trade_history_repo = TradeHistoryRepository()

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
                trade_history_repo=trade_history_repo,
            )

            return reconciler.reconcile_pending()

        finally:
            settings_repo.connection.close()

            try:
                angel_client.logout()
            except Exception:
                logger.exception("Angel One logout failed after reconciliation")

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

        # Decision processing starts only after today's scan succeeds.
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

        # Morning confirmation: retry within each slot's five-minute window.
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

        # Broker order reconciliation every 30 seconds.
        # Disabled in PAPER mode and whenever live trading is disabled.
        if (
            clock_time(9, 15) <= current_time <= clock_time(15, 30)
            and not trading_config.PAPER_TRADE
            and trading_config.LIVE_TRADING_ENABLED
        ):
            reconciliation_slot = int(now.timestamp() // 30)

            self._launch(
                "order_reconciliation",
                f"{today}:{reconciliation_slot}",
                self._run_order_reconciliation,
            )

    def _loop(self):
        logger.info("Trade scheduler loop started")

        while not self._stop_event.is_set():
            try:
                now = current_market_time()
                self._process(now)

            except Exception:
                logger.exception("Trade scheduler loop error")

            self._stop_event.wait(1)

        logger.info("Trade scheduler loop stopped")