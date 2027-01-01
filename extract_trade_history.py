
import sqlite3
from pathlib import Path

from config.paths import TRADES_DB, SETTINGS_DB

output = Path("reports/output/trade_entry_exit_reconciliation.txt")
output.parent.mkdir(parents=True, exist_ok=True)

with output.open("w", encoding="utf-8") as f:
    for label, db_path in [
        ("TRADES DATABASE", TRADES_DB),
        ("SETTINGS DATABASE", SETTINGS_DB),
    ]:
        f.write(f"\n{'=' * 70}\n{label}\n{db_path}\n{'=' * 70}\n")

        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row

        tables = conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' ORDER BY name"
        ).fetchall()

        for item in tables:
            table = item["name"]

            if not any(
                word in table.lower()
                for word in ("trade", "order", "fill", "capital")
            ):
                continue

            f.write(f"\n\n--- TABLE: {table} ---\n")

            schema = conn.execute(
                "SELECT sql FROM sqlite_master "
                "WHERE type='table' AND name=?",
                (table,),
            ).fetchone()

            f.write(str(schema["sql"]) + "\n\n")

            rows = conn.execute(
                f'SELECT * FROM "{table}" LIMIT 500'
            ).fetchall()

            for row in rows:
                f.write(str(dict(row)) + "\n")

            f.write(f"ROWS EXTRACTED: {len(rows)}\n")

        conn.close()

print(f"Extraction completed: {output.resolve()}")
