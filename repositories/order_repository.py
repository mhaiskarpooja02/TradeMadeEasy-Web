
import json
import sqlite3
from datetime import datetime
from contextlib import closing

from config.paths import ORDERS_DB, ORDER_AUDIT_DB
from utils.logger import get_logger


class OrderRepository:

    ORDER_TABLE = "tradefriend_orders"
    AUDIT_TABLE = "tradefriend_order_audit"

    ORDER_COLUMNS = (
        "trade_id", "broker", "broker_order_id", "broker_unique_id",
        "leg_type", "order_mode", "side", "qty", "filled_qty",
        "avg_price", "status", "rejection_reason", "recon_retry_count",
        "recon_error", "last_reconciled_at", "created_on", "updated_on",
        "paper_fill_qty", "paper_fill_price", "paper_fill_at",
        "action_type",
    )

    AUDIT_COLUMNS = (
        "trade_id", "symbol", "broker", "order_mode", "side", "qty",
        "resolved_id", "exchange", "product", "order_type",
        "request_payload", "response_payload", "status", "error_message",
    )

    def _ensure_paper_fill_columns(self):
        required = {
            "paper_fill_qty": "INTEGER",
            "paper_fill_price": "REAL",
            "paper_fill_at": "TEXT",
            "action_type": "TEXT",
        }

        with closing(self._connect(self.db_path)) as conn:
            existing = {
                row["name"]
                for row in conn.execute(
                    f"PRAGMA table_info({self.ORDER_TABLE})"
                ).fetchall()
            }

            for column, data_type in required.items():
                if column not in existing:
                    conn.execute(
                        f"ALTER TABLE {self.ORDER_TABLE} "
                        f"ADD COLUMN {column} {data_type}"
                    )

            conn.commit()

    def __init__(self, db_path=None, audit_db_path=None):
        self.db_path = str(db_path or ORDERS_DB)
        self.audit_db_path = str(audit_db_path or ORDER_AUDIT_DB)
        self.logger = get_logger(__name__)

        self._validate_database(self.db_path, self.ORDER_TABLE)
        self._ensure_paper_fill_columns()
        self._validate_database(self.audit_db_path, self.AUDIT_TABLE)

    @staticmethod
    def _connect(path):
        conn = sqlite3.connect(path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 10000")
        return conn

    @classmethod
    def _validate_database(cls, path, table):
        with closing(cls._connect(path)) as conn:
            row = conn.execute(
                """
                SELECT name FROM sqlite_master
                WHERE type = 'table' AND name = ?
                """,
                (table,),
            ).fetchone()

            if row is None:
                raise RuntimeError(
                    f"Missing table '{table}' in {path}"
                )

    @staticmethod
    def _serialize(value):
        if isinstance(value, (dict, list)):
            return json.dumps(value, default=str)
        return value

    def create_order(self, order):
        values = dict(order)

        # Ensure required timestamps are never NULL.
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        values.setdefault("created_on", now)
        values.setdefault("updated_on", now)
        values["created_on"] = values["created_on"] or now
        values["updated_on"] = values["updated_on"] or now

        required = (
            "trade_id", "broker", "broker_order_id",
            "leg_type", "order_mode", "side", "qty", "status",
        )

        missing = [
            key for key in required
            if values.get(key) is None
        ]

        if missing:
            raise ValueError(
                f"Missing order fields: {', '.join(missing)}"
            )

        columns = [
            column for column in self.ORDER_COLUMNS
            if column in values
        ]

        with closing(self._connect(self.db_path)) as conn:
            cursor = conn.execute(
                f"""
                INSERT INTO {self.ORDER_TABLE}
                ({", ".join(columns)})
                VALUES ({", ".join("?" for _ in columns)})
                """,
                [values[column] for column in columns],
            )
            conn.commit()
            return cursor.lastrowid

    def update_broker_order_id(self, order_id, broker_order_id):
        if not broker_order_id:
            raise ValueError("Broker order ID is required.")

        with closing(self._connect(self.db_path)) as conn:
            cursor = conn.execute(
                f"""
                UPDATE {self.ORDER_TABLE}
                SET broker_order_id = ?,
                    updated_on = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (str(broker_order_id), order_id),
            )
            conn.commit()
            return cursor.rowcount == 1

    def save_order(self, order):
        return self.create_order(order)

    def fetch_by_id(self, order_id):
        with closing(self._connect(self.db_path)) as conn:
            row = conn.execute(
                f"""
                SELECT * FROM {self.ORDER_TABLE}
                WHERE id = ?
                """,
                (order_id,),
            ).fetchone()

            return dict(row) if row else None

    def fetch_by_broker_order_id(self, broker_order_id):
        with closing(self._connect(self.db_path)) as conn:
            row = conn.execute(
                f"""
                SELECT * FROM {self.ORDER_TABLE}
                WHERE broker_order_id = ?
                ORDER BY id DESC LIMIT 1
                """,
                (str(broker_order_id),),
            ).fetchone()

            return dict(row) if row else None

    def fetch_by_trade(self, trade_id):
        with closing(self._connect(self.db_path)) as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM {self.ORDER_TABLE}
                WHERE trade_id = ?
                ORDER BY id
                """,
                (trade_id,),
            ).fetchall()

            return [dict(row) for row in rows]

    def fetch_pending_paper_reconciliation(self, limit=100):
        """
        Fetch only pending PAPER orders.

        These orders must be reconciled using simulated market prices,
        never through the Angel One order-status API.
        """
        with closing(self._connect(self.db_path)) as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM {self.ORDER_TABLE}
                WHERE status IN (
                    'PENDING', 'OPEN', 'PARTIALLY_FILLED'
                )
                AND broker = 'PAPER'
                AND order_mode = 'PAPER'
                ORDER BY id
                LIMIT ?
                """,
                (max(1, int(limit)),),
            ).fetchall()

            return [dict(row) for row in rows]


    def fetch_pending_reconciliation(self, limit=100):
        """Fetch pending LIVE Angel One orders only."""
        with closing(self._connect(self.db_path)) as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM {self.ORDER_TABLE}
                WHERE status IN (
                    'SUBMISSION_UNKNOWN',
                    'PENDING',
                    'OPEN',
                    'PARTIALLY_FILLED'
                )
                AND broker = 'ANGEL_ONE'
                AND order_mode = 'LIVE'
                ORDER BY id
                LIMIT ?
                """,
                (max(1, int(limit)),),
            ).fetchall()

            return [dict(row) for row in rows]


    def update_order_status(
        self,
        order_id,
        status,
        filled_qty=None,
        avg_price=None,
        rejection_reason=None,
    ):
        with closing(self._connect(self.db_path)) as conn:
            cursor = conn.execute(
                f"""
                UPDATE {self.ORDER_TABLE}
                SET status = ?,
                    filled_qty = COALESCE(?, filled_qty),
                    avg_price = COALESCE(?, avg_price),
                    rejection_reason = COALESCE(?, rejection_reason),
                    updated_on = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (
                    status,
                    filled_qty,
                    avg_price,
                    rejection_reason,
                    order_id,
                ),
            )

            conn.commit()
            return cursor.rowcount == 1

    def update_reconciliation(
        self,
        order_id,
        retry_count,
        error=None,
        reconciled_at=None,
    ):
        with closing(self._connect(self.db_path)) as conn:
            cursor = conn.execute(
                f"""
                UPDATE {self.ORDER_TABLE}
                SET recon_retry_count = ?,
                    recon_error = ?,
                    last_reconciled_at = COALESCE(
                        ?, CURRENT_TIMESTAMP
                    ),
                    updated_on = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (
                    retry_count,
                    error,
                    reconciled_at,
                    order_id,
                ),
            )

            conn.commit()
            return cursor.rowcount == 1

    def record_audit(self, audit):
        values = {
            key: self._serialize(audit.get(key))
            for key in self.AUDIT_COLUMNS
        }

        required = (
            "symbol", "broker", "order_mode",
            "side", "qty", "status",
        )

        missing = [
            key for key in required
            if values.get(key) is None
        ]

        if missing:
            raise ValueError(
                f"Missing audit fields: {', '.join(missing)}"
            )

        columns = [
            column for column in self.AUDIT_COLUMNS
            if column in audit
        ]

        with closing(self._connect(self.audit_db_path)) as conn:
            cursor = conn.execute(
                f"""
                INSERT INTO {self.AUDIT_TABLE}
                ({", ".join(columns)})
                VALUES ({", ".join("?" for _ in columns)})
                """,
                [values[column] for column in columns],
            )

            conn.commit()
            return cursor.lastrowid

    def fetch_audit_by_trade(self, trade_id):
        with closing(self._connect(self.audit_db_path)) as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM {self.AUDIT_TABLE}
                WHERE trade_id = ?
                ORDER BY id
                """,
                (trade_id,),
            ).fetchall()

            return [dict(row) for row in rows]


    def fetch_exit_reason(self, trade_id, broker_order_id):
        """Retrieve the exit reason recorded for a broker order."""
        audits = self.fetch_audit_by_trade(trade_id)
        broker_order_id = str(broker_order_id)

        for audit in reversed(audits):
            if str(audit.get("resolved_id") or "") != broker_order_id:
                continue

            payload = audit.get("request_payload")

            if isinstance(payload, str):
                try:
                    payload = json.loads(payload)
                except (TypeError, ValueError):
                    continue

            if isinstance(payload, dict):
                reason = payload.get("reason")
                if reason:
                    return str(reason)

        return None


    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()
        return False
