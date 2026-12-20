
import sqlite3

from config.paths import SETTINGS_DB
from utils.logger import get_logger
from contextlib import closing


logger = get_logger(__name__)


class SettingsRepository:

    TABLE = "tradefriend_settings"

    ALLOWED_COLUMNS = {
        "trade_mode",
        "total_capital",
        "max_swing_capital",
        "available_swing_capital",
        "max_per_trade_capital",
        "max_open_trades",
        "qty_gt_100",
        "qty_gt_200",
        "qty_gt_500",
        "qty_gt_700",
        "qty_gt_1000",
        "qty_gt_1500",
        "qty_gt_2000",
        "target_sl_mode",
        "fixed_target_percent",
        "fixed_sl_percent",
    }

    def __init__(self, db_path=SETTINGS_DB):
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
            raise RuntimeError(
                f"Required table '{self.TABLE}' not found "
                f"in {self.db_path}"
            )

    def get_settings(self):
        row = self.connection.execute(
            """
            SELECT *
            FROM tradefriend_settings
            WHERE id = 1
            """
        ).fetchone()

        if row is None:
            raise RuntimeError(
                "Settings row id=1 does not exist."
            )

        return dict(row)

    def fetch(self):
        return self.get_settings()

    def update_settings(self, updates):
        """Update only explicitly allowed settings columns."""
        if not updates:
            return False

        invalid = set(updates) - self.ALLOWED_COLUMNS
        if invalid:
            raise ValueError(
                f"Unsupported settings fields: {sorted(invalid)}"
            )

        columns = list(updates)
        assignments = ", ".join(
            f"{column} = ?" for column in columns
        )
        values = [updates[column] for column in columns]

        try:
            with self.connection:
                cursor = self.connection.execute(
                    f"""
                    UPDATE tradefriend_settings
                    SET {assignments},
                        updated_on = CURRENT_TIMESTAMP
                    WHERE id = 1
                    """,
                    values,
                )

                if cursor.rowcount != 1:
                    raise RuntimeError(
                        "Settings row id=1 was not updated."
                    )

            return True

        except sqlite3.Error:
            logger.exception("Failed to update trading settings")
            raise

    def set_trade_mode(self, trade_mode):
        if not trade_mode:
            raise ValueError("trade_mode cannot be empty.")

        return self.update_settings({
            "trade_mode": trade_mode
        })

    def adjust_available_swing_capital(self, amount):
        """
        Atomically adjust available capital.

        Positive amount releases capital.
        Negative amount reserves capital.
        Negative resulting balance is not permitted.
        """
        amount = float(amount)

        try:
            with self.connection:
                cursor = self.connection.execute(
                    """
                    UPDATE tradefriend_settings
                    SET available_swing_capital =
                        available_swing_capital + ?,
                        updated_on = CURRENT_TIMESTAMP
                    WHERE id = 1
                      AND available_swing_capital + ? >= 0
                    """,
                    (amount, amount),
                )

                if cursor.rowcount != 1:
                    raise ValueError(
                        "Capital adjustment rejected. "
                        "Settings row missing or insufficient capital."
                    )

            return self.get_settings()["available_swing_capital"]

        except (sqlite3.Error, ValueError):
            logger.exception(
                "Available swing capital adjustment failed: %s",
                amount,
            )
            raise

    def resync_available_swing_capital(self, amount):
        """Set available capital to a verified calculated amount."""
        amount = float(amount)

        if amount < 0:
            raise ValueError("Available capital cannot be negative.")

        return self.update_settings({
            "available_swing_capital": amount
        })

    def credit_trade_capital(self, trade_id, amount):
        """
        Credit released trade capital exactly once.

        The credit ledger and settings balance update happen
        in the same SQLite transaction.
        """
        trade_id = int(trade_id)
        amount = round(float(amount), 2)

        if trade_id <= 0:
            raise ValueError("Valid trade ID is required.")

        if amount <= 0:
            raise ValueError("Capital credit must be positive.")

        with closing(sqlite3.connect(self.db_path, timeout=30)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout = 5000")
            conn.execute("BEGIN IMMEDIATE")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS tradefriend_capital_credits (
                    trade_id INTEGER PRIMARY KEY,
                    amount REAL NOT NULL,
                    credited_at TEXT DEFAULT CURRENT_TIMESTAMP
                )
                """
            )

            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO tradefriend_capital_credits
                    (trade_id, amount)
                VALUES (?, ?)
                """,
                (trade_id, amount),
            )

            if cursor.rowcount == 1:
                updated = conn.execute(
                    """
                    UPDATE tradefriend_settings
                    SET available_swing_capital =
                            available_swing_capital + ?,
                        updated_on = CURRENT_TIMESTAMP
                    WHERE id = 1
                    """,
                    (amount,),
                )

                if updated.rowcount != 1:
                    raise RuntimeError(
                        "Could not update available swing capital."
                    )

            row = conn.execute(
                """
                SELECT available_swing_capital
                FROM tradefriend_settings
                WHERE id = 1
                """
            ).fetchone()

            if row is None:
                raise RuntimeError("Trading settings row not found.")

            conn.commit()
            return float(row["available_swing_capital"])


    def apply_order_capital_fill(
        self,
        order_id,
        leg_type,
        cumulative_qty,
        cumulative_avg_price,
    ):
        """
        Apply cumulative broker fill value to available capital once.

        ENTRY: deduct filled purchase cost.
        EXIT/PARTIAL_EXIT: credit filled sale proceeds.

        Reconciliation retries apply only the difference.
        """
        order_id = int(order_id)
        leg_type = str(leg_type).strip().upper()
        cumulative_qty = int(cumulative_qty)
        cumulative_avg_price = round(
            float(cumulative_avg_price), 4
        )

        if order_id <= 0:
            raise ValueError("Valid order ID is required.")

        if leg_type not in ("ENTRY", "EXIT", "PARTIAL_EXIT"):
            raise ValueError("Unsupported capital order type.")

        if cumulative_qty < 0 or cumulative_avg_price < 0:
            raise ValueError("Invalid cumulative fill values.")

        if cumulative_qty > 0 and cumulative_avg_price <= 0:
            raise ValueError("Average fill price is required.")

        cumulative_value = round(
            cumulative_qty * cumulative_avg_price, 2
        )

        with closing(sqlite3.connect(self.db_path, timeout=30)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout = 5000")
            conn.execute("BEGIN IMMEDIATE")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS tradefriend_order_capital (
                    order_id INTEGER NOT NULL,
                    leg_type TEXT NOT NULL,
                    cumulative_qty INTEGER NOT NULL,
                    cumulative_value REAL NOT NULL,
                    updated_on TEXT DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (order_id, leg_type)
                )
                """
            )

            previous = conn.execute(
                """
                SELECT cumulative_qty, cumulative_value
                FROM tradefriend_order_capital
                WHERE order_id = ? AND leg_type = ?
                """,
                (order_id, leg_type),
            ).fetchone()

            previous_qty = int(previous["cumulative_qty"]) if previous else 0
            previous_value = float(previous["cumulative_value"]) if previous else 0.0

            if cumulative_qty < previous_qty:
                raise ValueError("Cumulative filled quantity decreased.")

            difference = round(cumulative_value - previous_value, 2)

            if difference != 0:
                # ENTRY purchases reduce available capital.
                # EXIT sales increase available capital.
                direction = -1 if leg_type == "ENTRY" else 1
                adjustment = round(direction * difference, 2)

                updated = conn.execute(
                    """
                    UPDATE tradefriend_settings
                    SET available_swing_capital =
                            available_swing_capital + ?,
                        updated_on = CURRENT_TIMESTAMP
                    WHERE id = 1
                      AND available_swing_capital + ? >= 0
                    """,
                    (adjustment, adjustment),
                )

                if updated.rowcount != 1:
                    raise RuntimeError(
                        "Capital adjustment failed or available capital "
                        "would become negative."
                    )

            conn.execute(
                """
                INSERT INTO tradefriend_order_capital (
                    order_id,
                    leg_type,
                    cumulative_qty,
                    cumulative_value,
                    updated_on
                )
                VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(order_id, leg_type)
                DO UPDATE SET
                    cumulative_qty = excluded.cumulative_qty,
                    cumulative_value = excluded.cumulative_value,
                    updated_on = CURRENT_TIMESTAMP
                """,
                (
                    order_id,
                    leg_type,
                    cumulative_qty,
                    cumulative_value,
                ),
            )

            row = conn.execute(
                """
                SELECT available_swing_capital
                FROM tradefriend_settings
                WHERE id = 1
                """
            ).fetchone()

            if row is None:
                raise RuntimeError("Trading settings row not found.")

            conn.commit()
            return float(row["available_swing_capital"])

        
    def close(self):
        if self.connection:
            self.connection.close()
            self.connection = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()
