
import threading
from datetime import datetime

from core.trade_scheduler import TradeScheduler


class WebSchedulerController:

    def __init__(self):
        self._lock = threading.Lock()
        self._scheduler = None
        self._state = "STOPPED"
        self._started_at = None
        self._error = None
        self._has_started = False

    def start(self):
        with self._lock:
            if self._state == "RUNNING":
                return self.status()

            if self._has_started:
                return {
                    **self.status(),
                    "message": (
                        "Restart the web server before starting "
                        "the scheduler again."
                    ),
                }

            try:
                self._scheduler = TradeScheduler()
                self._scheduler.start()

                self._state = "RUNNING"
                self._started_at = datetime.now().isoformat(
                    timespec="seconds"
                )
                self._has_started = True
                self._error = None

            except Exception as exc:
                self._state = "ERROR"
                self._error = str(exc)

            return self.status()

    def stop(self):
        with self._lock:
            if self._scheduler is not None:
                try:
                    self._scheduler.stop()

                except Exception as exc:
                    self._state = "ERROR"
                    self._error = str(exc)
                    return self.status()

            self._state = "STOPPED"
            return self.status()

    def status(self):
        return {
            "state": self._state,
            "started_at": self._started_at,
            "trading_execution_enabled": False,
            "trigger_engine_enabled": False,
            "trade_monitor_enabled": False,
            "broker_reconciliation_enabled": False,
            "blocked_jobs": [],
            "error": self._error,
        }


scheduler_controller = WebSchedulerController()
