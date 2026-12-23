
import csv
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo

from config.paths import REPORT_OUTPUT_DIR


IST = ZoneInfo("Asia/Kolkata")


class ScanCSVExporter:

    def generate(self, summary, generated_at=None):

        generated_at = generated_at or datetime.now(IST)

        if generated_at.tzinfo is None:
            generated_at = generated_at.replace(tzinfo=IST)
        else:
            generated_at = generated_at.astimezone(IST)

        scan_date = generated_at.strftime("%Y-%m-%d")
        timestamp = generated_at.strftime("%H-%M-%S")

        output_dir = REPORT_OUTPUT_DIR / scan_date
        output_dir.mkdir(parents=True, exist_ok=True)

        filename = output_dir / f"daily_scan_{timestamp}.csv"

        headers = [
            "Record Type",
            "Symbol",
            "Strategy",
            "Score",
            "Entry",
            "Stop Loss",
            "Target",
            "Risk Reward",
            "Status",
            "Reason",
        ]

        scan_status = summary.get(
            "scan_status",
            summary.get("status", "UNKNOWN"),
        )

        with filename.open(
            "w",
            newline="",
            encoding="utf-8-sig",
        ) as file:

            writer = csv.DictWriter(
                file,
                fieldnames=headers,
            )

            writer.writeheader()

            summary_fields = {
                "Scan Status": scan_status,
                "Total Stocks": summary.get("total_symbols", 0),
                "Eligible Stocks": summary.get("eligible_symbols", 0),
                "Watchlist Excluded": summary.get("excluded_watchlist", 0),
                "Active Trade Excluded": summary.get("excluded_active_trade", 0),
                "Qualified Opportunities": summary.get("scanned", 0),
                "Skipped Stocks": summary.get("skipped", 0),
                "Insufficient Data": summary.get("insufficient_data", 0),
                "No Signal": summary.get("no_signal", 0),
                "Failed Stocks": summary.get("failed", 0),
                "Report Generation Status": summary.get(
                    "report_generation_status", "NOT_AVAILABLE"
                ),
                "Email Status": summary.get(
                    "email_status", "NOT_ATTEMPTED"
                ),
            }

            for label, value in summary_fields.items():
                writer.writerow({
                    "Record Type": "SUMMARY",
                    "Symbol": label,
                    "Status": value,
                })

            for item in summary.get("results", []):
                writer.writerow({
                    "Record Type": "OPPORTUNITY",
                    "Symbol": item.get("symbol", ""),
                    "Strategy": item.get("strategy", ""),
                    "Score": item.get(
                        "confidence",
                        item.get("score", ""),
                    ),
                    "Entry": item.get("entry", ""),
                    "Stop Loss": item.get("sl", ""),
                    "Target": item.get("target1", ""),
                    "Risk Reward": item.get("rr", ""),
                    "Status": "QUALIFIED",
                })

            for item in summary.get("failed_symbols", []):
                writer.writerow({
                    "Record Type": "FAILED",
                    "Symbol": item.get("symbol", ""),
                    "Status": "FAILED",
                    "Reason": item.get("error", ""),
                })

        if not filename.is_file() or filename.stat().st_size == 0:
            raise RuntimeError(
                f"Daily scan CSV was not created correctly: {filename}"
            )

        return str(filename)
