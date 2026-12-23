
import sqlite3

from config.paths import ALGO_DB
from utils.logger import get_logger


logger = get_logger(__name__)


class WatchlistRepository:

    TABLE = "tradefriend_watchlist"

    def __init__(self, db_path=ALGO_DB):
        self.db_path = str(db_path)
        self.connection = sqlite3.connect(
            self.db_path,
            timeout=30,
        )
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA busy_timeout = 5000")

        self._validate_table()

        logger.info(
            "WATCHLIST REPOSITORY | Initialized | DB=%s",
            self.db_path,
        )

    def _validate_table(self):
        row = self.connection.execute(
            """
            SELECT name FROM sqlite_master
            WHERE type = 'table' AND name = ?
            """,
            (self.TABLE,),
        ).fetchone()

        if row is None:
            self.close()
            raise RuntimeError(
                f"Table '{self.TABLE}' not found."
            )

        logger.info(
            "WATCHLIST REPOSITORY | Table validated | Table=%s",
            self.TABLE,
        )

    def upsert(self, symbol, strategy, bias, score):
        symbol = str(symbol).strip().upper()

        logger.info(
            "WATCHLIST REPOSITORY | Upsert requested | "
            "Symbol=%s | Strategy=%s | Bias=%s | Score=%s",
            symbol,
            strategy,
            bias,
            score,
        )

        if not symbol:
            raise ValueError("Symbol cannot be empty.")

        try:
            with self.connection:
                self.connection.execute(
                    """
                    INSERT INTO tradefriend_watchlist (
                        symbol, strategy, bias, score,
                        scanned_on, status
                    )
                    VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP, 'WATCH')
                    ON CONFLICT(symbol) DO UPDATE SET
                        strategy = excluded.strategy,
                        bias = excluded.bias,
                        score = excluded.score,
                        scanned_on = CURRENT_TIMESTAMP,
                        status = CASE
                            WHEN tradefriend_watchlist.status = 'TRIGGERED'
                            THEN 'TRIGGERED'
                            ELSE 'WATCH'
                        END
                    """,
                    (symbol, strategy, bias, score),
                )

            logger.info(
                "WATCHLIST REPOSITORY | Upsert successful | "
                "Symbol=%s | Score=%s",
                symbol,
                score,
            )

            return True

        except sqlite3.Error:
            logger.exception(
                "WATCHLIST REPOSITORY | Upsert failed | Symbol=%s",
                symbol,
            )
            raise

    def upsert_watchlist(self, row):
        logger.info(
            "WATCHLIST REPOSITORY | Dictionary upsert | Symbol=%s",
            row.get("symbol"),
        )

        return self.upsert(
            symbol=row["symbol"],
            strategy=row.get("strategy"),
            bias=row.get("bias"),
            score=row.get("score"),
        )

    def fetch_all(self):
        logger.info(
            "WATCHLIST REPOSITORY | Fetch all requested"
        )

        rows = self.connection.execute(
            """
            SELECT *
            FROM tradefriend_watchlist
            ORDER BY score DESC, scanned_on DESC
            """
        ).fetchall()

        logger.info(
            "WATCHLIST REPOSITORY | Fetch all completed | Count=%s",
            len(rows),
        )

        return [dict(row) for row in rows]

    def get_symbol_map(self):
        result = {
            row["symbol"]: row
            for row in self.fetch_all()
        }

        logger.info(
            "WATCHLIST REPOSITORY | Symbol map created | Count=%s",
            len(result),
        )

        return result

    def get_all_symbols(self):
        rows = self.connection.execute(
            """
            SELECT symbol
            FROM tradefriend_watchlist
            WHERE status = 'WATCH'
            ORDER BY score DESC
            """
        ).fetchall()

        logger.info(
            "WATCHLIST REPOSITORY | WATCH symbols fetched | Count=%s",
            len(rows),
        )

        return [row["symbol"] for row in rows]

    def mark_triggered(self, symbol):
        with self.connection:
            cursor = self.connection.execute(
                """
                UPDATE tradefriend_watchlist
                SET status = 'TRIGGERED'
                WHERE symbol = ?
                """,
                (symbol,),
            )

        logger.info(
            "WATCHLIST REPOSITORY | Mark triggered | "
            "Symbol=%s | Updated=%s",
            symbol,
            cursor.rowcount > 0,
        )

        return cursor.rowcount > 0

    def delete_untriggered_older_than(self, cutoff):
        with self.connection:
            cursor = self.connection.execute(
                """
                DELETE FROM tradefriend_watchlist
                WHERE status != 'TRIGGERED'
                  AND scanned_on < ?
                """,
                (cutoff,),
            )

        logger.info(
            "WATCHLIST REPOSITORY | Old untriggered entries deleted | "
            "Count=%s",
            cursor.rowcount,
        )

        return cursor.rowcount

    def reset_all(self):
        with self.connection:
            cursor = self.connection.execute(
                """
                UPDATE tradefriend_watchlist
                SET status = 'WATCH'
                """
            )

        logger.info(
            "WATCHLIST REPOSITORY | Reset all statuses | Count=%s",
            cursor.rowcount,
        )

        return cursor.rowcount

    def close(self):
        if self.connection is not None:
            self.connection.close()
            self.connection = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()
