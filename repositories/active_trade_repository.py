
from pathlib import Path
import sqlite3


BASE_DIR = Path(__file__).resolve().parents[1]
DB_PATH = BASE_DIR / "dbdata" / "tradefriend_trades.db"


class ActiveTradeRepository:
    """Read-only access to currently open and partially exited trades."""

    def fetch_active_trades(self):
        if not DB_PATH.exists():
            return []

        uri = DB_PATH.resolve().as_uri() + "?mode=ro"

        query = """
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
                realized_pnl,
                status,
                created_on
            FROM tradefriend_trades
            WHERE status IN ('OPEN', 'PARTIAL')
            ORDER BY created_on DESC
        """

        with sqlite3.connect(uri, uri=True, timeout=5) as connection:
            connection.row_factory = sqlite3.Row

            return [
                dict(row)
                for row in connection.execute(query).fetchall()
            ]
