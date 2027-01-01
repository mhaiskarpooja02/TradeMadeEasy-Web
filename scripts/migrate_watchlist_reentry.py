"""Deploy the Watchlist setup-history migration without starting the app."""

from datetime import datetime
from pathlib import Path
import shutil
import sqlite3
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from config.paths import ALGO_DB
from repositories.watchlist_schema import migrate_watchlist_setup_history


def main():
    database = Path(ALGO_DB)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup = database.with_name(f"{database.stem}_pre_watchlist_reentry_{stamp}.db")
    shutil.copy2(database, backup)

    connection = sqlite3.connect(database)
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        before = connection.execute(
            "SELECT COUNT(*) FROM tradefriend_watchlist"
        ).fetchone()[0]
        changed = migrate_watchlist_setup_history(connection)
        connection.commit()
        after = connection.execute(
            "SELECT COUNT(*) FROM tradefriend_watchlist"
        ).fetchone()[0]
        indexes = connection.execute(
            """
            SELECT name, sql FROM sqlite_master
            WHERE type = 'index' AND tbl_name = 'tradefriend_watchlist'
            ORDER BY name
            """
        ).fetchall()
        print(f"backup={backup}")
        print(f"changed={changed}")
        print(f"rows_before={before}")
        print(f"rows_after={after}")
        print(f"indexes={indexes}")
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


if __name__ == "__main__":
    main()
