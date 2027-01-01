def ensure_watchlist_decision_columns(connection):
    columns = {
        row[1]
        for row in connection.execute(
            "PRAGMA table_info(tradefriend_watchlist)"
        ).fetchall()
    }

    if "decision_reason" not in columns:
        connection.execute(
            "ALTER TABLE tradefriend_watchlist ADD COLUMN decision_reason TEXT"
        )
    if "decision_at" not in columns:
        connection.execute(
            "ALTER TABLE tradefriend_watchlist ADD COLUMN decision_at TEXT"
        )
    if "swing_plan_id" not in columns:
        connection.execute(
            "ALTER TABLE tradefriend_watchlist ADD COLUMN swing_plan_id INTEGER"
        )

    connection.execute(
        """
        UPDATE tradefriend_watchlist
        SET status = 'APPROVED'
        WHERE UPPER(COALESCE(status, '')) = 'TRIGGERED'
        """
    )


def migrate_watchlist_setup_history(connection):
    """Migrate the legacy symbol-primary-key table to setup-level history.

    This is an explicit deployment migration, not a repository-constructor
    side effect. Existing rows are copied with their original rowids and all
    nullable legacy swing_plan_id values remain NULL.
    """
    columns = {
        row[1]
        for row in connection.execute(
            "PRAGMA table_info(tradefriend_watchlist)"
        ).fetchall()
    }
    if "id" in columns:
        connection.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS
                ux_watchlist_symbol_swing_plan
            ON tradefriend_watchlist(symbol, swing_plan_id)
            """
        )
        connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_watchlist_swing_plan
            ON tradefriend_watchlist(swing_plan_id)
            """
        )
        return False

    ensure_watchlist_decision_columns(connection)
    connection.execute("ALTER TABLE tradefriend_watchlist RENAME TO tradefriend_watchlist_legacy")
    connection.execute(
        """
        CREATE TABLE tradefriend_watchlist (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT NOT NULL,
            strategy TEXT,
            bias TEXT,
            score INTEGER,
            scanned_on TEXT DEFAULT (datetime('now')),
            status TEXT DEFAULT 'WATCH',
            decision_reason TEXT,
            decision_at TEXT,
            swing_plan_id INTEGER
        )
        """
    )
    connection.execute(
        """
        INSERT INTO tradefriend_watchlist (
            id, symbol, strategy, bias, score, scanned_on, status,
            decision_reason, decision_at, swing_plan_id
        )
        SELECT rowid, symbol, strategy, bias, score, scanned_on, status,
               decision_reason, decision_at, swing_plan_id
        FROM tradefriend_watchlist_legacy
        ORDER BY rowid
        """
    )
    connection.execute("DROP TABLE tradefriend_watchlist_legacy")
    connection.execute(
        """
        CREATE INDEX idx_watchlist_scanned
        ON tradefriend_watchlist(scanned_on)
        """
    )
    connection.execute(
        """
        CREATE INDEX idx_watchlist_status
        ON tradefriend_watchlist(status)
        """
    )
    connection.execute(
        """
        CREATE INDEX idx_watchlist_swing_plan
        ON tradefriend_watchlist(swing_plan_id)
        """
    )
    connection.execute(
        """
        CREATE UNIQUE INDEX ux_watchlist_symbol_swing_plan
        ON tradefriend_watchlist(symbol, swing_plan_id)
        """
    )
    return True
