from datetime import datetime
from zoneinfo import ZoneInfo

from config.paths import REPORT_OUTPUT_DIR
from reports.pdf_base import PDFBase


IST = ZoneInfo("Asia/Kolkata")


class TradeReportGenerator:

    def generate(self, trades, report_date, generated_at=None):

        if not trades:
            return None

        if generated_at is None:
            generated_at = datetime.now(IST)
        elif generated_at.tzinfo is None:
            generated_at = generated_at.replace(tzinfo=IST)
        else:
            generated_at = generated_at.astimezone(IST)

        timestamp = generated_at.strftime("%H-%M-%S")

        output_dir = REPORT_OUTPUT_DIR / str(report_date)
        output_dir.mkdir(parents=True, exist_ok=True)

        filename = (
            output_dir
            / f"trade_history_{timestamp}.pdf"
        )

        rows = [
            [
                str(trade.get("symbol", "")),
                str(trade.get("entry", "")),
                str(trade.get("exit_price", "")),
                str(trade.get("qty", "")),
                str(trade.get("realized_pnl", "")),
                str(trade.get("exit_reason", "")),
                str(trade.get("closed_on", "")),
                str(trade.get("status", "")),
            ]
            for trade in trades
        ]

        return PDFBase().build(
            filename=filename,
            title=f"Completed Trade History | {report_date}",
            headers=[
                "Symbol",
                "Entry",
                "Exit",
                "Quantity",
                "Realized P&L",
                "Exit Reason",
                "Closed On",
                "Status",
            ],
            rows=rows,
            landscape_mode=True,
        )