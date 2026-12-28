
import sqlite3

from config.paths import ALGO_DB
from repositories.watchlist_schema import ensure_watchlist_decision_columns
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
        self._ensure_decision_columns()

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

    def _ensure_decision_columns(self):
        with self.connection:
            ensure_watchlist_decision_columns(self.connection)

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
                        strategy = CASE
                            WHEN UPPER(tradefriend_watchlist.status)
                                 = 'ARCHIVED'
                            THEN tradefriend_watchlist.strategy
                            ELSE excluded.strategy
                        END,
                        bias = CASE
                            WHEN UPPER(tradefriend_watchlist.status)
                                 = 'ARCHIVED'
                            THEN tradefriend_watchlist.bias
                            ELSE excluded.bias
                        END,
                        score = CASE
                            WHEN UPPER(tradefriend_watchlist.status)
                                 = 'ARCHIVED'
                            THEN tradefriend_watchlist.score
                            ELSE excluded.score
                        END,
                        scanned_on = CASE
                            WHEN UPPER(tradefriend_watchlist.status)
                                 = 'ARCHIVED'
                            THEN tradefriend_watchlist.scanned_on
                            ELSE CURRENT_TIMESTAMP
                        END,
                        status = CASE
                            WHEN UPPER(tradefriend_watchlist.status)
                                 IN ('APPROVED', 'ARCHIVED')
                            THEN tradefriend_watchlist.status
                            ELSE 'WATCH'
                        END,
                        decision_reason = CASE
                            WHEN UPPER(tradefriend_watchlist.status)
                                 = 'ARCHIVED'
                            THEN tradefriend_watchlist.decision_reason
                            WHEN UPPER(tradefriend_watchlist.status)
                                 IN ('REJECTED', 'EXPIRED')
                            THEN NULL
                            ELSE tradefriend_watchlist.decision_reason
                        END,
                        decision_at = CASE
                            WHEN UPPER(tradefriend_watchlist.status)
                                 = 'ARCHIVED'
                            THEN tradefriend_watchlist.decision_at
                            WHEN UPPER(tradefriend_watchlist.status)
                                 IN ('REJECTED', 'EXPIRED')
                            THEN NULL
                            ELSE tradefriend_watchlist.decision_at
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
            WHERE UPPER(COALESCE(status, '')) IN ('WATCH', 'APPROVED')
            ORDER BY score DESC
            """
        ).fetchall()

        logger.info(
            "WATCHLIST REPOSITORY | Active opportunity symbols fetched | Count=%s",
            len(rows),
        )

        return [row["symbol"] for row in rows]

    def mark_triggered(self, symbol):
        with self.connection:
            cursor = self.connection.execute(
                """
                UPDATE tradefriend_watchlist
                SET status = 'APPROVED'
                WHERE symbol = ?
                  AND UPPER(COALESCE(status, '')) != 'ARCHIVED'
                """,
                (symbol,),
            )

        logger.info(
            "WATCHLIST REPOSITORY | Mark approved | "
            "Symbol=%s | Updated=%s",
            symbol,
            cursor.rowcount > 0,
        )

        return cursor.rowcount > 0

    def fetch_by_symbol(self, symbol):
        normalized_symbol = str(symbol or "").strip().upper()
        row = self.connection.execute(
            """
            SELECT *
            FROM tradefriend_watchlist
            WHERE UPPER(symbol) = ?
            """,
            (normalized_symbol,),
        ).fetchone()
        return dict(row) if row else None

    def delete_if_unchanged(
        self,
        symbol,
        status,
        scanned_on,
        decision_at,
        decision_reason,
    ):
        query = """
            DELETE FROM tradefriend_watchlist
            WHERE UPPER(symbol) = ?
              AND UPPER(COALESCE(status, '')) = ?
              AND scanned_on IS ?
              AND decision_at IS ?
              AND decision_reason IS ?
        """
        with self.connection:
            cursor = self.connection.execute(
                query,
                (
                    str(symbol or "").strip().upper(),
                    str(status or "").strip().upper(),
                    scanned_on,
                    decision_at,
                    decision_reason,
                ),
            )
        return cursor.rowcount == 1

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
