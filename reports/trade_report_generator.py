from config.paths import REPORT_OUTPUT_DIR
from reports.pdf_base import PDFBase


class TradeReportGenerator:

    def generate(self, trades, report_date):
        if not trades:
            return None

        rows = [
            [
                str(row.get("symbol", "")),
                str(row.get("side", "")),
                str(row.get("entry", "")),
                str(row.get("exit_price", "")),
                str(row.get("qty", "")),
                str(row.get("status", "")),
            ]
            for row in trades
        ]

        filename = (
            REPORT_OUTPUT_DIR / f"trade_report_{report_date}.pdf"
        )

        return PDFBase().build(
            filename=filename,
            title=f"Trade History Report | {report_date}",
            headers=[
                "Symbol", "Side", "Entry",
                "Exit", "Quantity", "Status",
            ],
            rows=rows,
            landscape_mode=True,
        )