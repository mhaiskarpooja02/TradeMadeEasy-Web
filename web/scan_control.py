
import logging
import threading
from copy import deepcopy
from datetime import datetime

from core.daily_scanner import DailyScanner


logger = logging.getLogger(__name__)


class WebScanController:

    def __init__(self):
        self._lock = threading.Lock()
        self._thread = None
        self._data = self._initial_state()

    @staticmethod
    def _initial_state():
        return {
            "status": "IDLE",
            "processed": 0,
            "total": 0,
            "eligible_symbols": 0,
            "scanned": 0,
            "skipped": 0,
            "failed": 0,
            "excluded_watchlist": 0,
            "excluded_active_trade": 0,
            "insufficient_data": 0,
            "no_signal": 0,
            "results": [],
            "failed_symbols": [],
            "message": "No scan has been started.",
            "started_at": None,
            "completed_at": None,
        }

    def start(self):
        logger.info("WEB SCAN | Start request received")

        with self._lock:

            if self._data["status"] == "RUNNING":
                logger.warning(
                    "WEB SCAN | Request rejected | "
                    "A scan is already running"
                )

                return {
                    **deepcopy(self._data),
                    "message": "A scan is already running.",
                }

            self._data = self._initial_state()
            self._data["status"] = "RUNNING"
            self._data["message"] = "Initial scan started."
            self._data["started_at"] = datetime.now().isoformat(
                timespec="seconds"
            )

            self._thread = threading.Thread(
                target=self._run_scan,
                daemon=True,
                name="web-initial-scan",
            )

            try:
                self._thread.start()

                logger.info(
                    "WEB SCAN | Background thread started | "
                    "Thread: %s",
                    self._thread.name,
                )

            except Exception as exc:
                self._data["status"] = "FAILED"
                self._data["message"] = str(exc)
                self._data["completed_at"] = datetime.now().isoformat(
                    timespec="seconds"
                )

                logger.exception(
                    "WEB SCAN | Failed to start background thread"
                )

            return deepcopy(self._data)

    def _update_progress(self, progress):
        with self._lock:
            if self._data["status"] != "RUNNING":
                return

            self._data.update(progress)

    def _run_scan(self):

        logger.info(
            "WEB SCAN | Thread execution entered | "
            "Thread: %s",
            threading.current_thread().name,
        )

        try:
            logger.info(
                "WEB SCAN | Initializing DailyScanner"
            )

            scanner = DailyScanner()

            logger.info(
                "WEB SCAN | DailyScanner initialized | "
                "Calling DailyScanner.run()"
            )

            summary = scanner.run(
                progress_callback=self._update_progress
            )

            logger.info(
                "WEB SCAN | DailyScanner.run() returned | "
                "Status: %s | Total: %s | Eligible: %s | "
                "Scanned: %s | Failed: %s",
                summary.get("status"),
                summary.get("total_symbols"),
                summary.get("eligible_symbols"),
                summary.get("scanned"),
                summary.get("failed"),
            )

            with self._lock:
                self._data.update(summary)

                if summary.get("failed", 0) > 0:
                    self._data["status"] = "PARTIAL"
                    self._data["message"] = (
                        "Scan finished with some symbol failures."
                    )
                else:
                    self._data["status"] = "COMPLETED"
                    self._data["message"] = (
                        "Initial scan completed."
                    )

                self._data["completed_at"] = datetime.now().isoformat(
                    timespec="seconds"
                )

                logger.info(
                    "WEB SCAN | Completed | "
                    "Status: %s",
                    self._data["status"],
                )

        except Exception as exc:

            logger.exception(
                "WEB SCAN | Execution failed | "
                "Error: %s",
                exc,
            )

            with self._lock:
                self._data["status"] = "FAILED"
                self._data["message"] = str(exc)
                self._data["completed_at"] = datetime.now().isoformat(
                    timespec="seconds"
                )

    def status(self):
        with self._lock:
            return deepcopy(self._data)


scan_controller = WebScanController()
