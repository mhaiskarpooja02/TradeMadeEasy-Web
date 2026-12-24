
import logging
from logging.handlers import RotatingFileHandler

from config.paths import LOG_DIR, LOG_FILE


_LOG_FORMAT = (
    "%(asctime)s | %(levelname)s | %(name)s | %(message)s"
)
_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

_CONFIGURED_ATTRIBUTE = "_trade_made_easy_configured"


def configure_logging():
    """Configure application-wide console and rotating file logging."""
    root_logger = logging.getLogger()

    if getattr(root_logger, _CONFIGURED_ATTRIBUTE, False):
        return

    LOG_DIR.mkdir(parents=True, exist_ok=True)

    formatter = logging.Formatter(
        _LOG_FORMAT,
        datefmt=_DATE_FORMAT,
    )

    file_handler = RotatingFileHandler(
        LOG_FILE,
        maxBytes=5 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)

    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)

    root_logger.setLevel(logging.INFO)
    
    root_logger.addHandler(file_handler)
    root_logger.addHandler(console_handler)
    # Suppress repetitive HTTP transport INFO logs.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpx2").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    setattr(root_logger, _CONFIGURED_ATTRIBUTE, True)


def get_logger(name: str) -> logging.Logger:
    """Return a named application logger."""
    configure_logging()
    return logging.getLogger(name)
