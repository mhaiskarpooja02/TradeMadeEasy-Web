
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from config.paths import REPORT_OUTPUT_DIR
from reports.pdf_base import PDFBase


IST = ZoneInfo("Asia/Kolkata")


class ScanReportGenerator:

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

        filename = output_dir / f"daily_scan_{timestamp}.pdf"

        rows = []

        scan_status = summary.get(
            "scan_status",
            summary.get("status", "UNKNOWN"),
        )

        summary_fields = [
            ("Scan Status", scan_status),
            ("Total Stocks", summary.get("total_symbols", 0)),
            ("Eligible Stocks", summary.get("eligible_symbols", 0)),
            ("Watchlist Excluded", summary.get("excluded_watchlist", 0)),
            ("Active Trade Excluded", summary.get("excluded_active_trade", 0)),
            ("Qualified Opportunities", summary.get("scanned", 0)),
            ("Skipped Stocks", summary.get("skipped", 0)),
            ("Insufficient Data", summary.get("insufficient_data", 0)),
            ("No Signal", summary.get("no_signal", 0)),
            ("Failed Stocks", summary.get("failed", 0)),
            (
                "Report Generation Status",
                summary.get("report_generation_status", "NOT_AVAILABLE"),
            ),
            (
                "Email Status",
                summary.get("email_status", "NOT_ATTEMPTED"),
            ),
        ]

        for label, value in summary_fields:
            rows.append([
                "SUMMARY",
                label,
                str(value),
                "",
                "",
                "",
                "",
                "",
                "",
            ])

        for item in summary.get("results", []):
            rows.append([
                "OPPORTUNITY",
                str(item.get("symbol", "")),
                str(item.get("strategy", "")),
                str(item.get("confidence", item.get("score", ""))),
                str(item.get("entry", "")),
                str(item.get("sl", "")),
                str(item.get("target1", "")),
                str(item.get("rr", "")),
                "QUALIFIED",
            ])

        for item in summary.get("failed_symbols", []):
            rows.append([
                "FAILED",
                str(item.get("symbol", "")),
                "",
                "",
                "",
                "",
                "",
                "",
                str(item.get("error", "")),
            ])

        generated_path = PDFBase().build(
            filename=filename,
            title=f"Daily Scan Report | {scan_date} {timestamp}",
            headers=[
                "Type",
                "Symbol / Description",
                "Strategy",
                "Score",
                "Entry",
                "SL",
                "Target",
                "RR",
                "Status / Reason",
            ],
            rows=rows,
            landscape_mode=True,
        )

        if not generated_path:
            raise RuntimeError(
                "PDF generation returned an empty file path."
            )

        path = Path(generated_path)

        if not path.is_file() or path.stat().st_size == 0:
            raise RuntimeError(
                f"Daily scan PDF was not created correctly: {path}"
            )

        return str(path)
