"""Persistence for PAPER-only daily missed-entry shadow observations."""

import sqlite3
from contextlib import closing
from datetime import datetime, time
from zoneinfo import ZoneInfo

from config.paths import TRADES_DB
from utils.logger import get_logger


class MissedEntryRepository:
    """Store daily shadow state and append-only LTP observations."""

    STATE_TABLE = "missed_entry_daily_state"
    OBSERVATION_TABLE = "missed_entry_observations"
    IST = ZoneInfo("Asia/Kolkata")

    def __init__(self, db_path=None):
        self.db_path = str(db_path or TRADES_DB)
        self.logger = get_logger(__name__)
        self._ensure_tables()

    def _connect(self):
        connection = sqlite3.connect(self.db_path, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 10000")
        return connection

    @staticmethod
    def _timestamp(value=None):
        if value is None:
            value = datetime.now(MissedEntryRepository.IST)
        if value.tzinfo is None:
            value = value.replace(tzinfo=MissedEntryRepository.IST)
        else:
            value = value.astimezone(MissedEntryRepository.IST)
        return value.isoformat(timespec="microseconds")

    def _ensure_tables(self):
        with closing(self._connect()) as connection:
            with connection:
                connection.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS {self.STATE_TABLE} (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        trade_id INTEGER NOT NULL,
                        swing_plan_id INTEGER NOT NULL,
                        symbol TEXT NOT NULL,
                        trading_date TEXT NOT NULL,
                        planned_entry REAL NOT NULL,
                        maximum_permitted_entry REAL NOT NULL,
                        missed_above_range INTEGER NOT NULL DEFAULT 0
                            CHECK (missed_above_range IN (0, 1)),
                        max_ltp_observed REAL,
                        last_ltp REAL,
                        first_missed_at TEXT,
                        last_valid_observed_at TEXT,
                        last_checked_at TEXT,
                        observation_count INTEGER NOT NULL DEFAULT 0,
                        data_gap_count INTEGER NOT NULL DEFAULT 0,
                        status TEXT NOT NULL DEFAULT 'ACTIVE',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        UNIQUE (trade_id, trading_date)
                    )
                    """
                )
                connection.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS {self.OBSERVATION_TABLE} (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        session_id INTEGER NOT NULL,
                        trade_id INTEGER NOT NULL,
                        swing_plan_id INTEGER NOT NULL,
                        observed_at TEXT NOT NULL,
                        ltp REAL,
                        observation_type TEXT NOT NULL,
                        data_quality TEXT NOT NULL,
                        data_quality_reason TEXT,
                        event_key TEXT NOT NULL UNIQUE,
                        FOREIGN KEY (session_id)
                            REFERENCES {self.STATE_TABLE}(id)
                    )
                    """
                )
                connection.execute(
                    f"""
                    CREATE INDEX IF NOT EXISTS
                    idx_missed_entry_observations_session_time
                    ON {self.OBSERVATION_TABLE} (session_id, observed_at)
                    """
                )
                connection.execute(
                    f"""
                    CREATE INDEX IF NOT EXISTS
                    idx_missed_entry_observations_trade_date_time
                    ON {self.OBSERVATION_TABLE}
                    (trade_id, observed_at)
                    """
                )
                connection.execute(
                    f"""
                    CREATE INDEX IF NOT EXISTS
                    idx_missed_entry_state_trade_date
                    ON {self.STATE_TABLE} (trade_id, trading_date)
                    """
                )

    def observe(
        self,
        *,
        trade_id,
        swing_plan_id,
        symbol,
        trading_date,
        planned_entry,
        maximum_permitted_entry,
        ltp=None,
        observed_at=None,
        data_quality="VALID",
        data_quality_reason=None,
        observation_type=None,
        event_key=None,
    ):
        """Atomically update the daily summary and optionally append history."""
        timestamp = self._timestamp(observed_at)
        quality = str(data_quality or "UNKNOWN").strip().upper()
        symbol = str(symbol or "").strip().upper()
        trading_date = str(trading_date)
        trade_id = int(trade_id)
        swing_plan_id = int(swing_plan_id)
        planned_entry = float(planned_entry)
        maximum_permitted_entry = float(maximum_permitted_entry)
        valid_ltp = None if ltp is None else float(ltp)

        with closing(self._connect()) as connection:
            with connection:
                row = connection.execute(
                    f"""
                    SELECT * FROM {self.STATE_TABLE}
                    WHERE trade_id = ? AND trading_date = ?
                    """,
                    (trade_id, trading_date),
                ).fetchone()

                if row is None:
                    cursor = connection.execute(
                        f"""
                        INSERT INTO {self.STATE_TABLE} (
                            trade_id, swing_plan_id, symbol, trading_date,
                            planned_entry, maximum_permitted_entry,
                            created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            trade_id,
                            swing_plan_id,
                            symbol,
                            trading_date,
                            planned_entry,
                            maximum_permitted_entry,
                            timestamp,
                            timestamp,
                        ),
                    )
                    session_id = cursor.lastrowid
                    row = connection.execute(
                        f"SELECT * FROM {self.STATE_TABLE} WHERE id = ?",
                        (session_id,),
                    ).fetchone()
                else:
                    session_id = row["id"]
                    if (
                        int(row["swing_plan_id"]) != swing_plan_id
                        or str(row["symbol"]).upper() != symbol
                    ):
                        raise ValueError(
                            "Existing missed-entry session identity does not "
                            "match the supplied trade and swing plan."
                        )
                    connection.execute(
                        f"""
                        UPDATE {self.STATE_TABLE}
                        SET last_checked_at = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (timestamp, timestamp, session_id),
                    )

                inserted = False
                if quality == "VALID" and valid_ltp is not None:
                    prior = connection.execute(
                        f"SELECT * FROM {self.STATE_TABLE} WHERE id = ?",
                        (session_id,),
                    ).fetchone()
                    prior_ltp = prior["last_ltp"]
                    missed = bool(valid_ltp > maximum_permitted_entry)
                    first_missed_at = prior["first_missed_at"]
                    if missed and not first_missed_at:
                        first_missed_at = timestamp

                    max_ltp = prior["max_ltp_observed"]
                    if max_ltp is None or valid_ltp > float(max_ltp):
                        max_ltp = valid_ltp

                    changed = (
                        prior_ltp is None
                        or abs(float(prior_ltp) - valid_ltp) >= 0.01
                    )
                    crossed = (
                        prior_ltp is None
                        or (
                            float(prior_ltp) <= maximum_permitted_entry
                            < valid_ltp
                        )
                        or (
                            float(prior_ltp) > maximum_permitted_entry
                            >= valid_ltp
                        )
                        or (
                            float(prior_ltp) < planned_entry <= valid_ltp
                        )
                        or (
                            float(prior_ltp) >= planned_entry > valid_ltp
                        )
                    )
                    last_observation = prior["last_valid_observed_at"]
                    heartbeat = True
                    if last_observation:
                        try:
                            previous_time = datetime.fromisoformat(
                                last_observation
                            )
                            current_time = datetime.fromisoformat(timestamp)
                            heartbeat = (
                                current_time - previous_time
                            ).total_seconds() >= 300
                        except ValueError:
                            heartbeat = True

                    if observation_type is None:
                        if crossed and missed:
                            observation_type = "MISSED_ABOVE_RANGE"
                        elif crossed:
                            observation_type = "BOUNDARY_CROSS"
                        elif changed:
                            observation_type = "PRICE_CHANGE"
                        elif heartbeat:
                            observation_type = "HEARTBEAT"

                    connection.execute(
                        f"""
                        UPDATE {self.STATE_TABLE}
                        SET missed_above_range = CASE
                                WHEN missed_above_range = 1 OR ? = 1
                                THEN 1 ELSE 0 END,
                            max_ltp_observed = ?,
                            last_ltp = ?,
                            first_missed_at = ?,
                            last_valid_observed_at = ?,
                            last_checked_at = ?,
                            observation_count = observation_count + ?,
                            status = CASE
                                WHEN ? = 1 THEN 'MISSED_ENTRY'
                                WHEN status = 'CLOSED_EOD' THEN 'ACTIVE'
                                ELSE status END,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            int(missed),
                            max_ltp,
                            valid_ltp,
                            first_missed_at,
                            timestamp,
                            timestamp,
                            1 if observation_type else 0,
                            int(missed),
                            timestamp,
                            session_id,
                        ),
                    )
                else:
                    connection.execute(
                        f"""
                        UPDATE {self.STATE_TABLE}
                        SET data_gap_count = data_gap_count + 1,
                            last_checked_at = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (timestamp, timestamp, session_id),
                    )
                    observation_type = observation_type or "DATA_GAP"

                if event_key is None:
                    value = "" if valid_ltp is None else f"{valid_ltp:.8f}"
                    event_key = "|".join(
                        (
                            str(session_id),
                            timestamp,
                            str(observation_type or "DATA_GAP"),
                            quality,
                            value,
                        )
                    )

                if observation_type:
                    cursor = connection.execute(
                        f"""
                        INSERT OR IGNORE INTO {self.OBSERVATION_TABLE} (
                            session_id, trade_id, swing_plan_id, observed_at,
                            ltp, observation_type, data_quality,
                            data_quality_reason, event_key
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            session_id,
                            trade_id,
                            swing_plan_id,
                            timestamp,
                            valid_ltp,
                            observation_type,
                            quality,
                            data_quality_reason,
                            event_key,
                        ),
                    )
                    inserted = cursor.rowcount == 1

                    if not inserted:
                        if quality == "VALID" and observation_type:
                            connection.execute(
                                f"""
                                UPDATE {self.STATE_TABLE}
                                SET observation_count = CASE
                                    WHEN observation_count > 0
                                    THEN observation_count - 1
                                    ELSE 0 END
                                WHERE id = ?
                                """,
                                (session_id,),
                            )
                        elif quality != "VALID":
                            connection.execute(
                                f"""
                                UPDATE {self.STATE_TABLE}
                                SET data_gap_count = CASE
                                    WHEN data_gap_count > 0
                                    THEN data_gap_count - 1
                                    ELSE 0 END
                                WHERE id = ?
                                """,
                                (session_id,),
                            )

                return {
                    "session_id": session_id,
                    "observation_inserted": inserted,
                    "observation_type": observation_type,
                    "missed_above_range": bool(
                        valid_ltp is not None
                        and valid_ltp > maximum_permitted_entry
                    ),
                }

    def close_eod(self, trading_date, *, now=None):
        """Close active sessions at/after market close or for prior dates."""
        timestamp = self._timestamp(now)
        local_now = datetime.fromisoformat(timestamp)
        current_date = local_now.date().isoformat()
        close_today = local_now.time() >= time(15, 30)
        with closing(self._connect()) as connection:
            with connection:
                connection.execute(
                    f"""
                    UPDATE {self.STATE_TABLE}
                    SET status = 'CLOSED_EOD', updated_at = ?
                    WHERE status IN ('ACTIVE', 'MISSED_ENTRY')
                      AND (
                        trading_date < ?
                        OR (trading_date = ? AND ? = 1)
                      )
                    """,
                    (
                        timestamp,
                        current_date,
                        current_date,
                        int(close_today),
                    ),
                )

    def close(self):
        return None
