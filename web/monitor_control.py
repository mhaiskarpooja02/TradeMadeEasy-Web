import logging
import threading
from datetime import datetime, timedelta

import config.trading_config as trading_config

from core.paper_monitor_cycle import PaperMonitorCycle
from core.ready_trade_monitor import ReadyTradeMonitor
from core.trade_scheduler import TradeScheduler
from providers.nse_quote_provider import NSEQuoteProvider
from repositories.order_repository import OrderRepository
from repositories.settings_repository import SettingsRepository
from repositories.stock_repository import StockRepository
from repositories.swing_plan_repository import SwingPlanRepository
from repositories.trade_history_repository import TradeHistoryRepository
from repositories.trade_repository import TradeRepository


logger = logging.getLogger(__name__)


def _build_ready_monitor():
    repositories = []
    try:
        trade_repo = TradeRepository()
        repositories.append(trade_repo)
        swing_plan_repo = SwingPlanRepository()
        repositories.append(swing_plan_repo)
        stock_repo = StockRepository()
        repositories.append(stock_repo)
        order_repo = OrderRepository()
        repositories.append(order_repo)
        settings_repo = SettingsRepository()
        repositories.append(settings_repo)
        trade_history_repo = TradeHistoryRepository()
        repositories.append(trade_history_repo)

        return ReadyTradeMonitor(
            trade_repo=trade_repo,
            swing_plan_repo=swing_plan_repo,
            stock_repo=stock_repo,
            order_repo=order_repo,
            settings_repo=settings_repo,
            trade_history_repo=trade_history_repo,
            quote_provider=NSEQuoteProvider(),
        )
    except Exception:
        for repository in reversed(repositories):
            close = getattr(repository, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    logger.exception(
                        "Repository cleanup failed during monitor setup."
                    )
                continue
            connection = getattr(repository, "connection", None)
            if connection is not None:
                try:
                    connection.close()
                except Exception:
                    logger.exception(
                        "Repository cleanup failed during monitor setup."
                    )
        raise


class WebTradeMonitorController:
    MONITOR_INTERVAL_SECONDS = 30

    def __init__(self, cycle_runner):
        self._cycle_runner = cycle_runner
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread = None
        self._state = "STOPPED"
        self._last_cycle_started_at = None
        self._last_cycle_finished_at = None
        self._next_cycle_at = None
        self._last_result = None
        self._last_error = None

    def start(self):
        if not trading_config.PAPER_TRADE:
            return {
                **self.status(),
                "message": "PAPER trading is disabled; monitor was not started.",
            }

        with self._lock:
            if self._state in {"STARTING", "RUNNING", "STOPPING"}:
                return self.status()

            self._stop_event.clear()
            self._state = "RUNNING"
            self._last_error = None
            self._thread = threading.Thread(
                target=self._run,
                name="WebPaperTradeMonitor",
                daemon=True,
            )
            try:
                self._thread.start()
            except Exception as exc:
                self._state = "ERROR"
                self._last_error = str(exc)
                logger.exception("Could not start PAPER trade monitor.")
            return self.status()

    def stop(self):
        with self._lock:
            if self._state in {"RUNNING", "STARTING"}:
                self._state = "STOPPING"
                self._stop_event.set()
            return self.status()

    def status(self):
        with self._lock:
            return {
                "state": self._state,
                "paper_only": True,
                "interval_seconds": self.MONITOR_INTERVAL_SECONDS,
                "last_cycle_started_at": self._last_cycle_started_at,
                "last_cycle_finished_at": self._last_cycle_finished_at,
                "next_cycle_at": self._next_cycle_at,
                "last_result": self._last_result,
                "error": self._last_error,
            }

    def _run(self):
        try:
            while not self._stop_event.is_set():
                if not trading_config.PAPER_TRADE:
                    with self._lock:
                        self._last_error = (
                            "PAPER trading was disabled; monitor stopped."
                        )
                    break

                started_at = datetime.now().astimezone()
                with self._lock:
                    self._last_cycle_started_at = started_at.isoformat(
                        timespec="seconds"
                    )
                    self._next_cycle_at = None

                try:
                    result = self._cycle_runner()
                    if not isinstance(result, dict):
                        raise RuntimeError(
                            "PAPER monitor cycle returned an invalid result."
                        )
                    cycle_error = None
                except Exception as exc:
                    logger.exception("PAPER monitor cycle failed.")
                    result = {"status": "ERROR", "reason": str(exc)}
                    cycle_error = str(exc)

                finished_at = datetime.now().astimezone()
                with self._lock:
                    self._last_cycle_finished_at = finished_at.isoformat(
                        timespec="seconds"
                    )
                    self._last_result = result
                    self._last_error = cycle_error or result.get("reason")

                    if result.get("status") == "DISABLED":
                        self._stop_event.set()

                    if self._stop_event.is_set():
                        self._state = "STOPPED"
                        self._next_cycle_at = None
                        break

                    self._next_cycle_at = (
                        finished_at
                        + timedelta(seconds=self.MONITOR_INTERVAL_SECONDS)
                    ).isoformat(timespec="seconds")

                if self._stop_event.wait(self.MONITOR_INTERVAL_SECONDS):
                    break
        finally:
            with self._lock:
                self._state = "STOPPED"
                self._next_cycle_at = None


def _run_monitor_cycle():
    cycle = PaperMonitorCycle(
        exit_cycle=TradeScheduler._run_paper_trade_monitoring,
        ready_monitor_factory=_build_ready_monitor,
    )
    return cycle.run()


monitor_controller = WebTradeMonitorController(_run_monitor_cycle)
