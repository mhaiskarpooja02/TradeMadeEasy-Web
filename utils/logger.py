
import logging
from datetime import datetime
from pathlib import Path

from config.paths import LOG_DIR, LOG_FILE


_LOG_FORMAT = "%(asctime)s | %(levelname)s | %(name)s | %(message)s"
_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

_CONFIGURED_ATTRIBUTE = "_trade_made_easy_configured"


# ---------------------------------------------------------
# MODULES ROUTED TO THE COMMON MONITOR LOG
# ---------------------------------------------------------

MONITOR_LOG_PREFIXES = (
    "core.",
    "providers.",
    "web.monitor_control",
    "web.scan_control",
    "services.se_history_service",
    "repositories.order_repository",
    "repositories.trade_history_repository",
    "repositories.trade_repository",
    "repositories.swing_plan_repository",
    "repositories.watchlist_repository",
    "repositories.stock_repository",
    "repositories.active_trade_repository",
    "repositories.workflow_run_repository",
)


# ---------------------------------------------------------
# MONITOR LOG FILTER
# ---------------------------------------------------------

class MonitorLogFilter(logging.Filter):
    """Allow trading and monitoring records into Monitor_log.log."""

    def filter(self, record):
        return record.name.startswith(MONITOR_LOG_PREFIXES)


# ---------------------------------------------------------
# GENERAL APPLICATION LOG FILTER
# ---------------------------------------------------------

class GeneralLogFilter(logging.Filter):
    """Exclude trading and monitoring records from general logs."""

    def filter(self, record):
        return not record.name.startswith(MONITOR_LOG_PREFIXES)


# ---------------------------------------------------------
# DAILY DIRECTORY FILE HANDLER
# ---------------------------------------------------------

class DailyDirectoryFileHandler(logging.Handler):
    """
    Write logs into a date-specific directory.

    Automatically switches files when the calendar date changes.
    """

    terminator = "\n"

    def __init__(self, filename: str, level=logging.INFO):
        super().__init__(level)

        self.filename = filename
        self.current_date = None
        self.stream = None

    def _open_daily_file(self):
        today = datetime.now().strftime("%Y-%m-%d")

        if self.current_date == today and self.stream is not None:
            return

        if self.stream is not None:
            self.stream.flush()
            self.stream.close()
            self.stream = None

        daily_directory = LOG_DIR / today
        daily_directory.mkdir(parents=True, exist_ok=True)

        file_path = daily_directory / self.filename

        self.stream = open(
            file_path,
            mode="a",
            encoding="utf-8",
        )

        self.current_date = today

    def emit(self, record):
        self.acquire()

        try:
            self._open_daily_file()

            message = self.format(record)

            self.stream.write(message + self.terminator)
            self.stream.flush()

        except Exception:
            self.handleError(record)

        finally:
            self.release()

    def close(self):
        self.acquire()

        try:
            if self.stream is not None:
                self.stream.flush()
                self.stream.close()
                self.stream = None

        finally:
            self.release()
            super().close()


# ---------------------------------------------------------
# CENTRAL LOGGING CONFIGURATION
# ---------------------------------------------------------

def configure_logging():
    """
    Configure application-wide logging.

    General application records:
        logs/YYYY-MM-DD/trade_made_easy.log

    Trading and monitoring records:
        logs/YYYY-MM-DD/Monitor_log.log

    Console:
        All application records.
    """

    root_logger = logging.getLogger()

    if getattr(root_logger, _CONFIGURED_ATTRIBUTE, False):
        return

    LOG_DIR.mkdir(parents=True, exist_ok=True)

    formatter = logging.Formatter(
        _LOG_FORMAT,
        datefmt=_DATE_FORMAT,
    )

    # -----------------------------------------------------
    # GENERAL APPLICATION FILE
    # -----------------------------------------------------

    general_handler = DailyDirectoryFileHandler(
        filename=LOG_FILE.name,
        level=logging.INFO,
    )

    general_handler.setFormatter(formatter)
    general_handler.addFilter(GeneralLogFilter())

    # -----------------------------------------------------
    # COMMON TRADING AND MONITOR FILE
    # -----------------------------------------------------

    monitor_handler = DailyDirectoryFileHandler(
        filename="Monitor_log.log",
        level=logging.INFO,
    )

    monitor_handler.setFormatter(formatter)
    monitor_handler.addFilter(MonitorLogFilter())

    # -----------------------------------------------------
    # CONSOLE HANDLER
    # -----------------------------------------------------

    console_handler = logging.StreamHandler()
    console_handler.setLevel(logging.INFO)
    console_handler.setFormatter(formatter)

    # -----------------------------------------------------
    # ROOT LOGGER
    # -----------------------------------------------------

    root_logger.setLevel(logging.INFO)

    root_logger.addHandler(general_handler)
    root_logger.addHandler(monitor_handler)
    root_logger.addHandler(console_handler)

    # Suppress repetitive HTTP transport INFO messages.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpx2").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    setattr(root_logger, _CONFIGURED_ATTRIBUTE, True)


# ---------------------------------------------------------
# NAMED LOGGER ACCESS
# ---------------------------------------------------------

def get_logger(name: str) -> logging.Logger:
    """Return a named application logger."""

    configure_logging()

    return logging.getLogger(name)
