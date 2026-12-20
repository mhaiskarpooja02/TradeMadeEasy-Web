
import logging
import time
from datetime import date, datetime

from config.trading_config import REQUEST_DELAY_SEC
from core.trade_status import PlanStatus
from core.decision_engine import DecisionEngine
from repositories.swing_plan_repository import SwingPlanRepository
from repositories.trade_repository import TradeRepository
from repositories.settings_repository import SettingsRepository

from reports.morning_report_generator import MorningReportGenerator
from services.email_service import EmailService

logger = logging.getLogger(__name__)


class DecisionRunner:
    """Evaluate swing plans and create or refresh READY trades."""

    def __init__(self):
        self.swing_plan_repo = SwingPlanRepository()
        self.trade_repo = TradeRepository()
        self.settings_repo = SettingsRepository()

        settings = self.settings_repo.fetch()
        self.trade_mode = settings.get("trade_mode", "PAPER")
        self.capital = float(
            settings.get("available_swing_capital") or 0
        )

        self.engine = DecisionEngine(self.trade_repo,self.settings_repo,)

        self.report = MorningReportGenerator(
            mode=self.trade_mode,
            capital=self.capital,
        )

    def _is_under_protection(self, plan, days=3):
        created = plan.get("created_on")

        if not created:
            return False

        try:
            created_date = datetime.fromisoformat(
                str(created)
            ).date()

            return (date.today() - created_date).days < days

        except (TypeError, ValueError):
            return False

    def _add_report(self, plan, decision, reason):
        self.report.add(
            symbol=plan.get("symbol"),
            ltp=None,
            entry=plan.get("entry"),
            sl=plan.get("sl"),
            target=plan.get("target1") or plan.get("target"),
            decision=decision,
            reason=reason,
        )

    def _approve_trade(self, plan, trade):
        symbol = str(
            plan.get("symbol") or ""
        ).strip().upper()

        if self.trade_repo.has_open_trade(
            symbol,
            include_ready=False,
        ):
            return False, "An active trade already exists"

        side = str(
            plan.get("direction") or "BUY"
        ).upper()

        trade.update({
            "symbol": symbol,
            "side": side,
            "swing_plan_id": plan["id"],
            "planned_entry": plan["entry"],
            "initial_qty": trade["qty"],
            "remaining_qty": trade["qty"],
            "status": "READY",
        })

        existing_ready = self.trade_repo.fetch_ready_by_symbol(
            symbol
        )

        if existing_ready:
            old_entry = float(
                existing_ready.get("planned_entry")
                or existing_ready.get("entry")
                or 0
            )

            new_entry = float(trade["entry"])

            better = (
                new_entry < old_entry
                if side == "BUY"
                else new_entry > old_entry
            )

            if not better:
                return True, "Existing READY trade has a better entry"

            updated = self.trade_repo.update_ready_trade(
                existing_ready["id"],
                trade,
            )

            if not updated:
                return False, "Could not update existing READY trade"

            return True, "Existing READY trade updated"

        trade_id = self.trade_repo.save_trade(trade)

        if not trade_id:
            return False, "Could not create READY trade"

        return True, "READY trade created"

    def run(self):
        today = date.today().isoformat()

        logger.info(
            "DecisionRunner started | date=%s | time=%s",
            today,
            datetime.now().strftime("%H:%M:%S"),
        )

        # Expire old plans before evaluating refreshable plans.
        self.swing_plan_repo.expire_old_plans(today)

        plans = self.swing_plan_repo.fetch_active_plans()

        if not plans:
            logger.info("No PLANNED or HOLD plans found")
            self._generate_reports(today)
            return

        for row in plans:
            plan = dict(row)
            symbol = plan.get("symbol", "")

            try:
                result = self.engine.evaluate(plan)

                decision = result.get("decision")
                reason = result.get("reason", "")

                if decision == PlanStatus.APPROVED:
                    success, message = self._approve_trade(
                        plan,
                        result["trade"],
                    )

                    if success:
                        self.swing_plan_repo.mark_decision(
                            plan["id"],
                            PlanStatus.APPROVED,
                        )

                        self._add_report(
                            plan,
                            "APPROVED",
                            message,
                        )

                        logger.info("%s | %s", symbol, message)

                    else:
                        self.swing_plan_repo.mark_decision(
                            plan["id"],
                            PlanStatus.HOLD,
                        )

                        self._add_report(
                            plan,
                            "SKIPPED",
                            message,
                        )

                        logger.warning(
                            "%s | HOLD | %s",
                            symbol,
                            message,
                        )

                elif decision == PlanStatus.HOLD:
                    self.swing_plan_repo.mark_decision(
                        plan["id"],
                        PlanStatus.HOLD,
                    )

                    self._add_report(
                        plan,
                        "SKIPPED",
                        f"HOLD: {reason}",
                    )

                    logger.info(
                        "%s | HOLD | %s",
                        symbol,
                        reason,
                    )

                elif decision == PlanStatus.REJECTED:
                    strategy = plan.get("strategy", "")
                    protected = self._is_under_protection(plan)

                    if (
                        strategy == "Upper Band Expansion"
                        or protected
                    ):
                        self.swing_plan_repo.mark_decision(
                            plan["id"],
                            PlanStatus.HOLD,
                        )

                        self._add_report(
                            plan,
                            "SKIPPED",
                            f"HOLD (Protected): {reason}",
                        )

                        logger.info(
                            "%s | HOLD (Protected)",
                            symbol,
                        )

                    else:
                        self.swing_plan_repo.mark_decision(
                            plan["id"],
                            PlanStatus.REJECTED,
                        )

                        self._add_report(
                            plan,
                            "REJECTED",
                            reason,
                        )

                        logger.info(
                            "%s | REJECTED | %s",
                            symbol,
                            reason,
                        )

                else:
                    self.swing_plan_repo.mark_decision(
                        plan["id"],
                        PlanStatus.HOLD,
                    )

                    self._add_report(
                        plan,
                        "SKIPPED",
                        f"Unexpected decision: {decision}",
                    )

            except Exception as exc:
                logger.exception(
                    "Decision failed for %s",
                    symbol,
                )

                self.swing_plan_repo.mark_decision(
                    plan["id"],
                    PlanStatus.HOLD,
                )

                self._add_report(
                    plan,
                    "SKIPPED",
                    f"SYSTEM_ERROR: {exc}",
                )

            if REQUEST_DELAY_SEC > 0:
                time.sleep(REQUEST_DELAY_SEC)

        self._generate_reports(today)

        logger.info("DecisionRunner completed")

    def _generate_reports(self, scan_date):
        if self.report is None or self.report.is_empty():
            logger.info("No morning confirmation report data")
            return

        try:
            attachments = []

            for decision in (
                "APPROVED",
                "REJECTED",
                "SKIPPED",
            ):
                path = self.report.generate(
                    decision,
                    scan_date,
                )

                if path:
                    attachments.append(path)

            if not attachments:
                logger.info("No PDF reports generated")
                return

            summary = self.report.summary()

            body = (
                f"Morning Decision Report: {scan_date}\n\n"
                f"Mode: {self.trade_mode}\n"
                f"Available Capital: {self.capital}\n\n"
                f"Total Plans: {summary['total']}\n"
                f"Approved: {summary['approved']}\n"
                f"Rejected: {summary['rejected']}\n"
                f"Skipped / Hold: {summary['skipped']}\n"
            )

            EmailService.send(
                subject=f"Morning Decision Report - {scan_date}",
                body=body,
                attachments=attachments,
            )

        except Exception:
            logger.exception(
                "Decision report generation or email failed"
            )
