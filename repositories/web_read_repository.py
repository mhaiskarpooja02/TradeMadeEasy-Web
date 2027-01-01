
from pathlib import Path
import sqlite3


BASE_DIR = Path(__file__).resolve().parents[1]
DB_DIR = BASE_DIR / "dbdata"


class WebReadRepository:

    def _fetch(self, database, query, params=()):
        path = DB_DIR / database

        if not path.exists():
            raise FileNotFoundError(
                f"Required database is unavailable: {path}"
            )

        uri = path.resolve().as_uri() + "?mode=ro"

        try:
            with sqlite3.connect(uri, uri=True, timeout=5) as connection:
                connection.row_factory = sqlite3.Row
                return [
                    dict(row)
                    for row in connection.execute(query, params).fetchall()
                ]
        except sqlite3.Error as exc:
            raise RuntimeError(
                f"Could not read database: {database}"
            ) from exc

    def _one(self, database, query, params=()):
        rows = self._fetch(database, query, params)
        return rows[0] if rows else {}

    def fetch_home_settings(self):
        return self._one(
            "tradefriend_settings.db",
            """
            SELECT *
            FROM tradefriend_settings
            ORDER BY id DESC
            LIMIT 1
            """
        )

    def fetch_stock_preview(self):
        return self._fetch(
            "tradefriend_stocmaster.db",
            """
            SELECT symbol, symbol_name, is_active, last_ltp_check
            FROM tradefriend_stocmaster
            ORDER BY symbol
            LIMIT 20
            """
        )

    def fetch_active_stock_count(self):
        return self._one(
            "tradefriend_stocmaster.db",
            """
            SELECT COUNT(*) AS total
            FROM tradefriend_stocmaster
            WHERE is_active = 1
            """
        ).get("total", 0)

    def fetch_trade_counts(self):
        rows = self._fetch(
            "tradefriend_trades.db",
            """
            SELECT UPPER(status) AS status, COUNT(*) AS total
            FROM tradefriend_trades
            WHERE UPPER(status) IN ('READY', 'OPEN', 'PARTIAL')
            GROUP BY UPPER(status)
            """
        )

        counts = {"READY": 0, "OPEN": 0, "PARTIAL": 0}

        for row in rows:
            status = row.get("status")
            if status in counts:
                counts[status] = row["total"]

        return counts

    def fetch_trade_monitor_positions(self):
        return self._fetch(
            "tradefriend_trades.db",
            """
            SELECT id, symbol, side, entry, remaining_qty, status
            FROM tradefriend_trades
            WHERE UPPER(status) IN ('OPEN', 'PARTIAL')
            ORDER BY id DESC
            """
        )

    def fetch_ready_trades(self):
        return self._fetch(
            "tradefriend_trades.db",
            """
            SELECT id, symbol, side,
                   COALESCE(planned_entry, entry) AS planned_entry,
                   status
            FROM tradefriend_trades
            WHERE UPPER(status) = 'READY'
            ORDER BY id DESC
            """
        )

    def fetch_active_trades(self):
        return self._fetch(
            "tradefriend_trades.db",
            """
            SELECT
                id,
                symbol,
                side,
                entry,
                sl,
                trailing_sl,
                target,
                qty,
                remaining_qty,
                status,
                created_on
            FROM tradefriend_trades
            WHERE UPPER(status) IN ('OPEN', 'PARTIAL')
            ORDER BY id DESC
            """
        )

    def fetch_trade_history(self):
        return self._fetch(
            "tradefriend_trade_history.db",
            """
            SELECT
                id, symbol, entry, exit_price, qty, initial_qty,
                exit_reason, status, entry_day, created_on, closed_on,
                realized_pnl
            FROM tradefriend_trade_history
            ORDER BY id DESC
            LIMIT 500
            """
        )

    def fetch_order_history(self):
        rows = self._fetch(
            "tradefriend_orders.db",
            """
            SELECT
                id, trade_id, broker, broker_order_id,
                leg_type, order_mode, side, qty, filled_qty,
                avg_price, status, rejection_reason, created_on
            FROM tradefriend_orders
            ORDER BY id DESC
            LIMIT 500
            """
        )

        trade_ids = list(dict.fromkeys(
            row.get("trade_id")
            for row in rows
            if row.get("trade_id") is not None
        ))

        symbol_by_trade_id = {}

        if trade_ids:
            placeholders = ", ".join("?" for _ in trade_ids)

            trade_rows = self._fetch(
                "tradefriend_trades.db",
                f"""
                SELECT id, symbol
                FROM tradefriend_trades
                WHERE id IN ({placeholders})
                """,
                tuple(trade_ids)
            )

            symbol_by_trade_id = {
                row["id"]: row.get("symbol")
                for row in trade_rows
            }

            missing_ids = [
                trade_id for trade_id in trade_ids
                if trade_id not in symbol_by_trade_id
            ]

            if missing_ids:
                placeholders = ", ".join("?" for _ in missing_ids)

                history_rows = self._fetch(
                    "tradefriend_trade_history.db",
                    f"""
                    SELECT source_trade_id, symbol
                    FROM tradefriend_trade_history
                    WHERE source_trade_id IN ({placeholders})
                    """,
                    tuple(missing_ids)
                )

                symbol_by_trade_id.update({
                    row["source_trade_id"]: row.get("symbol")
                    for row in history_rows
                })

        for row in rows:
            row["symbol"] = (
                symbol_by_trade_id.get(row.get("trade_id")) or ""
            )

        return rows

    def fetch_stock_master(self):
        return self._fetch(
            "tradefriend_stocmaster.db",
            """
            SELECT
                id, symbol, symbol_name, symbolnameltp,
                is_active, last_ltp_check, created_on
            FROM tradefriend_stocmaster
            ORDER BY symbol
            LIMIT 1000
            """
        )

    def fetch_settings(self):
        return self._one(
            "tradefriend_settings.db",
            """
            SELECT *
            FROM tradefriend_settings
            ORDER BY id DESC
            LIMIT 1
            """
        )

    def fetch_order_configuration(self):
        return self._one(
            "tradefriend_order_config.db",
            """
            SELECT *
            FROM tradefriend_order_config
            ORDER BY id DESC
            LIMIT 1
            """
        )
