
import sqlite3
from contextlib import closing

from config.paths import TRADE_HISTORY_DB
from utils.logger import get_logger


class TradeHistoryRepository:
    """Read and archive completed trades in trade history."""

    TABLE = "tradefriend_trade_history"

    def __init__(self, db_path=None):
        self.db_path = str(db_path or TRADE_HISTORY_DB)
        self.logger = get_logger(__name__)
        self._validate_table()
        self._ensure_columns()
        self._ensure_idempotency()

    def _connect(self):
        connection = sqlite3.connect(self.db_path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 10000")
        return connection

    def _validate_table(self):
        with closing(self._connect()) as connection:
            row = connection.execute(
                """
                SELECT name FROM sqlite_master
                WHERE type = 'table' AND name = ?
                """,
                (self.TABLE,),
            ).fetchone()

            if row is None:
                raise RuntimeError(
                    f"Required table '{self.TABLE}' "
                    f"not found in {self.db_path}"
                )

    def _ensure_columns(self):
        migrations = {
            "source_trade_id": "INTEGER",
            "exit_proceeds": "REAL NOT NULL DEFAULT 0",
            "realized_pnl": "REAL NOT NULL DEFAULT 0",
        }

        with closing(self._connect()) as connection:
            columns = {
                row["name"]
                for row in connection.execute(
                    f"PRAGMA table_info({self.TABLE})"
                ).fetchall()
            }

            for column, data_type in migrations.items():
                if column not in columns:
                    connection.execute(
                        f"ALTER TABLE {self.TABLE} "
                        f"ADD COLUMN {column} {data_type}"
                    )

            connection.commit()

    def _ensure_idempotency(self):
        with closing(self._connect()) as connection:
            connection.execute(
                f"""
                CREATE UNIQUE INDEX IF NOT EXISTS
                idx_trade_history_source_trade
                ON {self.TABLE}(source_trade_id)
                """
            )
            connection.commit()

    def archive_trade(self, trade):
        source_trade_id = trade.get("id")

        if source_trade_id is None:
            raise ValueError(
                "Source trade ID is required for archival."
            )

        columns = (
            "symbol",
            "entry",
            "sl",
            "target",
            "qty",
            "initial_qty",
            "exit_price",
            "exit_reason",
            "position_value",
            "risk_amount",
            "confidence",
            "status",
            "entry_day",
            "created_on",
            "closed_on",
            "source_trade_id",
            "exit_proceeds",
            "realized_pnl",
        )

        values = [
            trade.get(column)
            for column in columns
            if column != "source_trade_id"
        ]
        values.insert(15, source_trade_id)

        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")

            existing = connection.execute(
                f"""
                SELECT id FROM {self.TABLE}
                WHERE source_trade_id = ?
                """,
                (source_trade_id,),
            ).fetchone()

            if existing:
                connection.commit()
                return existing["id"]

            cursor = connection.execute(
                f"""
                INSERT INTO {self.TABLE} ({", ".join(columns)})
                VALUES ({", ".join("?" for _ in columns)})
                """,
                values,
            )

            connection.commit()
            return cursor.lastrowid

    save_history = archive_trade

    def fetch_by_id(self, trade_id):
        with closing(self._connect()) as connection:
            row = connection.execute(
                f"SELECT * FROM {self.TABLE} WHERE id = ?",
                (trade_id,),
            ).fetchone()
            return dict(row) if row else None

    def fetch_by_symbol(self, symbol):
        with closing(self._connect()) as connection:
            rows = connection.execute(
                f"""
                SELECT * FROM {self.TABLE}
                WHERE symbol = ?
                ORDER BY id DESC
                """,
                (symbol,),
            ).fetchall()
            return [dict(row) for row in rows]

    def fetch_recent(self, limit=20):
        with closing(self._connect()) as connection:
            rows = connection.execute(
                f"""
                SELECT * FROM {self.TABLE}
                ORDER BY id DESC LIMIT ?
                """,
                (max(1, int(limit)),),
            ).fetchall()
            return [dict(row) for row in rows]

    def fetch_by_date_range(self, start_date, end_date):
        with closing(self._connect()) as connection:
            rows = connection.execute(
                f"""
                SELECT * FROM {self.TABLE}
                WHERE date(closed_on)
                    BETWEEN date(?) AND date(?)
                ORDER BY id DESC
                """,
                (start_date, end_date),
            ).fetchall()
            return [dict(row) for row in rows]

    def get_trade_count(self):
        with closing(self._connect()) as connection:
            row = connection.execute(
                f"SELECT COUNT(*) AS total FROM {self.TABLE}"
            ).fetchone()
            return row["total"]

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()
        return False
