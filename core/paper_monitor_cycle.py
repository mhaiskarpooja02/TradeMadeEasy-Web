import logging
import threading
from functools import wraps

import config.trading_config as trading_config


logger = logging.getLogger(__name__)

# The manual cycle invokes the scheduler's decorated exit helper reentrantly.
PAPER_MONITOR_CYCLE_LOCK = threading.RLock()


def serialized_paper_monitor_cycle(function):
    @wraps(function)
    def wrapper(*args, **kwargs):
        with PAPER_MONITOR_CYCLE_LOCK:
            return function(*args, **kwargs)

    return wrapper


class PaperMonitorCycle:
    def __init__(self, exit_cycle, ready_monitor_factory):
        self.exit_cycle = exit_cycle
        self.ready_monitor_factory = ready_monitor_factory

    def run(self):
        if not trading_config.PAPER_TRADE:
            return {
                "status": "DISABLED",
                "reason": "PAPER_MODE_NOT_ENABLED",
            }

        if not PAPER_MONITOR_CYCLE_LOCK.acquire(blocking=False):
            return {
                "status": "BUSY",
                "reason": "Another PAPER monitoring cycle is running.",
            }

        try:
            try:
                exit_result = self.exit_cycle()
            except Exception as exc:
                logger.exception("OPEN/PARTIAL PAPER monitor cycle failed.")
                exit_result = {
                    "status": "ERROR",
                    "reason": str(exc),
                }

            ready_monitor = None
            try:
                ready_monitor = self.ready_monitor_factory()
                ready_result = ready_monitor.run_cycle()
            except Exception as exc:
                logger.exception("READY PAPER monitor cycle failed.")
                ready_result = {
                    "status": "ERROR",
                    "reason": str(exc),
                }
            finally:
                close = getattr(ready_monitor, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:
                        logger.exception(
                            "READY monitor repository cleanup failed."
                        )

            if (
                exit_result.get("status") == "DISABLED"
                or ready_result.get("status") == "DISABLED"
            ):
                return {
                    "status": "DISABLED",
                    "reason": "PAPER_MODE_NOT_ENABLED",
                    "exit_monitor": exit_result,
                    "ready_monitor": ready_result,
                }

            exit_ok = exit_result.get("status") == "COMPLETED"
            ready_ok = ready_result.get("status") == "COMPLETED"
            return {
                "status": (
                    "COMPLETED" if exit_ok and ready_ok else "PARTIAL"
                ),
                "exit_monitor": exit_result,
                "ready_monitor": ready_result,
            }
        finally:
            PAPER_MONITOR_CYCLE_LOCK.release()
