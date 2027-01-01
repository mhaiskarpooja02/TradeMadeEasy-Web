
import csv
import json
import re
import sqlite3
from pathlib import Path

from config.paths import STOCK_MASTER_DB
from utils.logger import get_logger


logger = get_logger(__name__)


class StockRepository:

    TABLE = "tradefriend_stocmaster"

    def __init__(self, db_path=STOCK_MASTER_DB, read_only=False):
        self.db_path = str(db_path)
        if read_only:
            database_uri = Path(self.db_path).resolve().as_uri()
            self.connection = sqlite3.connect(
                f"{database_uri}?mode=ro",
                timeout=30,
                uri=True,
            )
        else:
            self.connection = sqlite3.connect(
                self.db_path,
                timeout=30,
            )
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA busy_timeout = 5000")

        self._validate_table()
        if not read_only:
            self._ensure_nifty500_column()

    def _ensure_nifty500_column(self):
        columns = {
            row[1]
            for row in self.connection.execute(
                f"PRAGMA table_info({self.TABLE})"
            ).fetchall()
        }

        if "is_nifty500" not in columns:
            with self.connection:
                self.connection.execute(
                    f"ALTER TABLE {self.TABLE} "
                    "ADD COLUMN is_nifty500 INTEGER NOT NULL DEFAULT 0"
                )

    @staticmethod
    def _normalize_nse_symbol(value):
        symbol = str(value or "").strip().upper()

        if not symbol:
            return None

        if not re.fullmatch(r"[A-Z0-9][A-Z0-9&.\-]*", symbol):
            return None

        return symbol

    @classmethod
    def _normalize_master_symbol(cls, value):
        symbol = cls._normalize_nse_symbol(value)
        if not symbol:
            return None

        if symbol.startswith("NSE:"):
            symbol = symbol[4:]

        for suffix in ("-EQ", "-BE", "-RR", "_EQ", "_BE", "_RR", ".NS"):
            if symbol.endswith(suffix):
                return symbol[:-len(suffix)]

        return symbol

    @classmethod
    def parse_nifty500_csv(cls, csv_path):
        """Parse an NSE constituent CSV and return a validation report."""
        csv_path = str(csv_path)
        parsed_rows = []

        with open(csv_path, "r", encoding="utf-8-sig", newline="") as file:
            reader = csv.reader(file)
            headers = next(reader, None)
            if headers is None:
                raise ValueError("Nifty 500 CSV is empty.")

            symbol_columns = [
                index
                for index, header in enumerate(headers)
                if str(header or "").strip().casefold() == "symbol"
            ]
            if not symbol_columns:
                raise ValueError(
                    "Nifty 500 CSV must contain a Symbol column."
                )
            if len(symbol_columns) > 1:
                raise ValueError(
                    "Nifty 500 CSV contains multiple Symbol columns."
                )
            symbol_index = symbol_columns[0]
            header_indexes = {
                str(header or "").strip().casefold(): index
                for index, header in enumerate(headers)
            }
            series_index = header_indexes.get("series")
            isin_index = next((
                header_indexes[name]
                for name in ("isin code", "isin number", "isin")
                if name in header_indexes
            ), None)
            company_index = next((
                header_indexes[name]
                for name in ("company name", "name of company")
                if name in header_indexes
            ), None)

            for row_number, values in enumerate(reader, start=2):
                raw_value = (
                    values[symbol_index]
                    if symbol_index < len(values) else None
                )
                symbol = cls._normalize_nse_symbol(raw_value)
                def field(index):
                    if index is None or index >= len(values):
                        return ""
                    return str(values[index] or "").strip()

                parsed_rows.append({
                    "row": row_number,
                    "raw_symbol": raw_value,
                    "symbol": symbol,
                    "series": field(series_index).upper(),
                    "isin": field(isin_index).upper(),
                    "company_name": field(company_index),
                })

        counts = {}
        for row in parsed_rows:
            symbol = row["symbol"]
            if symbol:
                counts[symbol] = counts.get(symbol, 0) + 1

        invalid_rows = []
        for row in parsed_rows:
            raw_value = row["raw_symbol"]
            symbol = row["symbol"]
            if symbol:
                continue

            invalid_rows.append({
                "row": row["row"],
                "value": raw_value,
                "reason": "blank" if not str(raw_value or "").strip()
                else "invalid_symbol",
            })

        duplicate_symbols = {
            symbol: count
            for symbol, count in sorted(counts.items())
            if count > 1
        }

        return {
            "csv_path": csv_path,
            "total_csv_rows": len(parsed_rows),
            "unique_valid_symbols": sorted(counts),
            "unique_valid_symbol_count": len(counts),
            "constituents": [row for row in parsed_rows if row["symbol"]],
            "duplicate_symbols": duplicate_symbols,
            "invalid_rows": invalid_rows,
            "blank_symbol_row_count": sum(
                row["reason"] == "blank" for row in invalid_rows
            ),
            "invalid_symbol_row_count": sum(
                row["reason"] == "invalid_symbol" for row in invalid_rows
            ),
        }

    def import_nifty500_membership(self, csv_path):
        """Idempotently update membership for existing stock master rows."""
        report = self.parse_nifty500_csv(csv_path)
        constituents = set(report["unique_valid_symbols"])
        master_rows = self.connection.execute(
            f"""
            SELECT id, symbol, symbol_name, symbolnameltp, is_active
            FROM {self.TABLE}
            ORDER BY id
            """
        ).fetchall()

        rows_by_nse_symbol = {}
        for row in master_rows:
            for value in (
                row["symbol"], row["symbol_name"], row["symbolnameltp"]
            ):
                symbol = self._normalize_master_symbol(value)
                if symbol in constituents:
                    rows_by_nse_symbol.setdefault(symbol, {})[row["id"]] = row

        matched = constituents & set(rows_by_nse_symbol)
        missing = constituents - set(rows_by_nse_symbol)
        ambiguous = {
            symbol: [row["symbol"] for row in rows_by_nse_symbol[symbol].values()]
            for symbol in sorted(matched)
            if len(rows_by_nse_symbol[symbol]) > 1
        }

        report.update({
            "matched_symbols": sorted(matched),
            "matched_symbol_count": len(matched),
            "missing_master_symbols": sorted(missing),
            "missing_master_symbol_count": len(missing),
            "ambiguous_master_matches": ambiguous,
            "master_symbol_count": len({
                self._normalize_nse_symbol(row["symbol_name"])
                for row in master_rows
                if self._normalize_nse_symbol(row["symbol_name"])
            }),
            "master_record_count": len(master_rows),
            "matched_master_record_count": sum(
                len(rows_by_nse_symbol[symbol]) for symbol in matched
            ),
            "matched_active_master_record_count": sum(
                1
                for symbol in matched
                for row in rows_by_nse_symbol[symbol].values()
                if row["is_active"] == 1
            ),
            "matched_inactive_master_record_count": sum(
                1
                for symbol in matched
                for row in rows_by_nse_symbol[symbol].values()
                if row["is_active"] != 1
            ),
        })

        if ambiguous:
            report["membership_updated"] = False
            report["updated_master_record_count"] = 0
            report["master_symbols_marked_nifty500"] = []
            report["master_symbols_outside_nifty500"] = []
            return report

        matched_ids = {
            candidate["id"]
            for symbol in matched
            for candidate in rows_by_nse_symbol[symbol].values()
        }
        membership_updates = [
            (1 if row["id"] in matched_ids else 0, row["id"])
            for row in master_rows
        ]

        with self.connection:
            cursor = self.connection.executemany(
                f"""
                UPDATE {self.TABLE}
                SET is_nifty500 = ?
                WHERE id = ?
                  AND (is_nifty500 IS NULL OR is_nifty500 != ?)
                """,
                [
                    (membership, row_id, membership)
                    for membership, row_id in membership_updates
                ],
            )

        report["membership_updated"] = True
        report["updated_master_record_count"] = cursor.rowcount
        report["master_symbols_marked_nifty500"] = sorted(matched)
        report["master_symbols_outside_nifty500"] = sorted(
            set(rows_by_nse_symbol) - constituents
        )
        report["master_symbols_marked_nifty500_count"] = len(matched)
        report["master_symbols_outside_nifty500_count"] = len(
            report["master_symbols_outside_nifty500"]
        )
        return report

    def import_nifty500_instruments(self, csv_path, instrument_master_path):
        """Validate an Angel One master and persist the complete Nifty 500."""
        report = self.parse_nifty500_csv(csv_path)
        constituents = report["constituents"]
        errors = []

        if report["total_csv_rows"] != 500:
            errors.append(
                f"Expected 500 CSV rows, found {report['total_csv_rows']}."
            )
        if report["unique_valid_symbol_count"] != 500:
            errors.append(
                "Expected 500 unique valid symbols, found "
                f"{report['unique_valid_symbol_count']}."
            )
        if report["duplicate_symbols"]:
            errors.append("The CSV contains duplicate constituent symbols.")
        if report["invalid_rows"]:
            errors.append("The CSV contains blank or invalid symbols.")

        for row in constituents:
            if not row["series"]:
                errors.append(f"Missing series at CSV row {row['row']}.")
            if not re.fullmatch(r"[A-Z]{2}[A-Z0-9]{10}", row["isin"]):
                errors.append(f"Invalid or missing ISIN at CSV row {row['row']}.")

        if errors:
            raise ValueError("Invalid Nifty 500 CSV: " + " ".join(errors))

        with open(
            instrument_master_path,
            "r",
            encoding="utf-8-sig",
        ) as file:
            instrument_rows = json.load(file)

        if not isinstance(instrument_rows, list):
            raise ValueError("Angel One instrument master must be a JSON list.")

        source_by_symbol = {}
        for row in instrument_rows:
            if not isinstance(row, dict):
                continue
            if str(row.get("exch_seg") or "").strip().upper() not in {
                "NSE", "NSE_CM"
            }:
                continue
            symbol = str(row.get("symbol") or "").strip().upper()
            if symbol:
                source_by_symbol.setdefault(symbol, []).append(row)

        instruments = {}
        source_duplicates = []
        for constituent in constituents:
            symbol = constituent["symbol"]
            canonical_symbol = f"{symbol}-{constituent['series']}"
            candidates = source_by_symbol.get(canonical_symbol, [])
            unique_candidates = {}
            for row in candidates:
                token = str(row.get("token") or "").strip()
                name = str(row.get("name") or "").strip()
                if not token.isdigit() or not name:
                    continue
                unique_candidates[(canonical_symbol, token, name)] = row

            if len(unique_candidates) != 1:
                errors.append(
                    f"{symbol}: expected one valid NSE instrument for "
                    f"{canonical_symbol}, found {len(unique_candidates)}."
                )
                continue

            source_key, source = next(iter(unique_candidates.items()))
            if len(candidates) > 1:
                source_duplicates.append({
                    "symbol": symbol,
                    "records": len(candidates),
                    "unique_identity": source_key,
                })
            instruments[symbol] = {
                "symbol": canonical_symbol,
                "symbol_name": str(source["name"]).strip(),
                "token": source_key[1],
                "symbolnameltp": canonical_symbol.replace("-", "_"),
                "series": constituent["series"],
                "isin": constituent["isin"],
            }

        tokens = [row["token"] for row in instruments.values()]
        if len(tokens) != len(set(tokens)):
            errors.append("Angel One token collision exists in the Nifty 500.")
        if errors:
            raise ValueError(
                "Invalid Angel One instrument master: " + " ".join(errors)
            )

        current_rows = self.connection.execute(
            f"SELECT * FROM {self.TABLE} ORDER BY id"
        ).fetchall()
        rows_by_constituent = {}
        for row in current_rows:
            identities = {
                self._normalize_master_symbol(row["symbol"]),
                self._normalize_master_symbol(row["symbol_name"]),
                self._normalize_master_symbol(row["symbolnameltp"]),
            }
            for symbol in identities & set(instruments):
                rows_by_constituent.setdefault(symbol, {})[row["id"]] = row

        ambiguous = {
            symbol: [row["symbol"] for row in rows.values()]
            for symbol, rows in rows_by_constituent.items()
            if len(rows) != 1
        }
        if ambiguous:
            raise ValueError(f"Ambiguous existing Stock Master matches: {ambiguous}")

        matched_symbols = set(rows_by_constituent)
        missing_symbols = set(instruments) - matched_symbols
        target_symbols = set(instruments)
        updates = []
        for symbol in sorted(matched_symbols):
            old = next(iter(rows_by_constituent[symbol].values()))
            new = instruments[symbol]
            changes = {}
            if old["symbol"] != new["symbol"]:
                changes["symbol"] = new["symbol"]
                changes["symbolnameltp"] = new["symbolnameltp"]
            if str(old["token"]) != new["token"]:
                changes["token"] = new["token"]
            if changes:
                updates.append((symbol, old["id"], changes))

        # Check planned canonical symbol changes against the unique key.
        current_by_symbol = {row["symbol"]: row["id"] for row in current_rows}
        for symbol, row_id, changes in updates:
            new_symbol = changes.get("symbol")
            if new_symbol and new_symbol in current_by_symbol:
                if current_by_symbol[new_symbol] != row_id:
                    raise ValueError(
                        f"Canonical symbol {new_symbol} belongs to another "
                        "Stock Master record."
                    )

        before_count = len(current_rows)
        before_flags = {row["id"]: row["is_nifty500"] for row in current_rows}
        existing_member_ids = {
            next(iter(rows.values()))["id"]
            for rows in rows_by_constituent.values()
        }
        inserted_symbols = []
        changed_flags = 0

        with self.connection:
            for symbol, row_id, changes in updates:
                assignments = ", ".join(f"{column} = ?" for column in changes)
                self.connection.execute(
                    f"""
                    UPDATE {self.TABLE}
                    SET {assignments}, updated_on = CURRENT_TIMESTAMP
                    WHERE id = ?
                    """,
                    (*changes.values(), row_id),
                )

            for symbol in sorted(missing_symbols):
                source = instruments[symbol]
                self.connection.execute(
                    f"""
                    INSERT INTO {self.TABLE} (
                        symbol, symbol_name, token, symbolnameltp,
                        is_active, is_nifty500, created_on, updated_on
                    ) VALUES (?, ?, ?, ?, 1, 1,
                              CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                    """,
                    (
                        source["symbol"], source["symbol_name"],
                        source["token"], source["symbolnameltp"],
                    ),
                )
                inserted_symbols.append(symbol)

            membership_rows = self.connection.execute(
                f"SELECT id, symbol, symbol_name, symbolnameltp "
                f"FROM {self.TABLE} ORDER BY id"
            ).fetchall()
            member_ids = set(existing_member_ids)
            for row in membership_rows:
                if self._normalize_master_symbol(row["symbol"]) in inserted_symbols:
                    member_ids.add(row["id"])

            for row in membership_rows:
                desired = 1 if row["id"] in member_ids else 0
                self.connection.execute(
                    f"""
                    UPDATE {self.TABLE}
                    SET is_nifty500 = ?
                    WHERE id = ?
                      AND (is_nifty500 IS NULL OR is_nifty500 != ?)
                    """,
                    (desired, row["id"], desired),
                )

            all_rows = self.connection.execute(
                f"SELECT id, symbol, symbol_name, symbolnameltp, token, "
                f"is_active, is_nifty500 FROM {self.TABLE} ORDER BY id"
            ).fetchall()
            verified = {}
            for row in all_rows:
                identities = {
                    self._normalize_master_symbol(row["symbol"]),
                    self._normalize_master_symbol(row["symbol_name"]),
                    self._normalize_master_symbol(row["symbolnameltp"]),
                }
                for symbol in identities & target_symbols:
                    verified.setdefault(symbol, []).append(row)

            failures = []
            for symbol, source in instruments.items():
                rows = verified.get(symbol, [])
                if len(rows) != 1:
                    failures.append(f"{symbol}: found {len(rows)} Stock Master rows")
                    continue
                row = rows[0]
                if (
                    row["symbol"] != source["symbol"]
                    or str(row["token"]) != source["token"]
                    or row["is_nifty500"] != 1
                ):
                    failures.append(f"{symbol}: persisted identity/membership mismatch")

            count_nifty = self.connection.execute(
                f"SELECT COUNT(*) FROM {self.TABLE} WHERE is_nifty500 = 1"
            ).fetchone()[0]
            distinct_nifty_symbols = self.connection.execute(
                f"""SELECT COUNT(DISTINCT symbol) FROM {self.TABLE}
                    WHERE is_nifty500 = 1"""
            ).fetchone()[0]
            active_nifty = self.connection.execute(
                f"""SELECT COUNT(*) FROM {self.TABLE}
                    WHERE is_nifty500 = 1 AND is_active = 1"""
            ).fetchone()[0]
            if count_nifty != 500:
                failures.append(f"Expected 500 Nifty members, found {count_nifty}.")
            if distinct_nifty_symbols != 500:
                failures.append(
                    "Expected 500 distinct Stock Master symbols, found "
                    f"{distinct_nifty_symbols}."
                )
            if active_nifty != 500:
                failures.append(
                    f"Expected 500 active Nifty members, found {active_nifty}."
                )
            if len(all_rows) != before_count + len(inserted_symbols):
                failures.append("Unexpected Stock Master row-count change.")
            if failures:
                raise RuntimeError("Nifty 500 verification failed: " + "; ".join(failures))

            changed_flags = sum(
                1
                for row in all_rows
                if row["id"] in before_flags
                and before_flags[row["id"]] != row["is_nifty500"]
            )

        return {
            "csv_rows": report["total_csv_rows"],
            "unique_constituents": len(instruments),
            "source_instrument_rows": len(instrument_rows),
            "source_duplicate_symbols": source_duplicates,
            "matched_existing_records": len(matched_symbols),
            "inserted_records": len(inserted_symbols),
            "inserted_symbols": inserted_symbols,
            "updated_existing_records": [
                {"symbol": symbol, "fields": sorted(changes)}
                for symbol, _, changes in updates
            ],
            "membership_flags_changed": changed_flags,
            "stock_master_rows_before": before_count,
            "stock_master_rows_after": before_count + len(inserted_symbols),
            "nifty500_members_after": count_nifty,
            "distinct_nifty500_symbols_after": distinct_nifty_symbols,
            "active_nifty500_members_after": active_nifty,
            "non_nifty500_rows_after": before_count + len(inserted_symbols) - count_nifty,
            "all_tokens_valid_and_unique": len(tokens) == 500,
            "ambiguous_matches": ambiguous,
            "missing_constituents": [],
        }

    def _validate_table(self):
        row = self.connection.execute(
            """
            SELECT name
            FROM sqlite_master
            WHERE type = 'table' AND name = ?
            """,
            (self.TABLE,),
        ).fetchone()

        if row is None:
            self.connection.close()
            self.connection = None
            raise RuntimeError(
                f"Required table '{self.TABLE}' not found "
                f"in {self.db_path}"
            )


    def upsert_from_csv(self, row):
        """Insert or update one stock-master record from CSV data."""

        symbol = str(row.get("symbolName") or "").strip()
        token = str(row.get("token") or "").strip()

        symbol_name = str(
            row.get("name") or row.get("symbolName") or ""
        ).strip()

        trading_symbol = str(
            row.get("symbolnameltp") or symbol
        ).strip()

        if not symbol or not token:
            logger.warning(
                "Skipping invalid stock-master row: %s",
                row,
            )
            return False

        # Normalize CSV active values safely.
        active_value = row.get("active", 0)

        if isinstance(active_value, bool):
            is_active = int(active_value)

        elif isinstance(active_value, (int, float)):
            is_active = int(active_value != 0)

        else:
            normalized_active = str(
                active_value or ""
            ).strip().lower()

            if normalized_active in ("1", "true", "yes", "y"):
                is_active = 1

            elif normalized_active in ("0", "false", "no", "n", ""):
                is_active = 0

            else:
                raise ValueError(
                    f"Invalid active value for {symbol}: "
                    f"{active_value!r}"
                )

        try:
            with self.connection:
                self.connection.execute(
                    """
                    INSERT INTO tradefriend_stocmaster (
                        symbol,
                        symbol_name,
                        token,
                        symbolnameltp,
                        is_active,
                        created_on,
                        updated_on,
                        deactivated_on
                    )
                    VALUES (
                        ?, ?, ?, ?, ?,
                        CURRENT_TIMESTAMP,
                        CURRENT_TIMESTAMP,
                        CASE WHEN ? = 0
                             THEN CURRENT_TIMESTAMP
                             ELSE NULL END
                    )
                    ON CONFLICT(symbol) DO UPDATE SET
                        symbol_name = excluded.symbol_name,
                        token = excluded.token,
                        symbolnameltp = excluded.symbolnameltp,
                        is_active = excluded.is_active,
                        updated_on = CURRENT_TIMESTAMP,
                        deactivated_on =
                            CASE WHEN excluded.is_active = 0
                                 THEN CURRENT_TIMESTAMP
                                 ELSE NULL END
                    """,
                    (
                        symbol,
                        symbol_name,
                        token,
                        trading_symbol,
                        is_active,
                        is_active,
                    ),
                )

            return True

        except sqlite3.Error:
            logger.exception(
                "Failed to update stock master for %s",
                symbol,
            )
            raise

    def get_active_symbols(self):
        rows = self.connection.execute(
            """
            SELECT
                symbol,
                symbolnameltp AS trading_symbol,
                token
            FROM tradefriend_stocmaster
            WHERE is_active = 1
            ORDER BY symbol
            """
        ).fetchall()

        return [dict(row) for row in rows]

    def get_active_nifty500_symbols(self):
        rows = self.connection.execute(
            f"""
            SELECT
                symbol,
                symbolnameltp AS trading_symbol,
                token
            FROM {self.TABLE}
            WHERE is_active = 1
              AND is_nifty500 = 1
            ORDER BY symbol
            """
        ).fetchall()

        return [dict(row) for row in rows]

    def get_active_symbol(self, symbol):
        row = self.connection.execute(
            """
            SELECT
                symbol,
                symbol_name,
                symbolnameltp,
                symbolnameltp AS trading_symbol,
                token
            FROM tradefriend_stocmaster
            WHERE symbol = ? AND is_active = 1
            LIMIT 1
            """,
            (symbol.strip(),),
        ).fetchone()

        return dict(row) if row else None

    def get_stats(self):
        row = self.connection.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN is_active = 1 THEN 1 ELSE 0 END)
                    AS active,
                SUM(CASE WHEN is_active = 0 THEN 1 ELSE 0 END)
                    AS inactive
            FROM tradefriend_stocmaster
            """
        ).fetchone()

        return {
            "total": row["total"] or 0,
            "active": row["active"] or 0,
            "inactive": row["inactive"] or 0,
        }

    def close(self):
        if self.connection:
            self.connection.close()
            self.connection = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()
