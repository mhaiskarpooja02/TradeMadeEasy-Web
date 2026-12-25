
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

        scan_date = generated_at.strftime("%d %B %Y")
        folder_date = generated_at.strftime("%Y-%m-%d")
        timestamp = generated_at.strftime("%H-%M-%S")

        output_dir = REPORT_OUTPUT_DIR / folder_date
        output_dir.mkdir(parents=True, exist_ok=True)

        filename = output_dir / f"daily_scan_{timestamp}.pdf"

        results = summary.get("results", [])

        scan_status = summary.get(
            "scan_status",
            summary.get("status", "UNKNOWN"),
        )

        # Main summary metrics.
        metrics = [
            ("Qualified Opportunities", summary.get("scanned", len(results))),
            ("Total Stocks Scanned", summary.get("total_symbols", 0)),
            ("Skipped", summary.get("skipped", 0)),
            ("Processing Failures", summary.get("failed", 0)),
        ]

        # Additional counts.
        details = [
            ("Eligible Stocks", summary.get("eligible_symbols", 0)),
            ("Watchlist Exclusions", summary.get("excluded_watchlist", 0)),
            ("Active-Trade Exclusions", summary.get("excluded_active_trade", 0)),
            ("Insufficient Data", summary.get("insufficient_data", 0)),
            ("No Signal", summary.get("no_signal", 0)),
        ]

        # Only qualified opportunities appear in this table.
        opportunity_rows = []

        for item in results:
            opportunity_rows.append([
                str(item.get("symbol", "")),
                str(item.get("confidence", item.get("score", ""))),
                str(item.get("entry", "")),
                str(item.get("sl", "")),
                str(item.get("target1", "")),
                str(item.get("rr", "")),
            ])

        system_status = [
            ("Scan", str(scan_status)),
            (
                "Report Generation",
                str(summary.get("report_generation_status", "NOT_AVAILABLE")),
            ),
            (
                "Email",
                str(summary.get("email_status", "NOT_ATTEMPTED")),
            ),
        ]

        failed_count = summary.get("failed", 0)

        diagnostics = (
            f"{failed_count} failed records are excluded from the "
            "opportunity table. Detailed failure information is maintained "
            "separately in the diagnostic output."
        )

        generated_path = PDFBase().build(
            filename=filename,
            title="TradeMadeEasy — Daily Scan Report",
            subtitle=f"{scan_date} | NSE | Eligible active Nifty 500 stocks",
            summary_metrics=metrics,
            summary_details=details,
            headers=[
                "Symbol",
                "Score",
                "Entry",
                "Stop-loss",
                "Target",
                "RR",
            ],
            rows=opportunity_rows,
            system_status=system_status,
            diagnostics=diagnostics,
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

