
import sqlite3
from contextlib import closing
from datetime import datetime
from zoneinfo import ZoneInfo

from config.paths import TRADES_DB
from utils.logger import get_logger


class TradeRepository:
    TABLE = "tradefriend_trades"
    FILL_TABLE = "tradefriend_applied_order_fills"

    ACTIVE_STATUSES = (
        "READY",
        "ENTRY_IN_PROGRESS",
        "OPEN",
        "PARTIAL",
    )

    MONITOR_STATUSES = ("OPEN", "PARTIAL")

    CAPITAL_STATUSES = (
    "READY",
    "ENTRY_IN_PROGRESS",
    "OPEN",
    "PARTIAL",
    )

    def __init__(self, db_path=None):
        self.db_path = str(db_path or TRADES_DB)
        self.logger = get_logger(__name__)
        self._validate_table()
        self._ensure_columns()

    def _connect(self):
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 10000")
        return conn

    def _validate_table(self):
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                (self.TABLE,),
            ).fetchone()

            if row is None:
                raise RuntimeError(f"Missing table: {self.TABLE}")

    def _ensure_columns(self):
        migrations = {
            "atr": "REAL",
            "partial_booked_qty": "INTEGER NOT NULL DEFAULT 0",
            "realized_pnl": "REAL NOT NULL DEFAULT 0",
            "exit_proceeds": "REAL NOT NULL DEFAULT 0",
            "exit_reason": "TEXT",
            "closed_on": "TEXT",
            "invalid_reason": "TEXT",
        }

        with closing(self._connect()) as conn:
            columns = {
                row[1]
                for row in conn.execute(
                    f"PRAGMA table_info({self.TABLE})"
                ).fetchall()
            }

            for column, data_type in migrations.items():
                if column not in columns:
                    conn.execute(
                        f"ALTER TABLE {self.TABLE} "
                        f"ADD COLUMN {column} {data_type}"
                    )

            conn.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {self.FILL_TABLE} (
                    order_id TEXT PRIMARY KEY,
                    trade_id INTEGER NOT NULL,
                    cumulative_qty INTEGER NOT NULL DEFAULT 0,
                    cumulative_value REAL NOT NULL DEFAULT 0,
                    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
                )
                """
            )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS tradefriend_adverse_reductions (
                    trade_id INTEGER PRIMARY KEY,
                    swing_plan_id INTEGER NOT NULL,
                    original_entry REAL NOT NULL,
                    original_sl REAL NOT NULL,
                    trigger_price REAL NOT NULL,
                    status TEXT NOT NULL DEFAULT 'READY',
                    requested_qty INTEGER NOT NULL DEFAULT 0,
                    filled_qty INTEGER NOT NULL DEFAULT 0,
                    order_id INTEGER,
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS tradefriend_profit_milestones (
                    trade_id INTEGER NOT NULL,
                    milestone INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'READY',
                    order_id INTEGER,
                    requested_qty INTEGER NOT NULL DEFAULT 0,
                    filled_qty INTEGER NOT NULL DEFAULT 0,
                    reached_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (trade_id, milestone)
                )
                """
            )
            existing = {
                row[1] for row in conn.execute(
                    "PRAGMA table_info(tradefriend_profit_milestones)"
                ).fetchall()
            }
            for column, definition in (
                ("status", "TEXT NOT NULL DEFAULT 'READY'"),
                ("order_id", "INTEGER"),
                ("requested_qty", "INTEGER NOT NULL DEFAULT 0"),
                ("filled_qty", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if column not in existing:
                    conn.execute(
                        f"ALTER TABLE tradefriend_profit_milestones ADD COLUMN {column} {definition}"
                    )

            conn.commit()

    @staticmethod
    def _confirmed_entry_time(value):
        timestamp = value or datetime.now(
            ZoneInfo("Asia/Kolkata")
        ).isoformat(timespec="seconds")
        text = str(timestamp).strip()
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=ZoneInfo("Asia/Kolkata"))
            local_date = parsed.astimezone(
                ZoneInfo("Asia/Kolkata")
            ).date()
            day = str(local_date)
        except ValueError:
            day = text[:10]
        return text, day
    # Kept for compatibility with existing code/tests.
    def _ensure_atr_column(self):
        self._ensure_columns()

    @staticmethod
    def _dict(row):
        return dict(row) if row else None

    def save_trade(self, trade):
        symbol = str(trade["symbol"]).strip().upper()

        if self.has_open_trade(symbol, include_ready=True):
            self.logger.warning("Active trade already exists for %s", symbol)
            return None

        columns = (
            "swing_plan_id", "symbol", "side", "entry", "sl",
            "trailing_sl", "target", "qty", "initial_qty",
            "remaining_qty", "position_value", "risk_amount",
            "planned_entry", "first_entry_time", "confidence",
            "status", "hold_mode", "entry_day", "created_on", "updated_at",
            "atr",
        )

        values = {
            "swing_plan_id": trade.get("swing_plan_id"),
            "symbol": symbol,
            "side": trade.get("side", "BUY"),
            "entry": trade.get("entry"),
            "sl": trade["sl"],
            "trailing_sl": trade.get("trailing_sl"),
            "target": trade["target"],
            "qty": trade["qty"],
            "initial_qty": trade["initial_qty"],
            "remaining_qty": trade.get("remaining_qty", trade["qty"]),
            "position_value": trade["position_value"],
            "risk_amount": trade.get("risk_amount"),
            "planned_entry": trade.get("planned_entry", trade.get("entry")),
            "first_entry_time": trade.get("first_entry_time"),
            "confidence": trade.get("confidence", 0),
            "status": trade.get("status", "READY"),
            "hold_mode": trade.get("hold_mode", 0),
            "entry_day": trade.get("entry_day"),
            "created_on": trade.get("created_on") or datetime.now(
                ZoneInfo("Asia/Kolkata")
            ).isoformat(timespec="seconds"),
            "updated_at": trade.get("updated_at"),
            "atr": trade.get("atr"),
        }

        with closing(self._connect()) as conn:
            cursor = conn.execute(
                f"""
                INSERT INTO {self.TABLE} ({", ".join(columns)})
                VALUES ({", ".join("?" for _ in columns)})
                """,
                [values[column] for column in columns],
            )
            conn.commit()
            return cursor.lastrowid

    def fetch_by_swing_plan_id(self, swing_plan_id):
        with closing(self._connect()) as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM {self.TABLE}
                WHERE swing_plan_id = ?
                ORDER BY id
                """,
                (swing_plan_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def claim_adverse_reduction(self, trade, ltp):
        """Atomically claim one adverse reduction intent for a BUY trade."""
        from config import trading_config

        if not getattr(trading_config, "ENABLE_ADVANCED_POSITION_MANAGEMENT", False):
            return None
        if not trading_config.PAPER_TRADE or trading_config.LIVE_TRADING_ENABLED:
            return None
        if str(trade.get("side") or "").upper() != "BUY":
            return None
        if str(trade.get("status") or "").upper() not in {"OPEN", "PARTIAL"}:
            return None

        entry = float(trade.get("entry") or 0)
        original_sl = float(trade.get("sl") or 0)
        remaining = int(trade.get("remaining_qty") or 0)
        if entry <= 0 or original_sl <= 0 or entry <= original_sl or remaining <= 0:
            return None
        trigger = entry - (0.5 * (entry - original_sl))
        if float(ltp) > trigger:
            return None
        quantity = remaining // 2
        if quantity <= 0:
            return None

        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT status, order_id FROM tradefriend_adverse_reductions WHERE trade_id = ?",
                (int(trade["id"]),),
            ).fetchone()
            if row and str(row["status"]).upper() == "FILLED":
                conn.commit()
                return None
            if row and str(row["status"]).upper() == "PENDING":
                conn.commit()
                return None
            conn.execute(
                """
                INSERT INTO tradefriend_adverse_reductions
                    (trade_id, swing_plan_id, original_entry, original_sl,
                     trigger_price, status, requested_qty)
                VALUES (?, ?, ?, ?, ?, 'PENDING', ?)
                ON CONFLICT(trade_id) DO UPDATE SET
                    swing_plan_id = excluded.swing_plan_id,
                    original_entry = excluded.original_entry,
                    original_sl = excluded.original_sl,
                    trigger_price = excluded.trigger_price,
                    status = 'PENDING',
                    requested_qty = excluded.requested_qty,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    int(trade["id"]), int(trade.get("swing_plan_id") or 0),
                    entry, original_sl, trigger, quantity,
                ),
            )
            conn.commit()
        return {
            "action": "ADVERSE_REDUCTION",
            "quantity": quantity,
            "price": float(ltp),
            "trigger_price": trigger,
            "reason": "ADVERSE_REDUCTION",
        }

    def attach_adverse_reduction_order(self, trade_id, order_id):
        with closing(self._connect()) as conn:
            cursor = conn.execute(
                """UPDATE tradefriend_adverse_reductions
                   SET order_id = ?, updated_at = CURRENT_TIMESTAMP
                   WHERE trade_id = ? AND status = 'PENDING'""",
                (int(order_id), int(trade_id)),
            )
            conn.commit()
            return cursor.rowcount == 1

    def release_adverse_reduction(self, trade_id):
        with closing(self._connect()) as conn:
            cursor = conn.execute(
                """UPDATE tradefriend_adverse_reductions
                   SET status = 'REJECTED', updated_at = CURRENT_TIMESTAMP
                   WHERE trade_id = ? AND status = 'PENDING' AND filled_qty = 0""",
                (int(trade_id),),
            )
            conn.commit()
            return cursor.rowcount == 1

    def apply_adverse_reduction_fill(self, trade_id, order_id, cumulative_qty, complete=False, rejected=False):
        status = "REJECTED" if rejected and int(cumulative_qty) == 0 else (
            "FILLED" if complete else "PENDING"
        )
        with closing(self._connect()) as conn:
            cursor = conn.execute(
                """UPDATE tradefriend_adverse_reductions
                   SET filled_qty = CASE WHEN ? > filled_qty THEN ? ELSE filled_qty END,
                       status = ?, order_id = COALESCE(order_id, ?),
                       updated_at = CURRENT_TIMESTAMP
                   WHERE trade_id = ?""",
                (int(cumulative_qty), int(cumulative_qty), status,
                 int(order_id), int(trade_id)),
            )
            conn.commit()
            return cursor.rowcount == 1

    def fetch_adverse_reduction(self, trade_id):
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM tradefriend_adverse_reductions WHERE trade_id = ?",
                (int(trade_id),),
            ).fetchone()
            return dict(row) if row else None

    def claim_profit_milestone(self, trade_id, milestone):
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """SELECT status FROM tradefriend_profit_milestones
                   WHERE trade_id = ? AND milestone = ?""",
                (int(trade_id), int(milestone)),
            ).fetchone()
            if row and str(row[0]).upper() in ("PENDING", "PARTIALLY_FILLED", "FILLED"):
                conn.commit()
                return False
            if row:
                cursor = conn.execute(
                    """UPDATE tradefriend_profit_milestones
                       SET status = 'PENDING', reached_at = CURRENT_TIMESTAMP
                       WHERE trade_id = ? AND milestone = ?""",
                    (int(trade_id), int(milestone)),
                )
            else:
                cursor = conn.execute(
                    """INSERT INTO tradefriend_profit_milestones
                       (trade_id, milestone, status) VALUES (?, ?, 'PENDING')""",
                    (int(trade_id), int(milestone)),
                )
            conn.commit()
            return cursor.rowcount == 1

    def attach_profit_milestone_order(self, trade_id, milestone, order_id, requested_qty):
        with closing(self._connect()) as conn:
            cursor = conn.execute(
                """UPDATE tradefriend_profit_milestones
                   SET order_id = ?, requested_qty = ?, status = 'PENDING'
                   WHERE trade_id = ? AND milestone = ? AND status = 'PENDING'""",
                (int(order_id), int(requested_qty), int(trade_id), int(milestone)),
            )
            conn.commit()
            return cursor.rowcount == 1

    def release_profit_milestone(self, trade_id, milestone):
        with closing(self._connect()) as conn:
            cursor = conn.execute(
                """UPDATE tradefriend_profit_milestones
                   SET status = 'REJECTED', order_id = NULL
                   WHERE trade_id = ? AND milestone = ?
                     AND status = 'PENDING' AND filled_qty = 0""",
                (int(trade_id), int(milestone)),
            )
            conn.commit()
            return cursor.rowcount == 1

    def apply_profit_milestone_fill(self, trade_id, milestone, order_id,
                                    cumulative_qty, complete=False):
        status = 'FILLED' if complete else 'PARTIALLY_FILLED'
        with closing(self._connect()) as conn:
            cursor = conn.execute(
                """UPDATE tradefriend_profit_milestones
                   SET filled_qty = CASE WHEN ? > filled_qty THEN ? ELSE filled_qty END,
                       status = ?, order_id = COALESCE(order_id, ?)
                   WHERE trade_id = ? AND milestone = ?""",
                (int(cumulative_qty), int(cumulative_qty), status, int(order_id),
                 int(trade_id), int(milestone)),
            )
            conn.commit()
            return cursor.rowcount == 1

    def fetch_by_symbol(self, symbol):
        normalized_symbol = str(symbol or "").strip().upper()
        with closing(self._connect()) as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM {self.TABLE}
                WHERE UPPER(symbol) = ?
                ORDER BY id
                """,
                (normalized_symbol,),
            ).fetchall()
        return [dict(row) for row in rows]

    def create_ready_trade_for_plan(self, trade):
        symbol = str(trade.get("symbol") or "").strip().upper()
        swing_plan_id = trade.get("swing_plan_id")
        if not symbol:
            raise ValueError("Trade symbol cannot be empty.")
        if swing_plan_id is None:
            raise ValueError("A swing plan ID is required for a READY trade.")
        if str(trade.get("status") or "READY").strip().upper() != "READY":
            raise ValueError("Only READY trades can be created by this method.")

        columns = (
            "swing_plan_id", "symbol", "side", "entry", "sl",
            "trailing_sl", "target", "qty", "initial_qty",
            "remaining_qty", "position_value", "risk_amount",
            "planned_entry", "first_entry_time", "confidence",
            "status", "hold_mode", "entry_day", "created_on", "updated_at",
            "atr",
        )
        values = {
            "swing_plan_id": swing_plan_id,
            "symbol": symbol,
            "side": trade.get("side", "BUY"),
            "entry": trade.get("entry"),
            "sl": trade["sl"],
            "trailing_sl": trade.get("trailing_sl"),
            "target": trade["target"],
            "qty": trade["qty"],
            "initial_qty": trade["initial_qty"],
            "remaining_qty": trade.get("remaining_qty", trade["qty"]),
            "position_value": trade["position_value"],
            "risk_amount": trade.get("risk_amount"),
            "planned_entry": trade.get("planned_entry", trade.get("entry")),
            "first_entry_time": trade.get("first_entry_time"),
            "confidence": trade.get("confidence", 0),
            "status": "READY",
            "hold_mode": trade.get("hold_mode", 0),
            "entry_day": trade.get("entry_day"),
            "created_on": trade.get("created_on") or datetime.now(
                ZoneInfo("Asia/Kolkata")
            ).isoformat(timespec="seconds"),
            "updated_at": trade.get("updated_at"),
            "atr": trade.get("atr"),
        }

        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                f"""
                SELECT id, symbol, status
                FROM {self.TABLE}
                WHERE swing_plan_id = ?
                ORDER BY id
                """,
                (swing_plan_id,),
            ).fetchall()
            if len(existing) > 1:
                raise RuntimeError(
                    "Multiple trades are already linked to this swing plan."
                )
            if existing:
                row = existing[0]
                if str(row["symbol"] or "").strip().upper() != symbol:
                    raise RuntimeError(
                        "Existing trade symbol does not match its swing plan."
                    )
                conn.rollback()
                return {
                    "trade_id": row["id"],
                    "created": False,
                    "status": row["status"],
                }

            placeholders = ",".join("?" for _ in self.ACTIVE_STATUSES)
            active = conn.execute(
                f"""
                SELECT id
                FROM {self.TABLE}
                WHERE UPPER(symbol) = ?
                  AND status IN ({placeholders})
                LIMIT 1
                """,
                (symbol, *self.ACTIVE_STATUSES),
            ).fetchone()
            if active:
                conn.rollback()
                return None

            cursor = conn.execute(
                f"""
                INSERT INTO {self.TABLE} ({", ".join(columns)})
                VALUES ({", ".join("?" for _ in columns)})
                """,
                [values[column] for column in columns],
            )
            conn.commit()
            return {
                "trade_id": cursor.lastrowid,
                "created": True,
                "status": "READY",
            }

    def fetch_by_id(self, trade_id):
        with closing(self._connect()) as conn:
            row = conn.execute(
                f"SELECT * FROM {self.TABLE} WHERE id = ?",
                (trade_id,),
            ).fetchone()
            return self._dict(row)

    def fetch_applied_order_fill(self, order_id):
        order_id = str(order_id).strip()

        if not order_id:
            return None

        with closing(self._connect()) as conn:
            row = conn.execute(
                f"""
                SELECT * FROM {self.FILL_TABLE}
                WHERE order_id = ?
                """,
                (order_id,),
            ).fetchone()

        return self._dict(row)

    def fetch_ready_by_symbol(self, symbol):
        with closing(self._connect()) as conn:
            row = conn.execute(
                f"""
                SELECT * FROM {self.TABLE}
                WHERE symbol = ? AND status = 'READY'
                ORDER BY id DESC LIMIT 1
                """,
                (symbol.upper(),),
            ).fetchone()
            return self._dict(row)

    def fetch_ready_trades(self):
        with closing(self._connect()) as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM {self.TABLE}
                WHERE status = 'READY'
                ORDER BY id
                """
            ).fetchall()
            return [dict(row) for row in rows]

    def fetch_open_trades(self):
        placeholders = ",".join("?" for _ in self.MONITOR_STATUSES)

        with closing(self._connect()) as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM {self.TABLE}
                WHERE status IN ({placeholders})
                ORDER BY id
                """,
                self.MONITOR_STATUSES,
            ).fetchall()
            return [dict(row) for row in rows]

    def fetch_active_trades(self):
        placeholders = ",".join("?" for _ in self.ACTIVE_STATUSES)

        with closing(self._connect()) as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM {self.TABLE}
                WHERE status IN ({placeholders})
                ORDER BY id
                """,
                self.ACTIVE_STATUSES,
            ).fetchall()
            return [dict(row) for row in rows]

    def has_open_trade(self, symbol, include_ready=True):
        statuses = self.ACTIVE_STATUSES

        if not include_ready:
            statuses = tuple(
                status for status in statuses if status != "READY"
            )

        placeholders = ",".join("?" for _ in statuses)

        with closing(self._connect()) as conn:
            row = conn.execute(
                f"""
                SELECT 1 FROM {self.TABLE}
                WHERE symbol = ? AND status IN ({placeholders})
                LIMIT 1
                """,
                (symbol.upper(), *statuses),
            ).fetchone()

            return row is not None

    def get_all_symbols(self):
        placeholders = ",".join("?" for _ in self.MONITOR_STATUSES)

        with closing(self._connect()) as conn:
            rows = conn.execute(
                f"""
                SELECT DISTINCT symbol FROM {self.TABLE}
                WHERE status IN ({placeholders})
                """,
                self.MONITOR_STATUSES,
            ).fetchall()
            return [row["symbol"] for row in rows]

    def validate_existing_symbol(self, symbol):
        return self.has_open_trade(symbol)

    def promote_if_ready(self, trade_id):
        with closing(self._connect()) as conn:
            cursor = conn.execute(
                f"""
                UPDATE {self.TABLE}
                SET status = 'ENTRY_IN_PROGRESS',
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                  AND status = 'READY'
                """,
                (trade_id,),
            )
            conn.commit()
        return cursor.rowcount == 1

    def restore_ready_if_entry_in_progress(self, trade_id):
        """Restore READY only after the caller verifies no order was saved."""
        with closing(self._connect()) as conn:
            cursor = conn.execute(
                f"""
                UPDATE {self.TABLE}
                SET status = 'READY',
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                  AND status = 'ENTRY_IN_PROGRESS'
                """,
                (trade_id,),
            )
            conn.commit()
        return cursor.rowcount == 1

    def mark_confirmed(self, trade_id):
        trade = self.fetch_by_id(trade_id)
        return bool(trade and trade.get("status") == "READY")

    def invalidate_trade(self, trade_id, reason):
        with closing(self._connect()) as conn:
            cursor = conn.execute(
                f"""
                UPDATE {self.TABLE}
                SET status = 'INVALID',
                    invalid_reason = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND status = 'READY'
                """,
                (
                    str(reason or "").strip()
                    or "Invalidated READY trade.",
                    trade_id,
                ),
            )
            conn.commit()
            updated = cursor.rowcount == 1
        if updated:
            self.logger.warning(
                "Trade %s invalidated: %s",
                trade_id,
                reason,
            )
        return updated

    def update_sl(self, trade_id, stop_loss, trailing_sl=None):
        # Never modify the original SL.
        new_trailing_sl = (
            trailing_sl if trailing_sl is not None else stop_loss
        )

        with closing(self._connect()) as conn:
            cursor = conn.execute(
                f"""
                UPDATE {self.TABLE}
                SET trailing_sl = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND status IN ('OPEN', 'PARTIAL')
                """,
                (new_trailing_sl, trade_id),
            )
            conn.commit()
            return cursor.rowcount == 1

    def mark_partial_exit(self, trade_id, remaining_qty, exit_price=None):
        remaining_qty = int(remaining_qty)

        if remaining_qty < 0:
            raise ValueError("Remaining quantity cannot be negative.")

        with closing(self._connect()) as conn:
            row = conn.execute(
                f"SELECT * FROM {self.TABLE} WHERE id = ?",
                (trade_id,),
            ).fetchone()

            if row is None:
                return False

            trade = dict(row)

            if trade["status"] not in ("OPEN", "PARTIAL"):
                return False

            current_qty = int(
                trade.get("remaining_qty") or 0
            )

            if remaining_qty >= current_qty:
                raise ValueError(
                    "New remaining quantity must be less than current quantity."
                )

            exited_qty = current_qty - remaining_qty

            if exit_price is None or float(exit_price) <= 0:
                raise ValueError(
                    "A positive exit price is required for a confirmed exit."
                )

            entry = float(trade["entry"])
            exit_price = float(exit_price)
            side = str(trade["side"]).upper()

            if side == "BUY":
                pnl = (exit_price - entry) * exited_qty
            elif side == "SELL":
                pnl = (entry - exit_price) * exited_qty
            else:
                raise ValueError(f"Unsupported trade side: {side}")

            new_booked_qty = (
                int(trade.get("partial_booked_qty") or 0)
                + exited_qty
            )

            new_realized_pnl = (
                float(trade.get("realized_pnl") or 0)
                + pnl
            )

            new_status = (
                "PARTIAL" if remaining_qty > 0 else "EXITED"
            )

            cursor = conn.execute(
                f"""
                UPDATE {self.TABLE}
                SET remaining_qty = ?,
                    partial_booked_qty = ?,
                    realized_pnl = ?,
                    position_value = ?,
                    status = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                  AND status IN ('OPEN', 'PARTIAL')
                """,
                (
                    remaining_qty,
                    new_booked_qty,
                    round(new_realized_pnl, 2),
                    round(remaining_qty * entry, 2),
                    new_status,
                    trade_id,
                ),
            )

            conn.commit()
            return cursor.rowcount == 1

    def apply_exit_fill(
        self,
        trade_id,
        filled_qty,
        avg_price,
        leg_type,
        order_complete=False,
    ):
        """
        Apply only the newly confirmed fill quantity.

        filled_qty is the incremental fill, not cumulative broker quantity.
        """
        filled_qty = int(filled_qty)
        avg_price = float(avg_price)
        leg_type = str(leg_type).upper()

        if filled_qty <= 0:
            raise ValueError("Exit fill quantity must be positive.")

        if avg_price <= 0:
            raise ValueError("Exit average price must be positive.")

        if leg_type not in ("PARTIAL_EXIT", "EXIT"):
            raise ValueError(f"Unsupported exit leg: {leg_type}")

        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")

            row = conn.execute(
                f"SELECT * FROM {self.TABLE} WHERE id = ?",
                (trade_id,),
            ).fetchone()

            if row is None:
                return False

            trade = dict(row)

            if trade["status"] not in ("OPEN", "PARTIAL"):
                return False

            remaining_qty = int(trade.get("remaining_qty") or 0)

            if filled_qty > remaining_qty:
                raise ValueError(
                    "Exit fill exceeds remaining trade quantity."
                )

            entry = float(trade["entry"])
            side = str(trade["side"]).upper()

            if side == "BUY":
                pnl = (avg_price - entry) * filled_qty
            elif side == "SELL":
                pnl = (entry - avg_price) * filled_qty
            else:
                raise ValueError(f"Unsupported trade side: {side}")

            new_remaining = remaining_qty - filled_qty

            new_booked_qty = (
                int(trade.get("partial_booked_qty") or 0)
                + filled_qty
            )

            new_realized_pnl = (
                float(trade.get("realized_pnl") or 0) + pnl
            )

            new_status = (
                "EXITED" if new_remaining == 0 else "PARTIAL"
            )

            hold_mode = trade.get("hold_mode", 0)

            if (
                leg_type == "PARTIAL_EXIT"
                and order_complete
                and new_remaining > 0
            ):
                hold_mode = 2

            cursor = conn.execute(
                f"""
                UPDATE {self.TABLE}
                SET remaining_qty = ?,
                    partial_booked_qty = ?,
                    realized_pnl = ?,
                    position_value = ?,
                    status = ?,
                    hold_mode = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                  AND status IN ('OPEN', 'PARTIAL')
                  AND remaining_qty = ?
                """,
                (
                    new_remaining,
                    new_booked_qty,
                    round(new_realized_pnl, 2),
                    round(new_remaining * entry, 2),
                    new_status,
                    hold_mode,
                    trade_id,
                    remaining_qty,
                ),
            )

            if cursor.rowcount != 1:
                raise RuntimeError(
                    f"Could not apply exit fill for trade {trade_id}."
                )

            conn.commit()
            return True

    def apply_exit_order_fill(
        self,
        order_id,
        trade_id,
        cumulative_qty,
        cumulative_avg_price,
        leg_type,
        order_complete=False,
        exit_reason=None,
        action_type=None,
    ):
        """
        Apply cumulative broker exit fills exactly once.

        The fill ledger and trade accounting are updated atomically.
        Repeated reconciliation of the same broker fill will not
        double-count quantity or realized P&L.
        """
        order_id = str(order_id).strip()
        trade_id = int(trade_id)
        cumulative_qty = int(cumulative_qty)
        cumulative_avg_price = float(cumulative_avg_price)
        leg_type = str(leg_type).upper()

        if not order_id:
            raise ValueError("Order ID is required.")

        if cumulative_qty < 0:
            raise ValueError("Cumulative fill cannot be negative.")

        if cumulative_qty > 0 and cumulative_avg_price <= 0:
            raise ValueError("Average fill price must be positive.")

        if leg_type not in ("PARTIAL_EXIT", "EXIT"):
            raise ValueError(f"Unsupported exit leg: {leg_type}")

        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")

            ledger = conn.execute(
                f"""
                SELECT * FROM {self.FILL_TABLE}
                WHERE order_id = ?
                """,
                (order_id,),
            ).fetchone()

            previous_qty = (
                int(ledger["cumulative_qty"]) if ledger else 0
            )
            previous_value = (
                round(float(ledger["cumulative_value"] or 0), 2) if ledger else 0.0
            )

            if ledger and int(ledger["trade_id"]) != trade_id:
                raise ValueError(
                    "Order ID is already linked to another trade."
                )

            if cumulative_qty < previous_qty:
                raise ValueError(
                    "Cumulative fill quantity cannot decrease."
                )

            # Same cumulative fill: do not apply P&L again.
            if cumulative_qty == previous_qty:
                if cumulative_qty > 0:
                    current_value = (
                        cumulative_qty * cumulative_avg_price
                    )

                    if abs(current_value - previous_value) > 0.02:
                        raise ValueError(
                            "Broker revised average price without "
                            "changing cumulative quantity. "
                            "Manual review required."
                        )

                if order_complete and leg_type == "PARTIAL_EXIT":
                    conn.execute(
                        f"""
                        UPDATE {self.TABLE}
                        SET hold_mode = 2,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE id = ?
                          AND status IN ('OPEN', 'PARTIAL')
                          AND remaining_qty > 0
                        """,
                        (trade_id,),
                    )

                conn.commit()
                return True

            incremental_qty = cumulative_qty - previous_qty

            cumulative_value = round(cumulative_qty * cumulative_avg_price, 2)

            incremental_value = round(cumulative_value - previous_value, 2)

            if incremental_value <= 0:
                raise ValueError("Invalid incremental fill value.")

            incremental_avg_price = (
                incremental_value / incremental_qty
            )

            row = conn.execute(
                f"SELECT * FROM {self.TABLE} WHERE id = ?",
                (trade_id,),
            ).fetchone()

            if row is None:
                return False

            trade = dict(row)

            if trade["status"] not in ("OPEN", "PARTIAL"):
                return False

            remaining_qty = int(trade.get("remaining_qty") or 0)

            if incremental_qty > remaining_qty:
                raise ValueError(
                    "Exit fill exceeds remaining trade quantity."
                )

            entry = float(trade["entry"])
            side = str(trade["side"]).upper()

            if side == "BUY":
                pnl = (
                    incremental_avg_price - entry
                ) * incremental_qty
            elif side == "SELL":
                pnl = (
                    entry - incremental_avg_price
                ) * incremental_qty
            else:
                raise ValueError(f"Unsupported trade side: {side}")

            new_remaining = remaining_qty - incremental_qty

            new_booked_qty = int(trade.get("partial_booked_qty") or 0)
            normalized_action = str(action_type or "").upper()
            if normalized_action == "PROFIT_BOOKING" or (
                not normalized_action and leg_type == "PARTIAL_EXIT"
            ):
                new_booked_qty += incremental_qty

            new_realized_pnl = (
                float(trade.get("realized_pnl") or 0) + pnl
            )

            new_status = (
                "EXITED" if new_remaining == 0 else "PARTIAL"
            )

            hold_mode = trade.get("hold_mode", 0)

            if (
                leg_type == "PARTIAL_EXIT"
                and order_complete
                and new_remaining > 0
            ):
                hold_mode = 2

            cursor = conn.execute(
                f"""
                UPDATE {self.TABLE}
                SET remaining_qty = ?,
                    partial_booked_qty = ?,
                    realized_pnl = ?,
                    exit_proceeds = COALESCE(exit_proceeds, 0) + ?,
                    exit_reason = CASE
                        WHEN ? = 0 THEN COALESCE(?, exit_reason)
                        ELSE exit_reason
                    END,
                    closed_on = CASE
                        WHEN ? = 0 THEN COALESCE(
                            closed_on, CURRENT_TIMESTAMP
                        )
                        ELSE closed_on
                    END,
                    position_value = ?,
                    status = ?,
                    hold_mode = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                  AND status IN ('OPEN', 'PARTIAL')
                  AND remaining_qty = ?
                """,
                (
                    new_remaining,
                    new_booked_qty,
                    round(new_realized_pnl, 2),
                    round(incremental_value, 2),
                    new_remaining,
                    exit_reason,
                    new_remaining,
                    round(new_remaining * entry, 2),
                    new_status,
                    hold_mode,
                    trade_id,
                    remaining_qty,
                ),
            )
            if cursor.rowcount != 1:
                raise RuntimeError(
                    f"Could not apply exit fill for trade {trade_id}."
                )

            if str(action_type or "").upper() == "ADVERSE_REDUCTION":
                conn.execute(
                    """UPDATE tradefriend_adverse_reductions
                       SET filled_qty = CASE
                               WHEN ? > filled_qty THEN ? ELSE filled_qty END,
                           status = CASE WHEN ? = 1 THEN 'FILLED' ELSE 'PENDING' END,
                           order_id = COALESCE(order_id, ?),
                           updated_at = CURRENT_TIMESTAMP
                       WHERE trade_id = ?""",
                    (
                        cumulative_qty, cumulative_qty, int(order_complete),
                        int(order_id) if order_id.isdigit() else None, trade_id,
                    ),
                )

            conn.execute(
                f"""
                INSERT INTO {self.FILL_TABLE} (
                    order_id,
                    trade_id,
                    cumulative_qty,
                    cumulative_value
                )
                VALUES (?, ?, ?, ?)
                ON CONFLICT(order_id) DO UPDATE SET
                    cumulative_qty = excluded.cumulative_qty,
                    cumulative_value = excluded.cumulative_value,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    order_id,
                    trade_id,
                    cumulative_qty,
                    cumulative_value,
                ),
            )

            conn.commit()
            return True

    def update_ready_trade(self, trade_id, trade):
        allowed = {
            "entry", "sl", "target", "qty", "initial_qty",
            "remaining_qty", "position_value", "risk_amount",
            "planned_entry", "confidence", "swing_plan_id", "atr",
        }

        updates = {
            key: value for key, value in trade.items()
            if key in allowed and value is not None
        }

        if not updates:
            return False

        assignments = [
            f"{key} = ?" for key in updates
        ]
        assignments.append("updated_at = CURRENT_TIMESTAMP")

        values = list(updates.values())
        values.append(trade_id)

        with closing(self._connect()) as conn:
            cursor = conn.execute(
                f"""
                UPDATE {self.TABLE}
                SET {", ".join(assignments)}
                WHERE id = ? AND status = 'READY'
                """,
                values,
            )
            conn.commit()
            return cursor.rowcount == 1

    def close_and_archive(self, trade_id, exit_price=None, exit_reason=None):
        with closing(self._connect()) as conn:
            row = conn.execute(
                f"SELECT * FROM {self.TABLE} WHERE id = ?",
                (trade_id,),
            ).fetchone()

            if row is None:
                return False

            trade = dict(row)

            if trade["status"] not in ("OPEN", "PARTIAL"):
                return False

            remaining_qty = int(trade.get("remaining_qty") or 0)
            realized_pnl = float(trade.get("realized_pnl") or 0)

            if remaining_qty > 0 and exit_price is not None:
                exit_price = float(exit_price)

                if exit_price <= 0:
                    raise ValueError("Exit price must be positive.")

                entry = float(trade["entry"])
                side = str(trade["side"]).upper()

                if side == "BUY":
                    realized_pnl += (exit_price - entry) * remaining_qty
                elif side == "SELL":
                    realized_pnl += (entry - exit_price) * remaining_qty
                else:
                    raise ValueError(f"Unsupported trade side: {side}")

            cursor = conn.execute(
                f"""
                UPDATE {self.TABLE}
                SET status = 'EXITED',
                    remaining_qty = 0,
                    position_value = 0,
                    realized_pnl = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND status IN ('OPEN', 'PARTIAL')
                """,
                (round(realized_pnl, 2), trade_id),
            )

            conn.commit()
            return cursor.rowcount == 1

    def count_open_trades(self, exclude_trade_id=None):
        placeholders = ",".join(
            "?" for _ in self.CAPITAL_STATUSES
        )

        query = f"""
            SELECT COUNT(*) AS total
            FROM {self.TABLE}
            WHERE status IN ({placeholders})
        """
        params = list(self.CAPITAL_STATUSES)

        if exclude_trade_id is not None:
            query += " AND id != ?"
            params.append(exclude_trade_id)

        with closing(self._connect()) as conn:
            row = conn.execute(query, params).fetchone()

        return row["total"]


    def sum_open_position_value(self, exclude_trade_id=None):
        placeholders = ",".join(
            "?" for _ in self.CAPITAL_STATUSES
        )

        query = f"""
            SELECT COALESCE(SUM(position_value), 0) AS total
            FROM {self.TABLE}
            WHERE status IN ({placeholders})
        """
        params = list(self.CAPITAL_STATUSES)

        if exclude_trade_id is not None:
            query += " AND id != ?"
            params.append(exclude_trade_id)

        with closing(self._connect()) as conn:
            row = conn.execute(query, params).fetchone()

        return float(row["total"] or 0)


    def apply_entry_fill(
        self,
        trade_id,
        filled_qty,
        avg_price,
        complete=False,
        failed=False,
        order_id=None,
        execution_time=None,
    ):
        # Preserve backward compatibility for callers that do not
        # supply an order ID.
        use_order_ledger = order_id is not None

        if use_order_ledger:
            order_id = str(order_id).strip()
            if not order_id:
                raise ValueError("Order ID cannot be blank.")

        trade_id = int(trade_id)
        filled_qty = int(filled_qty)
        avg_price = float(avg_price)

        if filled_qty < 0:
            raise ValueError("Filled quantity cannot be negative.")

        if avg_price < 0:
            raise ValueError("Average price cannot be negative.")

        if filled_qty > 0 and avg_price <= 0:
            raise ValueError(
                "Average price must be positive for a fill."
            )

        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")

            row = conn.execute(
                f"SELECT * FROM {self.TABLE} WHERE id = ?",
                (trade_id,),
            ).fetchone()

            if row is None:
                return False

            trade = dict(row)

            # Only order-aware reconciliation accesses the ledger.
            ledger = None
            if use_order_ledger:
                ledger = conn.execute(
                    f"""
                    SELECT *
                    FROM {self.FILL_TABLE}
                    WHERE order_id = ?
                    """,
                    (order_id,),
                ).fetchone()

                if ledger and int(ledger["trade_id"]) != trade_id:
                    raise ValueError(
                        "Order ID is already linked to another trade."
                    )

            status_before = str(
                trade.get("status") or ""
            ).upper()

            if status_before not in (
                "ENTRY_IN_PROGRESS",
                "PARTIAL",
                "OPEN",
                "INVALID",
            ):
                return False

            planned_qty = int(
                trade["initial_qty"] or trade["qty"] or 0
            )

            if filled_qty > planned_qty:
                raise ValueError(
                    "Filled quantity exceeds planned quantity."
                )

            if ledger:
                previous_filled = int(
                    ledger["cumulative_qty"] or 0
                )
                previous_value = round(
                    float(ledger["cumulative_value"] or 0),
                    2,
                )
            else:
                # Legacy cumulative-fill checkpoint.
                previous_filled = (
                    0 if status_before == "ENTRY_IN_PROGRESS"
                    else int(trade["qty"] or 0)
                )

                previous_value = (
                    round(
                        float(
                            trade.get("position_value")
                            or (
                                previous_filled
                                * float(trade.get("entry") or 0)
                            )
                        ),
                        2,
                    )
                    if previous_filled > 0
                    else 0.0
                )

            if filled_qty < previous_filled:
                raise ValueError(
                    "Cumulative filled quantity cannot decrease."
                )

            cumulative_value = (
                round(filled_qty * avg_price, 2)
                if filled_qty
                else 0.0
            )

            # Repeated cumulative quantity: do not apply twice.
            if filled_qty == previous_filled:
                if filled_qty > 0 and ledger:
                    if abs(
                        cumulative_value - previous_value
                    ) > 0.02:
                        raise ValueError(
                            "Broker revised average entry price "
                            "without changing cumulative quantity. "
                            "Manual review required."
                        )

                # A legacy call must never read or write the ledger.
                if use_order_ledger and not ledger:
                    conn.execute(
                        f"""
                        INSERT INTO {self.FILL_TABLE} (
                            order_id,
                            trade_id,
                            cumulative_qty,
                            cumulative_value
                        )
                        VALUES (?, ?, ?, ?)
                        """,
                        (
                            order_id,
                            trade_id,
                            previous_filled,
                            previous_value,
                        ),
                    )

                if failed and filled_qty == 0:
                    if status_before == "ENTRY_IN_PROGRESS":
                        conn.execute(
                            f"""
                            UPDATE {self.TABLE}
                            SET status = 'INVALID',
                                qty = 0,
                                remaining_qty = 0,
                                position_value = 0,
                                risk_amount = 0,
                                updated_at = CURRENT_TIMESTAMP
                            WHERE id = ?
                            """,
                            (trade_id,),
                        )

                conn.commit()
                return True

            if failed and filled_qty == 0:
                if previous_filled > 0:
                    conn.commit()
                    return True

                conn.execute(
                    f"""
                    UPDATE {self.TABLE}
                    SET status = 'INVALID',
                        qty = 0,
                        remaining_qty = 0,
                        position_value = 0,
                        risk_amount = 0,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                    """,
                    (trade_id,),
                )

                if use_order_ledger:
                    conn.execute(
                        f"""
                        INSERT INTO {self.FILL_TABLE} (
                            order_id,
                            trade_id,
                            cumulative_qty,
                            cumulative_value
                        )
                        VALUES (?, ?, 0, 0)
                        """,
                        (order_id, trade_id),
                    )

                conn.commit()
                return True

            incremental_qty = filled_qty - previous_filled
            incremental_value = round(
                cumulative_value - previous_value, 2
            )

            if incremental_qty <= 0 or incremental_value <= 0:
                raise ValueError(
                    "Invalid incremental entry fill."
                )

            if status_before == "INVALID":
                raise ValueError(
                    "Cannot apply additional fills to an INVALID trade."
                )

            if status_before == "OPEN":
                new_status = "OPEN"
            elif complete and filled_qty == planned_qty:
                new_status = "OPEN"
            else:
                new_status = "PARTIAL"

            position_value = cumulative_value
            risk_amount = round(
                abs(avg_price - float(trade["sl"])) * filled_qty,
                2,
            )
            confirmed_at, entry_day = self._confirmed_entry_time(
                execution_time
            )

            cursor = conn.execute(
                f"""
                UPDATE {self.TABLE}
                SET entry = ?,
                    qty = ?,
                    remaining_qty = ?,
                    position_value = ?,
                    risk_amount = ?,
                    status = ?,
                    first_entry_time = COALESCE(first_entry_time, ?),
                    entry_day = COALESCE(entry_day, ?),
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (
                    avg_price,
                    filled_qty,
                    filled_qty,
                    position_value,
                    risk_amount,
                    new_status,
                    confirmed_at,
                    entry_day,
                    trade_id,
                ),
            )

            if cursor.rowcount != 1:
                raise RuntimeError(
                    f"Could not update entry trade {trade_id}."
                )

            # Persist the cumulative order checkpoint only when
            # a genuine order ID was supplied.
            if use_order_ledger:
                conn.execute(
                    f"""
                    INSERT INTO {self.FILL_TABLE} (
                        order_id,
                        trade_id,
                        cumulative_qty,
                        cumulative_value
                    )
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(order_id) DO UPDATE SET
                        cumulative_qty = excluded.cumulative_qty,
                        cumulative_value = excluded.cumulative_value,
                        updated_at = CURRENT_TIMESTAMP
                    """,
                    (
                        order_id,
                        trade_id,
                        filled_qty,
                        cumulative_value,
                    ),
                )

            conn.commit()
            return True

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()
        return False
    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()
        return False
