
from datetime import datetime
from zoneinfo import ZoneInfo

from config.paths import REPORT_OUTPUT_DIR
from reports.pdf_base import PDFBase


IST = ZoneInfo("Asia/Kolkata")


class MorningReportGenerator:

    VALID_DECISIONS = ("APPROVED", "REJECTED")

    def __init__(self, mode="PAPER", capital=0):
        self.mode = mode
        self.capital = capital
        self.records = []

    def add(
        self,
        symbol,
        ltp=None,
        entry=None,
        sl=None,
        target=None,
        decision="SKIPPED",
        reason="",
    ):
        self.records.append({
            "symbol": symbol,
            "ltp": ltp,
            "entry": entry,
            "sl": sl,
            "target": target,
            "decision": str(decision).upper(),
            "reason": reason,
        })

    def _filter(self, decision):
        return [
            row for row in self.records
            if row["decision"] == decision
        ]

    def approved(self):
        return self._filter("APPROVED")

    def rejected(self):
        return self._filter("REJECTED")

    def skipped(self):
        return [
            row for row in self.records
            if row["decision"] in ("SKIPPED", "HOLD")
        ]

    def has_approved(self):
        return bool(self.approved())

    def has_rejected(self):
        return bool(self.rejected())

    def has_skipped(self):
        return bool(self.skipped())

    def is_empty(self):
        return not self.records

    def summary(self):
        return {
            "total": len(self.records),
            "approved": len(self.approved()),
            "rejected": len(self.rejected()),
            "skipped": len(self.skipped()),
        }

    def generate(self, decision, scan_date, generated_at=None):

        decision = str(decision).upper()

        if decision not in self.VALID_DECISIONS:
            raise ValueError(
                f"Unsupported morning report decision: {decision}"
            )

        generated_at = generated_at or datetime.now(IST)

        if generated_at.tzinfo is None:
            generated_at = generated_at.replace(tzinfo=IST)
        else:
            generated_at = generated_at.astimezone(IST)

        timestamp = generated_at.strftime("%H-%M-%S")

        output_dir = REPORT_OUTPUT_DIR / scan_date
        output_dir.mkdir(parents=True, exist_ok=True)

        filename = (
            output_dir
            / f"morning_{decision.lower()}_{timestamp}.pdf"
        )

        records = self._filter(decision)

        table_rows = [
            [
                str(row["symbol"] or ""),
                str(row["ltp"] or ""),
                str(row["entry"] or ""),
                str(row["sl"] or ""),
                str(row["target"] or ""),
                str(row["reason"] or ""),
            ]
            for row in records
        ]

        if not table_rows:
            table_rows.append([
                "-",
                "-",
                "-",
                "-",
                "-",
                f"No {decision.lower()} trades.",
            ])

        return PDFBase().build(
            filename=filename,
            title=(
                f"Morning {decision} Report | {scan_date} | "
                f"{self.mode} | Capital: {self.capital}"
            ),
            headers=[
                "Symbol",
                "LTP",
                "Entry",
                "SL",
                "Target",
                "Reason",
            ],
            rows=table_rows,
            landscape_mode=True,
        )
