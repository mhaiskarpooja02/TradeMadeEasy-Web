import json
import sqlite3
from contextlib import closing
from pathlib import Path

from config.paths import ALGO_DB


class WorkflowRunRepository:
    """Persist operator initiated workflow state in the existing algo DB."""

    TABLE = "tradefriend_workflow_runs"
    DAILY_SCAN_TABLE = "tradefriend_initial_scan_days"

    def __init__(self, db_path=ALGO_DB):
        self.db_path = str(db_path)
        if not Path(self.db_path).is_file():
            raise RuntimeError(
                f"Algorithm database does not exist: {self.db_path}"
            )

        with closing(self._connect()) as connection:
            with connection:
                connection.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS {self.TABLE} (
                        run_id TEXT PRIMARY KEY,
                        stage TEXT NOT NULL,
                        status TEXT NOT NULL,
                        scan_status TEXT,
                        decision_status TEXT,
                        started_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        payload_json TEXT NOT NULL
                    )
                    """
                )
                connection.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS {self.DAILY_SCAN_TABLE} (
                        trading_date TEXT PRIMARY KEY,
                        run_id TEXT NOT NULL UNIQUE,
                        claimed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                    )
                    """
                )

    def _connect(self):
        connection = sqlite3.connect(self.db_path, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 5000")
        return connection

    def save_run(self, run):
        payload = json.dumps(run, ensure_ascii=False, default=str)
        with closing(self._connect()) as connection:
            with connection:
                connection.execute(
                    f"""
                    INSERT INTO {self.TABLE} (
                        run_id, stage, status, scan_status, decision_status,
                        started_at, updated_at, payload_json
                    ) VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, ?)
                    ON CONFLICT(run_id) DO UPDATE SET
                        status = excluded.status,
                        scan_status = excluded.scan_status,
                        decision_status = excluded.decision_status,
                        updated_at = CURRENT_TIMESTAMP,
                        payload_json = excluded.payload_json
                    """,
                    (
                        run["run_id"],
                        "INITIAL_SCAN",
                        run.get("status", "UNKNOWN"),
                        run.get("scan_status"),
                        run.get("decision_status"),
                        run["started_at"],
                        payload,
                    ),
                )

    def fetch_latest_run(self):
        with closing(self._connect()) as connection:
            row = connection.execute(
                f"""
                SELECT payload_json
                FROM {self.TABLE}
                WHERE stage = 'INITIAL_SCAN'
                ORDER BY started_at DESC, rowid DESC
                LIMIT 1
                """
            ).fetchone()

        return json.loads(row["payload_json"]) if row else None

    def claim_scan_day(self, trading_date, run_id):
        with closing(self._connect()) as connection:
            with connection:
                cursor = connection.execute(
                    f"""
                    INSERT OR IGNORE INTO {self.DAILY_SCAN_TABLE} (
                        trading_date, run_id
                    ) VALUES (?, ?)
                    """,
                    (trading_date, run_id),
                )
                return cursor.rowcount == 1

    def has_scan_for_trading_date(self, trading_date):
        with closing(self._connect()) as connection:
            row = connection.execute(
                f"""
                SELECT 1
                FROM {self.DAILY_SCAN_TABLE}
                WHERE trading_date = ?
                LIMIT 1
                """,
                (trading_date,),
            ).fetchone()
        return row is not None

    def close(self):
        # Connections are scoped to individual repository operations.
        return None
