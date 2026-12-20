
import sqlite3

from config.paths import ALGO_DB
from utils.logger import get_logger


logger = get_logger(__name__)


class SwingPlanRepository:

    TABLE = "swing_trade_plans"

    ACTIVE_STATUSES = ("PLANNED", "HOLD", "APPROVED")
    REFRESHABLE_STATUSES = ("PLANNED", "HOLD")

    def __init__(self, db_path=ALGO_DB):
        self.db_path = str(db_path)
        self.connection = sqlite3.connect(
            self.db_path,
            timeout=30,
        )
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA busy_timeout = 5000")

        self._validate_table()
        self._ensure_atr_column()

    def _validate_table(self):
        required_tables = (
            self.TABLE,
            "tradefriend_watchlist",
        )

        for table in required_tables:
            row = self.connection.execute(
                """
                SELECT name
                FROM sqlite_master
                WHERE type = 'table' AND name = ?
                """,
                (table,),
            ).fetchone()

            if row is None:
                self.close()
                raise RuntimeError(
                    f"Required table '{table}' not found."
                )

    def _ensure_atr_column(self):
        """Add ATR without rebuilding the table or changing existing rows."""
        columns = {
            row[1]
            for row in self.connection.execute(
                f"PRAGMA table_info({self.TABLE})"
            ).fetchall()
        }
        if "atr" not in columns:
            with self.connection:
                self.connection.execute(
                    f"ALTER TABLE {self.TABLE} ADD COLUMN atr REAL"
                )

    def save_plan(self, plan):
        """
        Save a new plan or refresh an existing PLANNED/HOLD plan.

        APPROVED and TRIGGERED plans are protected from scanner refreshes.
        Supports both BUY and SELL plans.
        """
        symbol = str(plan.get("symbol", "")).strip().upper()

        if not symbol:
            raise ValueError("Plan symbol cannot be empty.")

        direction = str(
            plan.get("direction", "BUY")
        ).strip().upper()

        if direction not in ("BUY", "SELL"):
            raise ValueError("Direction must be BUY or SELL.")

        entry = float(plan["entry"])
        sl = float(plan["sl"])
        target1 = float(plan["target1"])

        if entry <= 0 or sl <= 0 or target1 <= 0:
            raise ValueError("Plan prices must be positive.")

        if direction == "BUY" and not (sl < entry < target1):
            raise ValueError(
                "BUY requires SL < entry < target."
            )

        if direction == "SELL" and not (target1 < entry < sl):
            raise ValueError(
                "SELL requires target < entry < SL."
            )

        fields = (
            "strategy",
            "direction",
            "order_type",
            "trade_type",
            "carry_forward",
            "product_type",
            "entry",
            "sl",
            "target1",
            "rr",
            "expiry_date",
            "atr",
        )

        values = {
            "strategy": plan.get("strategy"),
            "direction": direction,
            "order_type": plan.get("order_type", "MARKET"),
            "trade_type": plan.get("trade_type", "SWING"),
            "carry_forward": plan.get("carry_forward", 1),
            "product_type": plan.get("product_type", "CNC"),
            "entry": entry,
            "sl": sl,
            "target1": target1,
            "rr": plan.get("rr"),
            "expiry_date": plan.get("expiry_date"),
            "atr": plan.get("atr"),
        }

        try:
            with self.connection:
                existing = self.connection.execute(
                    """
                    SELECT id, status
                    FROM swing_trade_plans
                    WHERE symbol = ?
                      AND status IN ('PLANNED', 'HOLD', 'APPROVED')
                    ORDER BY id DESC
                    LIMIT 1
                    """,
                    (symbol,),
                ).fetchone()

                if existing:
                    if existing["status"] not in self.REFRESHABLE_STATUSES:
                        return existing["id"]

                    assignments = ", ".join(
                        f"{field} = ?" for field in fields
                    )

                    self.connection.execute(
                        f"""
                        UPDATE {self.TABLE}
                        SET {assignments}
                        WHERE id = ?
                        """,
                        tuple(values[field] for field in fields)
                        + (existing["id"],),
                    )

                    return existing["id"]

                cursor = self.connection.execute(
                    f"""
                    INSERT INTO {self.TABLE} (
                        symbol,
                        strategy,
                        direction,
                        order_type,
                        trade_type,
                        carry_forward,
                        product_type,
                        entry,
                        sl,
                        target1,
                        rr,
                        status,
                        expiry_date,
                        atr
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PLANNED', ?, ?)
                    """,
                    (
                        symbol,
                        values["strategy"],
                        values["direction"],
                        values["order_type"],
                        values["trade_type"],
                        values["carry_forward"],
                        values["product_type"],
                        values["entry"],
                        values["sl"],
                        values["target1"],
                        values["rr"],
                        values["expiry_date"],
                        values["atr"],
                    ),
                )

                return cursor.lastrowid

        except sqlite3.Error:
            logger.exception(
                "Failed to save swing plan for %s",
                symbol,
            )
            raise

    def fetch_active_plans(self):
        """Fetch only plans eligible for decision refresh."""
        rows = self.connection.execute(
            """
            SELECT
                p.*,
                COALESCE(w.score, 0) AS confidence
            FROM swing_trade_plans p
            LEFT JOIN tradefriend_watchlist w
                ON UPPER(w.symbol) = UPPER(p.symbol)
            WHERE p.status IN (?, ?)
            ORDER BY p.created_on DESC
            """,
            self.REFRESHABLE_STATUSES,
        ).fetchall()

        return [dict(row) for row in rows]

    def get_active_plan(self, symbol):
        row = self.connection.execute(
            """
            SELECT *
            FROM swing_trade_plans
            WHERE symbol = ?
              AND status IN ('PLANNED', 'HOLD')
            ORDER BY id DESC
            LIMIT 1
            """,
            (str(symbol).strip().upper(),),
        ).fetchone()

        return dict(row) if row else None

    def get_latest_approved_plan_id_by_symbol(self, symbol):
        row = self.connection.execute(
            """
            SELECT id
            FROM swing_trade_plans
            WHERE symbol = ?
              AND status = 'APPROVED'
            ORDER BY id DESC
            LIMIT 1
            """,
            (str(symbol).strip().upper(),),
        ).fetchone()

        return row["id"] if row else None

    def mark_decision(self, plan_id, status):
        """
        Change decisions only for PLANNED/HOLD plans.
        APPROVED and TRIGGERED plans remain protected.
        """
        allowed = {
            "PLANNED",
            "HOLD",
            "APPROVED",
            "REJECTED",
        }

        if status not in allowed:
            raise ValueError(
                f"Unsupported decision status: {status}"
            )

        with self.connection:
            cursor = self.connection.execute(
                f"""
                UPDATE {self.TABLE}
                SET status = ?
                WHERE id = ?
                  AND status IN ('PLANNED', 'HOLD')
                """,
                (status, plan_id),
            )

        return cursor.rowcount > 0

    def mark_triggered(self, plan_id):
        with self.connection:
            cursor = self.connection.execute(
                f"""
                UPDATE {self.TABLE}
                SET status = 'TRIGGERED',
                    triggered_on = CURRENT_TIMESTAMP
                WHERE id = ?
                  AND status = 'APPROVED'
                """,
                (plan_id,),
            )

        return cursor.rowcount > 0

    def expire_old_plans(self, today):
        """Expire only eligible, non-triggered plans."""
        with self.connection:
            cursor = self.connection.execute(
                f"""
                UPDATE {self.TABLE}
                SET status = 'EXPIRED'
                WHERE status IN ('PLANNED', 'HOLD', 'APPROVED')
                  AND expiry_date IS NOT NULL
                  AND expiry_date < ?
                """,
                (today,),
            )

        return cursor.rowcount

    def get_valid_plan_ids(self):
        rows = self.connection.execute(
            f"""
            SELECT id
            FROM {self.TABLE}
            WHERE status IN (
                'PLANNED',
                'HOLD',
                'APPROVED',
                'TRIGGERED'
            )
            """
        ).fetchall()

        return {row["id"] for row in rows}

    def update_plan(self, plan_id, updates):
        allowed = {
            "entry",
            "sl",
            "target1",
            "rr",
            "expiry_date",
            "atr",
        }

        if not updates:
            return False

        invalid = set(updates) - allowed

        if invalid:
            raise ValueError(
                f"Unsupported plan fields: {sorted(invalid)}"
            )

        columns = list(updates)

        assignments = ", ".join(
            f"{column} = ?" for column in columns
        )

        with self.connection:
            cursor = self.connection.execute(
                f"""
                UPDATE {self.TABLE}
                SET {assignments}
                WHERE id = ?
                  AND status IN ('PLANNED', 'HOLD')
                """,
                [updates[column] for column in columns] + [plan_id],
            )

        return cursor.rowcount > 0

    def cleanup_old_terminal_plans(self, cutoff):
        """Remove old REJECTED/EXPIRED plans only."""
        terminal_statuses = ("REJECTED", "EXPIRED")

        with self.connection:
            cursor = self.connection.execute(
                f"""
                DELETE FROM {self.TABLE}
                WHERE status IN (?, ?)
                  AND created_on < ?
                """,
                (*terminal_statuses, cutoff),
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
