
import sqlite3

from config.paths import STOCK_MASTER_DB
from utils.logger import get_logger


logger = get_logger(__name__)


class StockRepository:

    TABLE = "tradefriend_stocmaster"

    def __init__(self, db_path=STOCK_MASTER_DB):
        self.db_path = str(db_path)
        self.connection = sqlite3.connect(
            self.db_path,
            timeout=30,
        )
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA busy_timeout = 5000")

        self._validate_table()

    def _validate_table(self):
        row = self.connection.execute(
            """
            SELECT name
            FROM sqlite_master
            WHERE type = 'table' AND name = ?
            """,
            (self.TABLE,),
        ).fetchone()

        if row is None:
            self.connection.close()
            self.connection = None
            raise RuntimeError(
                f"Required table '{self.TABLE}' not found "
                f"in {self.db_path}"
            )


    def upsert_from_csv(self, row):
        """Insert or update one stock-master record from CSV data."""

        symbol = str(row.get("symbolName") or "").strip()
        token = str(row.get("token") or "").strip()

        symbol_name = str(
            row.get("name") or row.get("symbolName") or ""
        ).strip()

        trading_symbol = str(
            row.get("symbolnameltp") or symbol
        ).strip()

        if not symbol or not token:
            logger.warning(
                "Skipping invalid stock-master row: %s",
                row,
            )
            return False

        # Normalize CSV active values safely.
        active_value = row.get("active", 0)

        if isinstance(active_value, bool):
            is_active = int(active_value)

        elif isinstance(active_value, (int, float)):
            is_active = int(active_value != 0)

        else:
            normalized_active = str(
                active_value or ""
            ).strip().lower()

            if normalized_active in ("1", "true", "yes", "y"):
                is_active = 1

            elif normalized_active in ("0", "false", "no", "n", ""):
                is_active = 0

            else:
                raise ValueError(
                    f"Invalid active value for {symbol}: "
                    f"{active_value!r}"
                )

        try:
            with self.connection:
                self.connection.execute(
                    """
                    INSERT INTO tradefriend_stocmaster (
                        symbol,
                        symbol_name,
                        token,
                        symbolnameltp,
                        is_active,
                        created_on,
                        updated_on,
                        deactivated_on
                    )
                    VALUES (
                        ?, ?, ?, ?, ?,
                        CURRENT_TIMESTAMP,
                        CURRENT_TIMESTAMP,
                        CASE WHEN ? = 0
                             THEN CURRENT_TIMESTAMP
                             ELSE NULL END
                    )
                    ON CONFLICT(symbol) DO UPDATE SET
                        symbol_name = excluded.symbol_name,
                        token = excluded.token,
                        symbolnameltp = excluded.symbolnameltp,
                        is_active = excluded.is_active,
                        updated_on = CURRENT_TIMESTAMP,
                        deactivated_on =
                            CASE WHEN excluded.is_active = 0
                                 THEN CURRENT_TIMESTAMP
                                 ELSE NULL END
                    """,
                    (
                        symbol,
                        symbol_name,
                        token,
                        trading_symbol,
                        is_active,
                        is_active,
                    ),
                )

            return True

        except sqlite3.Error:
            logger.exception(
                "Failed to update stock master for %s",
                symbol,
            )
            raise

    def get_active_symbols(self):
        rows = self.connection.execute(
            """
            SELECT
                symbol,
                symbolnameltp AS trading_symbol,
                token
            FROM tradefriend_stocmaster
            WHERE is_active = 1
            ORDER BY symbol
            """
        ).fetchall()

        return [dict(row) for row in rows]

    def get_active_symbol(self, symbol):
        row = self.connection.execute(
            """
            SELECT
                symbol,
                symbol_name,
                symbolnameltp,
                symbolnameltp AS trading_symbol,
                token
            FROM tradefriend_stocmaster
            WHERE symbol = ? AND is_active = 1
            LIMIT 1
            """,
            (symbol.strip(),),
        ).fetchone()

        return dict(row) if row else None

    def get_stats(self):
        row = self.connection.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN is_active = 1 THEN 1 ELSE 0 END)
                    AS active,
                SUM(CASE WHEN is_active = 0 THEN 1 ELSE 0 END)
                    AS inactive
            FROM tradefriend_stocmaster
            """
        ).fetchone()

        return {
            "total": row["total"] or 0,
            "active": row["active"] or 0,
            "inactive": row["inactive"] or 0,
        }

    def close(self):
        if self.connection:
            self.connection.close()
            self.connection = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()
