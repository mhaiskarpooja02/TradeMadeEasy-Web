from config.paths import PROJECT_ROOT
from reports.pdf_base import PDFBase


class ScanReportGenerator:

    def generate(self, scan_date, rows):
        if not rows:
            return None

        table_rows = [
            [
                str(row.get("symbol", "")),
                str(row.get("strategy", "")),
                str(row.get("score", "")),
                str(row.get("status", "")),
            ]
            for row in rows
        ]

        filename = (
            PROJECT_ROOT / "reports" / "output"
            / f"daily_scan_{scan_date}.pdf"
        )

        return PDFBase().build(
            filename=filename,
            title=f"Daily Scan Report | {scan_date}",
            headers=["Symbol", "Strategy", "Score", "Status"],
            rows=table_rows,
            landscape_mode=True,
        )