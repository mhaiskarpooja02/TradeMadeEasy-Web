from __future__ import annotations

"""
TradeMadeEasy_Web - safe empty-module builder

Purpose
-------
Create the agreed application directories and create missing empty Python
module files. This is a structure-only operation: it does not implement
business logic.

Safety guarantees
-----------------
- Creates a file only when that exact file does not already exist.
- Never overwrites, truncates, deletes, renames, or moves existing files.
- Preserves core/trade_status.py and core/confidence_scorer.py.
- Preserves scheduler.py as the existing skeleton.
- Preserves all existing HTML, CSS, JavaScript, and other web assets.
- Does not access, open, migrate, or modify SQLite database files.
- Creates package __init__.py files only when missing.
- Writes an execution log to logs/builder.log.

Run from Windows CMD
-------------------
    cd /d C:\\Project\\TradeMadeEasy_Web
    python build_trade_made_easy.py
"""

import logging
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent
LOG_DIR = ROOT / "logs"
LOG_FILE = LOG_DIR / "builder.log"


# All directories required by the agreed project structure.
DIRECTORIES = (
    "config",
    "core",
    "repositories",
    "providers",
    "reports",
    "services",
    "utils",
    "web",
    "web/routes",
    "web/templates",
    "web/static",
    "dbdata",
    "Masterdata",
    "logs",
    "tests",
)


# Every package directory receives an empty __init__.py if one is missing.
PACKAGE_DIRECTORIES = (
    "config",
    "core",
    "repositories",
    "providers",
    "reports",
    "services",
    "utils",
    "web",
    "web/routes",
    "tests",
)


# Empty module files to create only when absent.
# Existing files are always preserved, including files marked PRESERVE.
MODULE_FILES = (
    # config
    "config/paths.py",
    "config/settings.py",
    "config/trading_config.py",
    "config/broker_config.py",
    "config/email_config.py",

    # core
    "core/daily_scanner.py",
    "core/decision_engine.py",
    "core/position_sizer.py",
    "core/risk_manager.py",
    "core/swing_entry_planner.py",
    "core/morning_confirmation.py",
    "core/entry_executor.py",
    "core/trade_monitor.py",
    "core/broker_reconciliation.py",

    # repositories
    "repositories/stock_repository.py",
    "repositories/watchlist_repository.py",
    "repositories/swing_plan_repository.py",
    "repositories/trade_repository.py",
    "repositories/trade_history_repository.py",
    "repositories/settings_repository.py",
    "repositories/order_repository.py",

    # providers
    "providers/angel_client.py",
    "providers/market_data_provider.py",
    "providers/symbol_resolver.py",

    # reports
    "reports/pdf_base.py",
    "reports/scan_report_generator.py",
    "reports/morning_report_generator.py",
    "reports/trade_report_generator.py",

    # services
    "services/email_service.py",

    # utils
    "utils/logger.py",
    "utils/trading_time.py",

    # web
    "web/main.py",
    "web/routes/dashboard.py",
    "web/routes/scanner.py",
    "web/routes/trades.py",
    "web/routes/settings.py",
    "web/routes/reports.py",

    # project root
    "main.py",
    "requirements.txt",
    "requirements-web.txt",
    "run_web.bat",
    "README.md",

    # tests
    "tests/test_confidence_scorer.py",
    "tests/test_position_sizer.py",
    "tests/test_risk_manager.py",
    "tests/test_decision_engine.py",
    "tests/test_daily_scanner.py",
    "tests/test_trade_repository.py",
)


# These paths are explicitly protected. They are checked and logged but never
# created or modified by this builder.
PRESERVE_FILES = (
    "core/trade_status.py",
    "core/confidence_scorer.py",
    "scheduler.py",
)


def configure_logging() -> None:
    """Configure console and file logging."""
    LOG_DIR.mkdir(parents=True, exist_ok=True)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(message)s",
        handlers=(
            logging.FileHandler(LOG_FILE, encoding="utf-8"),
            logging.StreamHandler(sys.stdout),
        ),
        force=True,
    )


def relative(path: Path) -> str:
    """Return a readable path relative to the project root."""
    try:
        return str(path.relative_to(ROOT))
    except ValueError:
        return str(path)


def ensure_directory(relative_path: str) -> bool:
    """Create a directory if missing; never replace a conflicting file."""
    path = ROOT / relative_path

    if path.exists():
        if path.is_dir():
            logging.info("DIRECTORY EXISTS: %s", relative_path)
            return True

        logging.error(
            "PATH CONFLICT: %s exists and is not a directory; preserved.",
            relative_path,
        )
        return False

    try:
        path.mkdir(parents=True, exist_ok=False)
        logging.info("DIRECTORY CREATED: %s", relative_path)
        return True
    except FileExistsError:
        if path.is_dir():
            logging.info("DIRECTORY EXISTS: %s", relative_path)
            return True

        logging.error(
            "PATH CONFLICT: %s exists and is not a directory; preserved.",
            relative_path,
        )
        return False
    except OSError:
        logging.exception("DIRECTORY CREATION FAILED: %s", relative_path)
        return False


def create_empty_file_if_missing(relative_path: str) -> bool:
    """
    Create a zero-byte file only when absent.

    Exclusive mode ('x') ensures that an existing file is never truncated,
    including in the unlikely event that another process creates it at the
    same time.
    """
    path = ROOT / relative_path

    if path.exists():
        if path.is_file():
            logging.info("FILE EXISTS; PRESERVED: %s", relative_path)
            return True

        logging.error(
            "PATH CONFLICT: %s exists and is not a regular file; preserved.",
            relative_path,
        )
        return False

    if not path.parent.is_dir():
        logging.error(
            "PARENT DIRECTORY MISSING: cannot create %s",
            relative_path,
        )
        return False

    try:
        with path.open("x", encoding="utf-8", newline=""):
            pass

        logging.info("EMPTY FILE CREATED: %s", relative_path)
        return True
    except FileExistsError:
        logging.info("FILE APPEARED DURING BUILD; PRESERVED: %s", relative_path)
        return True
    except OSError:
        logging.exception("FILE CREATION FAILED: %s", relative_path)
        return False


def verify_preserved_files() -> None:
    """Report the state of explicitly protected existing files."""
    for relative_path in PRESERVE_FILES:
        path = ROOT / relative_path

        if path.is_file():
            logging.info("PROTECTED EXISTING FILE; NOT MODIFIED: %s", relative_path)
        elif path.exists():
            logging.error(
                "PROTECTED PATH EXISTS BUT IS NOT A FILE: %s",
                relative_path,
            )
        else:
            logging.warning(
                "PROTECTED FILE NOT FOUND (not created by this builder): %s",
                relative_path,
            )


def main() -> int:
    """Create missing directories, package markers, and empty module files."""
    try:
        configure_logging()
    except OSError as exc:
        print(f"ERROR: Unable to initialize builder log: {exc}", file=sys.stderr)
        return 1

    logging.info("=" * 76)
    logging.info("TradeMadeEasy_Web empty-module builder started")
    logging.info("Project root: %s", ROOT)
    logging.info("Existing files will not be overwritten or modified.")

    failures: list[str] = []

    # First ensure all parent directories exist.
    for directory in DIRECTORIES:
        if not ensure_directory(directory):
            failures.append(f"directory: {directory}")

    # Create missing package markers.
    for directory in PACKAGE_DIRECTORIES:
        init_path = f"{directory}/__init__.py"
        if not create_empty_file_if_missing(init_path):
            failures.append(f"package marker: {init_path}")

    # Create missing application and test modules as empty files.
    for module_path in MODULE_FILES:
        if not create_empty_file_if_missing(module_path):
            failures.append(f"module/file: {module_path}")

    # Explicitly report protected files, without creating or changing them.
    verify_preserved_files()

    logging.info("-" * 76)
    if failures:
        logging.error("BUILDER FINISHED WITH %d ISSUE(S):", len(failures))
        for item in failures:
            logging.error(" - %s", item)
        logging.error("Review the path conflicts above. Existing content was preserved.")
        logging.info("=" * 76)
        return 1

    logging.info("BUILDER COMPLETED SUCCESSFULLY.")
    logging.info("Missing empty modules and package markers have been created.")
    logging.info("Existing Python files, scheduler skeleton, web assets, and databases")
    logging.info("were left untouched.")
    logging.info("Builder log: %s", LOG_FILE)
    logging.info("=" * 76)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
