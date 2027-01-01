
import sqlite3

from config.paths import ALGO_DB
from repositories.watchlist_schema import ensure_watchlist_decision_columns
from utils.logger import get_logger


logger = get_logger(__name__)


class SwingPlanRepository:

    TABLE = "swing_trade_plans"

    ACTIVE_STATUSES = ("PLANNED", "HOLD", "APPROVED")
    REFRESHABLE_STATUSES = ("PLANNED", "HOLD")
    DECISION_PLAN_STATUSES = ("PLANNED", "HOLD", "TRIGGERED", "EXPIRED")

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
        with self.connection:
            ensure_watchlist_decision_columns(self.connection)

        logger.info(
            "SWING PLAN REPOSITORY | Initialized | DB=%s",
            self.db_path,
        )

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

        logger.info(
            "SWING PLAN REPOSITORY | Required tables validated"
        )

    def _ensure_atr_column(self):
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

            logger.info(
                "SWING PLAN REPOSITORY | ATR column added"
            )

        with self.connection:
            self.connection.execute(
                """
                CREATE TABLE IF NOT EXISTS swing_plan_revalidation_audit (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    plan_id INTEGER NOT NULL,
                    symbol TEXT NOT NULL,
                    old_values TEXT NOT NULL,
                    new_values TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )

    def save_plan(self, plan):
        symbol = str(plan.get("symbol", "")).strip().upper()

        logger.info(
            "SWING PLAN REPOSITORY | Save requested | Symbol=%s",
            symbol,
        )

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
                    AND status IN ('PLANNED', 'HOLD')
                    AND (
                        expiry_date IS NULL
                        OR expiry_date >= date('now', 'localtime')
                    )
                    AND NOT EXISTS (
                        SELECT 1
                        FROM tradefriend_watchlist archived_watchlist
                        WHERE archived_watchlist.swing_plan_id = swing_trade_plans.id
                          AND UPPER(COALESCE(archived_watchlist.status, ''))
                              = 'ARCHIVED'
                    )
                    ORDER BY id DESC
                    LIMIT 1
                    """,
                    (symbol,),
                ).fetchone()

                if existing:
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

                    logger.info(
                        "SWING PLAN REPOSITORY | Existing plan refreshed | "
                        "Symbol=%s | Plan ID=%s",
                        symbol,
                        existing["id"],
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

                plan_id = cursor.lastrowid

                logger.info(
                    "SWING PLAN REPOSITORY | New plan inserted | "
                    "Symbol=%s | Plan ID=%s | Status=PLANNED",
                    symbol,
                    plan_id,
                )

                return plan_id

        except sqlite3.Error:
            logger.exception(
                "SWING PLAN REPOSITORY | Save failed | Symbol=%s",
                symbol,
            )
            raise

    def fetch_active_plans(self):
        rows = self.connection.execute(
            """
            SELECT
                p.*,
                COALESCE(w.score, 0) AS confidence,
                w.status AS watchlist_status
            FROM swing_trade_plans p
            JOIN tradefriend_watchlist w
                ON UPPER(TRIM(w.symbol)) = UPPER(TRIM(p.symbol))
            WHERE p.status IN (?, ?)
              AND UPPER(COALESCE(w.status, '')) != 'ARCHIVED'
            ORDER BY p.created_on DESC
            """,
            self.REFRESHABLE_STATUSES,
        ).fetchall()
    
        logger.info(
            "SWING PLAN REPOSITORY | Active plans fetched | Count=%s",
            len(rows),
        )
    
        return [dict(row) for row in rows]


    def fetch_decision_plans(self, plan_ids=None):
        parameters = []
        if plan_ids is None:
            plan_filter = (
                "p.status IN (?, ?, ?, ?) "
                "AND NOT EXISTS ("
                "SELECT 1 FROM tradefriend_watchlist protected_w "
                "WHERE protected_w.swing_plan_id = p.id "
                "AND UPPER(COALESCE(protected_w.status, '')) "
                "= 'APPROVED')"
            )
            parameters.extend(self.DECISION_PLAN_STATUSES)
        else:
            normalized_ids = []
            for plan_id in plan_ids:
                if isinstance(plan_id, bool):
                    raise ValueError("Swing plan IDs must be integers.")
                try:
                    normalized_id = int(plan_id)
                except (TypeError, ValueError, OverflowError) as exc:
                    raise ValueError(
                        "Swing plan IDs must be integers."
                    ) from exc
                if normalized_id <= 0:
                    raise ValueError("Swing plan IDs must be positive.")
                normalized_ids.append(normalized_id)

            if len(set(normalized_ids)) != len(normalized_ids):
                raise ValueError("Swing plan IDs must be unique.")
            if not normalized_ids:
                return []

            placeholders = ",".join("?" for _ in normalized_ids)
            plan_filter = f"p.id IN ({placeholders})"
            parameters.extend(normalized_ids)

        rows = self.connection.execute(
            f"""
            SELECT
                p.*,
                COALESCE((
                    SELECT w.score
                    FROM tradefriend_watchlist w
                    WHERE w.swing_plan_id = p.id
                    ORDER BY w.id DESC
                    LIMIT 1
                ), 0) AS confidence,
                (
                    SELECT w.status
                    FROM tradefriend_watchlist w
                    WHERE w.swing_plan_id = p.id
                    ORDER BY w.id DESC
                    LIMIT 1
                ) AS watchlist_status,
                (
                    SELECT w.decision_reason
                    FROM tradefriend_watchlist w
                    WHERE w.swing_plan_id = p.id
                    ORDER BY w.id DESC
                    LIMIT 1
                ) AS watchlist_decision_reason,
                (
                    SELECT COUNT(*)
                    FROM tradefriend_watchlist w
                    WHERE w.swing_plan_id = p.id
                ) AS watchlist_match_count,
                EXISTS (
                    SELECT 1
                    FROM tradefriend_watchlist protected_w
                    WHERE protected_w.swing_plan_id = p.id
                      AND UPPER(COALESCE(protected_w.status, ''))
                          IN ('APPROVED', 'ARCHIVED')
                ) AS watchlist_protected
            FROM {self.TABLE} p
            WHERE {plan_filter}
            ORDER BY p.id ASC
            """,
            parameters,
        ).fetchall()

        logger.info(
            "SWING PLAN REPOSITORY | Decision plans fetched | Count=%s | "
            "Scoped=%s",
            len(rows),
            plan_ids is not None,
        )
        return [dict(row) for row in rows]

    def fetch_by_ids(self, plan_ids):
        normalized_ids = []
        for plan_id in plan_ids:
            try:
                normalized_id = int(plan_id)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError("Swing plan IDs must be integers.") from exc
            if normalized_id <= 0:
                raise ValueError("Swing plan IDs must be positive.")
            normalized_ids.append(normalized_id)

        if len(set(normalized_ids)) != len(normalized_ids):
            raise ValueError("Swing plan IDs must be unique.")
        if not normalized_ids:
            return []

        placeholders = ",".join("?" for _ in normalized_ids)
        rows = self.connection.execute(
            f"""
            SELECT
                p.*,
                COALESCE(w.score, 0) AS confidence,
                w.status AS watchlist_status,
                w.decision_reason AS watchlist_decision_reason
            FROM swing_trade_plans p
            LEFT JOIN tradefriend_watchlist w
                ON w.swing_plan_id = p.id
            WHERE p.id IN ({placeholders})
            ORDER BY p.id
            """,
            normalized_ids,
        ).fetchall()
        return [dict(row) for row in rows]

    def fetch_latest_entry_plan_by_symbol(self, symbol):
        normalized_symbol = str(symbol or "").strip().upper()
        if not normalized_symbol:
            return None

        row = self.connection.execute(
            """
            SELECT p.*
            FROM swing_trade_plans p
            JOIN tradefriend_watchlist w
                ON w.swing_plan_id = p.id
            WHERE UPPER(p.symbol) = ?
              AND p.status IN (
                  'PLANNED', 'HOLD', 'APPROVED', 'TRIGGERED'
              )
              AND UPPER(COALESCE(w.status, '')) != 'ARCHIVED'
            ORDER BY p.id DESC
            LIMIT 1
            """,
            (normalized_symbol,),
        ).fetchone()
        return dict(row) if row else None

    def fetch_by_id(self, plan_id):
        row = self.connection.execute(
            f"SELECT * FROM {self.TABLE} WHERE id = ?",
            (plan_id,),
        ).fetchone()
        return dict(row) if row else None

    def fetch_latest_for_symbol(self, symbol):
        normalized_symbol = str(symbol or "").strip().upper()
        if not normalized_symbol:
            return None

        row = self.connection.execute(
            f"""
            SELECT *
            FROM {self.TABLE}
            WHERE UPPER(symbol) = ?
            ORDER BY id DESC
            LIMIT 1
            """,
            (normalized_symbol,),
        ).fetchone()
        return dict(row) if row else None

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

        logger.info(
            "SWING PLAN REPOSITORY | Decision updated | "
            "Plan ID=%s | Status=%s | Updated=%s",
            plan_id,
            status,
            cursor.rowcount > 0,
        )

        return cursor.rowcount > 0

    def mark_decision_and_watchlist(
        self,
        plan_id,
        symbol,
        status,
        reason=None,
    ):
        status = str(getattr(status, "value", status)).strip().upper()
        if status not in {"APPROVED", "HOLD", "REJECTED"}:
            raise ValueError(f"Unsupported decision status: {status}")

        normalized_symbol = str(symbol or "").strip().upper()
        if not normalized_symbol:
            raise ValueError("A symbol is required for the Watchlist update.")

        watchlist_status = (
            status if status in {"APPROVED", "REJECTED"} else "WATCH"
        )
        decision_reason = str(reason or "").strip() or None
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            plan = self.connection.execute(
                f"""
                SELECT symbol, status
                FROM {self.TABLE}
                WHERE id = ?
                """,
                (plan_id,),
            ).fetchone()
            if plan is None:
                self.connection.rollback()
                return False
            if str(plan["symbol"] or "").strip().upper() != normalized_symbol:
                raise RuntimeError(
                    "Swing plan symbol does not match the decision result."
                )

            current_status = str(plan["status"] or "").strip().upper()
            if current_status not in {"PLANNED", "HOLD", status}:
                self.connection.rollback()
                return False

            newer_plan = self.connection.execute(
                f"""
                SELECT 1
                FROM {self.TABLE}
                WHERE UPPER(symbol) = ?
                  AND id > ?
                  AND status IN (
                      'PLANNED', 'HOLD', 'APPROVED', 'TRIGGERED'
                  )
                  AND (
                      expiry_date IS NULL
                      OR expiry_date >= date('now', 'localtime')
                  )
                LIMIT 1
                """,
                (normalized_symbol, plan_id),
            ).fetchone()
            if newer_plan:
                raise RuntimeError(
                    "A newer valid swing plan exists; its Watchlist "
                    "decision was preserved."
                )

            if current_status != status:
                cursor = self.connection.execute(
                    f"""
                    UPDATE {self.TABLE}
                    SET status = ?
                    WHERE id = ?
                      AND status IN ('PLANNED', 'HOLD')
                    """,
                    (status, plan_id),
                )
                if cursor.rowcount != 1:
                    raise RuntimeError(
                        "Swing plan status changed during decision update."
                    )

            watchlist = self.connection.execute(
                """
                SELECT id, status, swing_plan_id
                FROM tradefriend_watchlist
                WHERE swing_plan_id = ?
                ORDER BY id DESC
                LIMIT 1
                """,
                (plan_id,),
            ).fetchone()
            current_watchlist_status = (
                str(watchlist["status"] or "").strip().upper()
                if watchlist is not None
                else ""
            )
            if current_watchlist_status == "ARCHIVED":
                self.connection.rollback()
                raise RuntimeError(
                    "Archived Watchlist records cannot be changed."
                )
            if current_watchlist_status == "APPROVED":
                if current_status == "APPROVED" and status == "APPROVED":
                    self.connection.commit()
                    return True
                self.connection.rollback()
                return False
            if watchlist is None:
                raise RuntimeError(
                    "A non-archived Watchlist record is required "
                    "for the decision transition."
                )

            self.connection.execute(
                """
                UPDATE tradefriend_watchlist
                SET status = ?,
                    swing_plan_id = ?,
                    decision_reason = ?,
                    decision_at = CASE
                    WHEN UPPER(COALESCE(status, '')) = ?
                     AND decision_at IS NOT NULL
                     AND COALESCE(decision_reason, '') = COALESCE(?, '')
                        THEN decision_at
                        ELSE CURRENT_TIMESTAMP
                    END
                WHERE id = ?
                  AND UPPER(COALESCE(status, '')) != 'ARCHIVED'
                """,
                (
                    watchlist_status,
                    plan_id,
                    decision_reason,
                    watchlist_status,
                    decision_reason,
                    watchlist["id"],
                ),
            )
            self.connection.commit()
            return True
        except Exception:
            self.connection.rollback()
            raise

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

        logger.info(
            "SWING PLAN REPOSITORY | Trigger update | "
            "Plan ID=%s | Updated=%s",
            plan_id,
            cursor.rowcount > 0,
        )

        return cursor.rowcount > 0

    def expire_old_plans(self, today, plan_ids=None):
        normalized_ids = None
        if plan_ids is not None:
            normalized_ids = tuple(dict.fromkeys(int(value) for value in plan_ids))
            if not normalized_ids:
                return 0

        scope_clause = ""
        scope_parameters = ()
        if normalized_ids is not None:
            placeholders = ",".join("?" for _ in normalized_ids)
            scope_clause = f"AND id IN ({placeholders})"
            scope_parameters = normalized_ids

        self.connection.execute("BEGIN IMMEDIATE")
        try:
            expiring_rows = self.connection.execute(
                f"""
                SELECT id, expiry_date
                FROM {self.TABLE}
                WHERE status IN ('PLANNED', 'HOLD', 'APPROVED')
                  AND expiry_date IS NOT NULL
                  AND expiry_date < ?
                  {scope_clause}
                ORDER BY id
                """,
                (today, *scope_parameters),
            ).fetchall()

            stale_approval_rows = self.connection.execute(
                f"""
                SELECT id, expiry_date
                FROM {self.TABLE}
                WHERE status = 'EXPIRED'
                  AND expiry_date IS NOT NULL
                  AND expiry_date < ?
                  {scope_clause}
                ORDER BY id
                """,
                (today, *scope_parameters),
            ).fetchall()

            if not expiring_rows and not stale_approval_rows:
                self.connection.commit()
                return 0

            newly_expired = len(expiring_rows)

            if expiring_rows:
                self.connection.execute(
                    f"""
                    UPDATE {self.TABLE}
                    SET status = 'EXPIRED'
                    WHERE status IN ('PLANNED', 'HOLD', 'APPROVED')
                      AND expiry_date IS NOT NULL
                      AND expiry_date < ?
                      {scope_clause}
                    """,
                    (today, *scope_parameters),
                )

            synchronized = 0
            for row in (*expiring_rows, *stale_approval_rows):
                reason = f"Swing plan expired on {row['expiry_date']}."
                allowed_watchlist_statuses = (
                    ("WATCH", "APPROVED")
                    if row in expiring_rows
                    else ("APPROVED",)
                )
                status_placeholders = ",".join(
                    "?" for _ in allowed_watchlist_statuses
                )
                updated = self.connection.execute(
                    f"""
                    UPDATE tradefriend_watchlist
                    SET status = 'EXPIRED',
                        decision_reason = ?,
                        decision_at = CURRENT_TIMESTAMP
                    WHERE swing_plan_id = ?
                      AND UPPER(COALESCE(status, ''))
                          IN ({status_placeholders})
                    """,
                    (
                        reason,
                        row["id"],
                        *allowed_watchlist_statuses,
                    ),
                )
                synchronized += updated.rowcount

            self.connection.commit()
        except Exception:
            self.connection.rollback()
            raise

        logger.info(
            "SWING PLAN REPOSITORY | Expired plans | Count=%s | "
            "Watchlist synchronized=%s",
            newly_expired,
            synchronized,
        )

        return newly_expired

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

    def get_valid_approved_plan_ids(self, today):
        rows = self.connection.execute(
            f"""
            SELECT id
            FROM {self.TABLE}
            WHERE status = 'APPROVED'
              AND (
                  expiry_date IS NULL
                  OR expiry_date >= ?
              )
            """,
            (today,),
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

        logger.info(
            "SWING PLAN REPOSITORY | Plan updated | "
            "Plan ID=%s | Updated=%s",
            plan_id,
            cursor.rowcount > 0,
        )

        return cursor.rowcount > 0

    def refresh_watch_plan(
        self, plan_id, symbol, updates, old_values, reason,
    ):
        import json

        allowed = {"entry", "sl", "target1", "rr", "atr", "score"}
        if set(updates) - allowed:
            raise ValueError("Unsupported revalidation fields.")
        columns = [field for field in updates if field != "score"]
        assignments = ", ".join(f"{field} = ?" for field in columns)
        values = [updates[field] for field in columns]
        try:
            self.connection.execute("BEGIN IMMEDIATE")
            row = self.connection.execute(
                """
                SELECT p.*, w.id AS watchlist_id, w.score
                FROM swing_trade_plans p
                JOIN tradefriend_watchlist w ON w.swing_plan_id = p.id
                WHERE p.id = ? AND UPPER(p.symbol) = UPPER(?)
                  AND p.status IN ('PLANNED', 'HOLD')
                  AND UPPER(COALESCE(w.status, '')) = 'WATCH'
                """,
                (plan_id, symbol),
            ).fetchone()
            if row is None:
                self.connection.rollback()
                return False
            if assignments:
                version_conditions = " AND ".join(
                    f"{field} IS ?" for field in columns
                )
                current = self.connection.execute(
                    f"SELECT id FROM {self.TABLE} WHERE id = ? "
                    f"AND symbol = ? AND status IN ('PLANNED', 'HOLD') "
                    f"AND {version_conditions}",
                    [plan_id, symbol.upper()] + [old_values.get(field) for field in columns],
                ).fetchone()
                if current is None:
                    self.connection.rollback()
                    return False
                self.connection.execute(
                    f"UPDATE {self.TABLE} SET {assignments} "
                    "WHERE id = ? AND symbol = ? AND status IN ('PLANNED', 'HOLD')",
                    values + [plan_id, symbol.upper()],
                )
            self.connection.execute(
                """
                UPDATE tradefriend_watchlist
                SET score = ?, scanned_on = CURRENT_TIMESTAMP
                WHERE id = ? AND swing_plan_id = ? AND UPPER(status) = 'WATCH'
                """,
                (updates.get("score"), row["watchlist_id"], plan_id),
            )
            self.connection.execute(
                """
                INSERT INTO swing_plan_revalidation_audit
                    (plan_id, symbol, old_values, new_values, reason)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    plan_id, symbol.upper(), json.dumps(old_values, sort_keys=True),
                    json.dumps(updates, sort_keys=True), reason,
                ),
            )
            self.connection.commit()
            return True
        except Exception:
            self.connection.rollback()
            raise

    def cleanup_old_terminal_plans(self, cutoff):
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

        logger.info(
            "SWING PLAN REPOSITORY | Terminal plans cleaned | Count=%s",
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
