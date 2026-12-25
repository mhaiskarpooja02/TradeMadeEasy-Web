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

    connection.execute(
        """
        UPDATE tradefriend_watchlist
        SET status = 'APPROVED'
        WHERE UPPER(COALESCE(status, '')) = 'TRIGGERED'
        """
    )
