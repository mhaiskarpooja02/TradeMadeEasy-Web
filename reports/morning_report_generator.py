from config.paths import PROJECT_ROOT
from reports.pdf_base import PDFBase


class MorningReportGenerator:

    def __init__(self, mode="PAPER", capital=0):
        self.mode = mode
        self.capital = capital
        self.records = []

    def add(self, symbol, ltp=None, entry=None, sl=None,
            target=None, decision="SKIPPED", reason=""):

        self.records.append({
            "symbol": symbol,
            "ltp": ltp,
            "entry": entry,
            "sl": sl,
            "target": target,
            "decision": str(decision),
            "reason": reason,
        })

    def _filter(self, decision):
        return [
            row for row in self.records
            if row["decision"].upper() == decision
        ]

    def approved(self):
        return self._filter("APPROVED")

    def rejected(self):
        return self._filter("REJECTED")

    def skipped(self):
        return [
            row for row in self.records
            if row["decision"].upper() in ("SKIPPED", "HOLD")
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

    def generate(self, decision, scan_date):
        rows = self._filter(decision)

        if not rows:
            return None

        table_rows = [
            [
                row["symbol"],
                str(row["ltp"] or ""),
                str(row["entry"] or ""),
                str(row["sl"] or ""),
                str(row["target"] or ""),
                row["reason"],
            ]
            for row in rows
        ]

        filename = (
            PROJECT_ROOT / "reports" / "output"
            / f"{decision.lower()}_{scan_date}.pdf"
        )

        return PDFBase().build(
            filename=filename,
            title=f"{decision} Trades | {scan_date} | {self.mode}",
            headers=["Symbol", "LTP", "Entry", "SL", "Target", "Reason"],
            rows=table_rows,
            landscape_mode=True,
        )