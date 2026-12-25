
import sqlite3
from pathlib import Path
from datetime import datetime

BASE_DIR = Path(__file__).resolve().parent.parent
DB_PATH = BASE_DIR / "dbdata" / "tradefriend_algo.db"
OUTPUT_DIR = BASE_DIR / "reports" / "output"
OUTPUT_FILE = OUTPUT_DIR / "watchlist_snapshot.txt"

TABLE_NAME = "tradefriend_watchlist"


def main():
    if not DB_PATH.exists():
        print(f"Database not found: {DB_PATH}")
        return

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row

    try:
        columns = [
            row["name"]
            for row in conn.execute(
                f"PRAGMA table_info({TABLE_NAME})"
            ).fetchall()
        ]

        if not columns:
            print(f"Table not found: {TABLE_NAME}")
            return

        # Identify columns using available table names.
        symbol_col = next(
            (c for c in ["symbol", "stock_symbol", "stock_name", "name"]
             if c in columns), None
        )

        status_col = next(
            (c for c in ["status", "watchlist_status"]
             if c in columns), None
        )

        if not symbol_col or not status_col:
            print("Required stock symbol or status column not found.")
            print("Available columns:", columns)
            return

        extra_cols = []

        for candidate in ["plan_id", "updated_at", "created_at"]:
            if candidate in columns and candidate not in extra_cols:
                extra_cols.append(candidate)

        selected = [symbol_col, status_col] + extra_cols

        query = f"""
            SELECT {", ".join(f'"{c}"' for c in selected)}
            FROM "{TABLE_NAME}"
            ORDER BY "{status_col}", "{symbol_col}"
        """

        records = conn.execute(query).fetchall()

        lines = [
            "TRADEMADEEASY - WATCHLIST SNAPSHOT",
            f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            f"Total records: {len(records)}",
            "-" * 90,
            " | ".join(selected),
            "-" * 90,
        ]

        for record in records:
            values = [
                str(record[col]) if record[col] is not None else "-"
                for col in selected
            ]
            lines.append(" | ".join(values))

        lines.append("-" * 90)

        OUTPUT_FILE.write_text("\n".join(lines), encoding="utf-8")

        print(f"Export completed: {OUTPUT_FILE}")
        print(f"Records exported: {len(records)}")

    finally:
        conn.close()


if __name__ == "__main__":
    main()
