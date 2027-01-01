
import logging
import threading
import time
from datetime import date, datetime
from zoneinfo import ZoneInfo

from config.trading_config import REQUEST_DELAY_SEC
from core.trade_status import PlanStatus
from core.decision_engine import DecisionEngine
from core.historical_plan_revalidator import HistoricalPlanRevalidator
from repositories.swing_plan_repository import SwingPlanRepository
from repositories.trade_repository import TradeRepository
from repositories.settings_repository import SettingsRepository

from reports.morning_report_generator import MorningReportGenerator
from services.email_service import EmailService

logger = logging.getLogger(__name__)
_DECISION_RUN_LOCK = threading.Lock()


class DecisionRunner:
    """Evaluate swing plans and create or refresh READY trades."""

    def __init__(self, historical_revalidator=None):
        self.swing_plan_repo = SwingPlanRepository()
        self.trade_repo = TradeRepository()
        self.settings_repo = SettingsRepository()
        self._closed = False

        settings = self.settings_repo.fetch() or {}

        self.trade_mode = settings.get("trade_mode", "PAPER")
        self.capital = float(
            settings.get("available_swing_capital") or 0
        )

        self.engine = DecisionEngine(
            self.trade_repo,
            self.settings_repo,
        )
        self.historical_revalidator = historical_revalidator or HistoricalPlanRevalidator(
            self.swing_plan_repo, self.trade_repo,
        )

        self.report = MorningReportGenerator(
            mode=self.trade_mode,
            capital=self.capital,
        )

    def close(self):
        """Close repositories owned by this runner."""

        if self._closed:
            return

        self._closed = True

        for repository in (
            self.swing_plan_repo,
            self.trade_repo,
            self.settings_repo,
        ):
            try:
                repository.close()
            except Exception:
                logger.exception(
                    "Failed to close %s",
                    type(repository).__name__,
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

        if not symbol:
            return False, "Missing trade symbol"

        side = str(
            plan.get("direction") or "BUY"
        ).strip().upper()

        if side != "BUY":
            return False, "Only BUY trades are supported"

        if self.trade_repo.has_open_trade(
            symbol,
            include_ready=False,
        ):
            return (
                False,
                "An active trade already exists",
                False,
                None,
            )

        trade.update({
            "symbol": symbol,
            "side": "BUY",
            "swing_plan_id": plan["id"],
            "planned_entry": trade["entry"],
            "initial_qty": trade["qty"],
            "remaining_qty": trade["qty"],
            "status": "READY",
        })

        linked_trades = self.trade_repo.fetch_by_swing_plan_id(plan["id"])
        if linked_trades:
            if len(linked_trades) != 1:
                return (
                    False,
                    "Multiple trades are already linked to this plan",
                    False,
                    None,
                )
            existing = linked_trades[0]
            existing_symbol = str(
                existing.get("symbol") or ""
            ).strip().upper()
            existing_status = str(
                existing.get("status") or ""
            ).strip().upper()
            if (
                existing_symbol != symbol
                or existing_status not in {
                    "READY", "ENTRY_IN_PROGRESS", "OPEN", "PARTIAL"
                }
            ):
                return (
                    False,
                    "An incompatible trade is already linked to this plan",
                    False,
                    existing.get("id"),
                )
            return (
                True,
                "Existing trade is already linked to this plan",
                False,
                existing.get("id"),
            )

        existing_ready = self.trade_repo.fetch_ready_by_symbol(
            symbol
        )

        if existing_ready:
            if str(existing_ready.get("swing_plan_id")) == str(plan["id"]):
                return (
                    True,
                    "Existing READY trade is linked to this plan",
                    False,
                    existing_ready.get("id"),
                )
            return (
                False,
                "An existing READY trade is linked to another plan",
                False,
                existing_ready.get("id"),
            )

        created = self.trade_repo.create_ready_trade_for_plan(trade)
        if not created:
            return (
                False,
                "An active trade already exists for this symbol",
                False,
                None,
            )
        created_status = str(
            created.get("status") or ""
        ).strip().upper()
        if created_status not in {
            "READY", "ENTRY_IN_PROGRESS", "OPEN", "PARTIAL"
        }:
            return (
                False,
                "The plan is linked to a trade that is not active",
                False,
                created.get("trade_id"),
            )
        return (
            True,
            (
                "READY trade created"
                if created.get("created")
                else "Existing READY trade is linked to this plan"
            ),
            bool(created.get("created")),
            created.get("trade_id"),
        )

    def _linked_trade_for_plan(self, plan):
        trades = self.trade_repo.fetch_by_swing_plan_id(plan["id"])
        if len(trades) > 1:
            raise RuntimeError(
                "Multiple trades are linked to this swing plan."
            )
        if not trades:
            raise RuntimeError("An approved plan has no linked trade.")

        trade = trades[0]
        if str(trade.get("symbol") or "").strip().upper() != str(
            plan.get("symbol") or ""
        ).strip().upper():
            raise RuntimeError(
                "Linked trade symbol does not match its swing plan."
            )
        if str(trade.get("status") or "").strip().upper() not in {
            "READY", "ENTRY_IN_PROGRESS", "OPEN", "PARTIAL"
        }:
            raise RuntimeError(
                "Linked trade is not in an active lifecycle status."
            )
        return trade

    def select_candidate_plan_ids(self):
        plans = self.swing_plan_repo.fetch_decision_plans()
        plan_ids = [int(plan["id"]) for plan in plans]
        if len(set(plan_ids)) != len(plan_ids):
            raise RuntimeError(
                "Persisted decision candidates contain duplicate plan IDs."
            )
        return plan_ids

    def run(self, plan_ids=None):
        """Run one serialized DecisionRunner pass.

        Web auto-stage, manual retry, and the in-process scheduler share this
        lock so only one decision pass can evaluate/create READY trades at a
        time. Candidate selection happens after the lock is acquired, so a
        waiting caller sees the latest plan/trade state.
        """
        with _DECISION_RUN_LOCK:
            return self._run_locked(plan_ids)

    def _run_locked(self, plan_ids=None):
        today = date.today().isoformat()
        counts = {
            "processed": 0,
            "approved": 0,
            "held": 0,
            "rejected": 0,
            "expired": 0,
            "failed": 0,
            "skipped": 0,
            "ready_trades_created": 0,
        }
        errors = []
        results = []

        logger.info(
            "DecisionRunner started | date=%s | time=%s",
            today,
            datetime.now().strftime("%H:%M:%S"),
        )

        try:
            if plan_ids is None:
                normalized_plan_ids = self.select_candidate_plan_ids()
            else:
                normalized_plan_ids = []
                for plan_id in plan_ids:
                    if isinstance(plan_id, bool):
                        raise ValueError(
                            "Decision plan IDs must be positive integers."
                        )
                    try:
                        normalized_plan_id = int(plan_id)
                    except (TypeError, ValueError, OverflowError) as exc:
                        raise ValueError(
                            "Decision plan IDs must be positive integers."
                        ) from exc
                    if normalized_plan_id <= 0:
                        raise ValueError(
                            "Decision plan IDs must be positive integers."
                        )
                    normalized_plan_ids.append(normalized_plan_id)

                if len(set(normalized_plan_ids)) != len(normalized_plan_ids):
                    raise ValueError("Decision plan IDs must be unique.")

            plans = self.swing_plan_repo.fetch_decision_plans(
                normalized_plan_ids
            )
            if len(plans) != len(normalized_plan_ids):
                found_ids = {int(plan["id"]) for plan in plans}
                missing_ids = [
                    plan_id for plan_id in normalized_plan_ids
                    if plan_id not in found_ids
                ]
                raise RuntimeError(
                    "Persisted decision plans could not be retrieved: "
                    f"{missing_ids}"
                )

            eligible_expiry_ids = [
                int(plan["id"])
                for plan in plans
                if str(plan.get("status") or "").strip().upper()
                in {"PLANNED", "HOLD"}
                and str(
                    plan.get("watchlist_status") or ""
                ).strip().upper() == "WATCH"
                and int(plan.get("watchlist_match_count") or 0) == 1
                and not bool(plan.get("watchlist_protected"))
            ]
            if eligible_expiry_ids:
                self.swing_plan_repo.expire_old_plans(
                    today,
                    plan_ids=eligible_expiry_ids,
                )
                plans = self.swing_plan_repo.fetch_decision_plans(
                    normalized_plan_ids
                )

            if not plans:
                logger.info("No persisted decision candidates found")
                self._generate_reports(today)
                return {
                    "status": "COMPLETED",
                    **counts,
                    "errors": errors,
                    "results": results,
                }

            for plan in plans:
                symbol = plan.get("symbol", "")
                plan_id = plan.get("id")
                counts["processed"] += 1

                watchlist_status = str(
                    plan.get("watchlist_status") or ""
                ).strip().upper()
                plan_status = str(
                    plan.get("status") or ""
                ).strip().upper()
                watchlist_protected = bool(
                    plan.get("watchlist_protected")
                )

                if watchlist_protected or watchlist_status in {
                    "APPROVED", "ARCHIVED"
                }:
                    counts["skipped"] += 1
                    results.append({
                        "plan_id": plan_id,
                        "symbol": symbol,
                        "decision": "SKIPPED",
                        "status": "SKIPPED",
                        "reason": (
                            "Approved or archived Watchlist records are not "
                            "processed."
                        ),
                    })
                    continue

                if plan_status in {"APPROVED", "REJECTED"}:
                    counts["skipped"] += 1
                    results.append({
                        "plan_id": plan_id,
                        "symbol": symbol,
                        "decision": "SKIPPED",
                        "status": "SKIPPED",
                        "reason": (
                            f"Existing {plan_status} decision was preserved."
                        ),
                    })
                    continue

                try:
                    watchlist_match_count = int(
                        plan.get("watchlist_match_count") or 0
                    )
                except (TypeError, ValueError, OverflowError):
                    watchlist_match_count = 0
                if watchlist_match_count != 1:
                    counts["failed"] += 1
                    reason = (
                        "No associated Watchlist record was found."
                        if watchlist_match_count == 0
                        else "Multiple associated Watchlist records were found."
                    )
                    errors.append({
                        "plan_id": plan_id,
                        "symbol": symbol,
                        "error": reason,
                    })
                    results.append({
                        "plan_id": plan_id,
                        "symbol": symbol,
                        "decision": "FAILED",
                        "status": "FAILED",
                        "reason": reason,
                    })
                    continue

                if plan_status == "EXPIRED":
                    counts["expired"] += 1
                    results.append({
                        "plan_id": plan_id,
                        "symbol": symbol,
                        "decision": "EXPIRED",
                        "status": "EXPIRED",
                        "reason": (
                            plan.get("watchlist_decision_reason")
                            or "Swing plan has expired."
                        ),
                    })
                    continue

                if not watchlist_status:
                    counts["failed"] += 1
                    reason = "Associated Watchlist status is missing."
                    errors.append({
                        "plan_id": plan_id,
                        "symbol": symbol,
                        "error": reason,
                    })
                    results.append({
                        "plan_id": plan_id,
                        "symbol": symbol,
                        "decision": "FAILED",
                        "status": "FAILED",
                        "reason": reason,
                    })
                    continue

                if watchlist_status != "WATCH":
                    counts["failed"] += 1
                    reason = (
                        "Watchlist status is not eligible for decision "
                        f"processing: {watchlist_status}."
                    )
                    errors.append({
                        "plan_id": plan_id,
                        "symbol": symbol,
                        "error": reason,
                    })
                    results.append({
                        "plan_id": plan_id,
                        "symbol": symbol,
                        "decision": "FAILED",
                        "status": "FAILED",
                        "reason": reason,
                    })
                    continue

                if plan_status == "TRIGGERED":
                    try:
                        trade = self._linked_trade_for_plan(plan)
                        counts["approved"] += 1
                        results.append({
                            "plan_id": plan_id,
                            "symbol": symbol,
                            "decision": "APPROVED",
                            "status": "APPROVED",
                            "trade_id": trade.get("id"),
                            "trade_created": False,
                            "reason": "Existing approved trade was retained.",
                        })
                    except Exception as exc:
                        counts["failed"] += 1
                        errors.append({
                            "plan_id": plan_id,
                            "symbol": symbol,
                            "error": str(exc),
                        })
                        results.append({
                            "plan_id": plan_id,
                            "symbol": symbol,
                            "decision": "FAILED",
                            "status": "FAILED",
                            "reason": str(exc),
                        })
                    continue

                if plan_status not in {"PLANNED", "HOLD"}:
                    counts["failed"] += 1
                    reason = (
                        "Unsupported swing-plan status: "
                        f"{plan_status or 'UNKNOWN'}."
                    )
                    errors.append({
                        "plan_id": plan_id,
                        "symbol": symbol,
                        "error": reason,
                    })
                    results.append({
                        "plan_id": plan_id,
                        "symbol": symbol,
                        "decision": "FAILED",
                        "status": "FAILED",
                        "reason": reason,
                    })
                    continue

                try:
                    linked_trades = self.trade_repo.fetch_by_swing_plan_id(
                        plan_id
                    )
                    if linked_trades:
                        existing_trade = self._linked_trade_for_plan(plan)
                        if not self.swing_plan_repo.mark_decision_and_watchlist(
                            plan_id,
                            symbol,
                            PlanStatus.APPROVED,
                            "Existing trade was synchronized with its swing plan.",
                        ):
                            raise RuntimeError(
                                "Existing trade could not be synchronized "
                                "with its swing plan."
                            )
                        counts["approved"] += 1
                        results.append({
                            "plan_id": plan_id,
                            "symbol": symbol,
                            "decision": "APPROVED",
                            "status": "APPROVED",
                            "trade_id": existing_trade.get("id"),
                            "trade_created": False,
                            "reason": (
                                "Existing trade was synchronized with its "
                                "swing plan."
                            ),
                        })
                        continue

                    revalidation = self.historical_revalidator.revalidate(plan)
                    revalidation_status = revalidation.get("status")
                    if revalidation_status == "HOLD":
                        reason = revalidation.get("reason", "Historical revalidation is pending.")
                        if not self.swing_plan_repo.mark_decision_and_watchlist(
                            plan_id, symbol, PlanStatus.HOLD, reason,
                        ):
                            raise RuntimeError("Historical revalidation HOLD could not be persisted.")
                        counts["held"] += 1
                        self._add_report(plan, "HOLD", reason)
                        results.append({
                            "plan_id": plan_id, "symbol": symbol,
                            "decision": "HOLD", "status": "HOLD",
                            "reason": reason,
                        })
                        continue
                    if revalidation_status == "INVALID":
                        reason = revalidation.get("reason", "Historical setup is invalid.")
                        if not self.swing_plan_repo.mark_decision_and_watchlist(
                            plan_id, symbol, PlanStatus.REJECTED, reason,
                        ):
                            raise RuntimeError("Historical revalidation rejection could not be persisted.")
                        counts["rejected"] += 1
                        self._add_report(plan, "REJECTED", reason)
                        results.append({
                            "plan_id": plan_id, "symbol": symbol,
                            "decision": "REJECTED", "status": "REJECTED",
                            "reason": reason,
                        })
                        continue
                    if revalidation_status == "SKIPPED":
                        counts["skipped"] += 1
                        results.append({
                            "plan_id": plan_id, "symbol": symbol,
                            "decision": "SKIPPED", "status": "SKIPPED",
                            "reason": revalidation.get("reason"),
                        })
                        continue
                    plan = revalidation.get("plan", plan)
                    result = self.engine.evaluate(plan)

                    decision = result.get("decision")
                    reason = result.get("reason", "")

                    if decision == PlanStatus.APPROVED:
                        success, message, created, trade_id = self._approve_trade(
                            plan,
                            result["trade"],
                        )

                        if success:
                            if not self.swing_plan_repo.mark_decision_and_watchlist(
                                plan_id,
                                symbol,
                                PlanStatus.APPROVED,
                                message,
                            ):
                                raise RuntimeError(
                                    "Approved trade could not be synchronized "
                                    "with its swing plan and Watchlist."
                                )
                            counts["approved"] += 1
                            if created:
                                counts["ready_trades_created"] += 1

                            self._add_report(
                                plan,
                                "APPROVED",
                                message,
                            )

                            logger.info(
                                "%s | %s",
                                symbol,
                                message,
                            )
                            results.append({
                                "plan_id": plan_id,
                                "symbol": symbol,
                                "decision": "APPROVED",
                                "status": "APPROVED",
                                "trade_id": trade_id,
                                "trade_created": created,
                                "reason": message,
                            })

                        else:
                            if not self.swing_plan_repo.mark_decision_and_watchlist(
                                plan_id,
                                symbol,
                                PlanStatus.HOLD,
                                message,
                            ):
                                raise RuntimeError(
                                    "Plan could not be held after trade "
                                    "eligibility failed."
                                )
                            counts["held"] += 1

                            self._add_report(
                                plan,
                                "SKIPPED",
                                message,
                            )
                            results.append({
                                "plan_id": plan_id,
                                "symbol": symbol,
                                "decision": "HOLD",
                                "status": "HOLD",
                                "reason": message,
                            })

                            logger.warning(
                                "%s | HOLD | %s",
                                symbol,
                                message,
                            )

                    elif decision == PlanStatus.HOLD:
                        if not self.swing_plan_repo.mark_decision_and_watchlist(
                            plan_id,
                            symbol,
                            PlanStatus.HOLD,
                            reason,
                        ):
                            raise RuntimeError(
                                "Swing plan could not be moved to HOLD."
                            )
                        counts["held"] += 1

                        self._add_report(
                            plan,
                            "SKIPPED",
                            f"HOLD: {reason}",
                        )
                        results.append({
                            "plan_id": plan_id,
                            "symbol": symbol,
                            "decision": "HOLD",
                            "status": "HOLD",
                            "reason": reason,
                        })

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
                            if not self.swing_plan_repo.mark_decision_and_watchlist(
                                plan_id,
                                symbol,
                                PlanStatus.HOLD,
                                f"HOLD (Protected): {reason}",
                            ):
                                raise RuntimeError(
                                    "Protected plan could not be moved to HOLD."
                                )
                            counts["held"] += 1

                            self._add_report(
                                plan,
                                "SKIPPED",
                                f"HOLD (Protected): {reason}",
                            )
                            results.append({
                                "plan_id": plan_id,
                                "symbol": symbol,
                                "decision": "HOLD",
                                "status": "HOLD",
                                "reason": f"HOLD (Protected): {reason}",
                            })

                            logger.info(
                                "%s | HOLD (Protected)",
                                symbol,
                            )

                        else:
                            if not self.swing_plan_repo.mark_decision_and_watchlist(
                                plan_id,
                                symbol,
                                PlanStatus.REJECTED,
                                reason,
                            ):
                                raise RuntimeError(
                                    "Swing plan could not be rejected."
                                )
                            counts["rejected"] += 1

                            self._add_report(
                                plan,
                                "REJECTED",
                                reason,
                            )
                            results.append({
                                "plan_id": plan_id,
                                "symbol": symbol,
                                "decision": "REJECTED",
                                "status": "REJECTED",
                                "reason": reason,
                            })

                            logger.info(
                                "%s | REJECTED | %s",
                                symbol,
                                reason,
                            )

                    else:
                        if not self.swing_plan_repo.mark_decision_and_watchlist(
                            plan_id,
                            symbol,
                            PlanStatus.HOLD,
                            f"Unexpected decision: {decision}",
                        ):
                            raise RuntimeError(
                                "Unexpected decision could not be held."
                            )
                        counts["held"] += 1

                        self._add_report(
                            plan,
                            "SKIPPED",
                            f"Unexpected decision: {decision}",
                        )
                        results.append({
                            "plan_id": plan_id,
                            "symbol": symbol,
                            "decision": "HOLD",
                            "status": "HOLD",
                            "reason": f"Unexpected decision: {decision}",
                        })

                except Exception as exc:
                    counts["failed"] += 1
                    errors.append({
                        "plan_id": plan_id,
                        "symbol": symbol,
                        "error": str(exc),
                    })
                    logger.exception(
                        "Decision failed for %s",
                        symbol,
                    )

                    try:
                        self.swing_plan_repo.mark_decision_and_watchlist(
                            plan_id,
                            symbol,
                            PlanStatus.HOLD,
                            f"SYSTEM_ERROR: {exc}",
                        )
                    except Exception:
                        logger.exception(
                            "Could not persist HOLD recovery for plan %s",
                            plan_id,
                        )

                    self._add_report(
                        plan,
                        "SKIPPED",
                        f"SYSTEM_ERROR: {exc}",
                    )
                    results.append({
                        "plan_id": plan_id,
                        "symbol": symbol,
                        "decision": "FAILED",
                        "status": "FAILED",
                        "reason": str(exc),
                    })

                if REQUEST_DELAY_SEC > 0:
                    time.sleep(REQUEST_DELAY_SEC)

            self._generate_reports(today)

            logger.info("DecisionRunner completed")
            return {
                "status": "PARTIAL" if counts["failed"] else "COMPLETED",
                **counts,
                "errors": errors,
                "results": results,
            }

        finally:
            self.close()

    def _generate_reports(self, scan_date):
        generated_at = datetime.now(
            ZoneInfo("Asia/Kolkata")
        )

        if self.report is None:
            logger.warning(
                "Morning report generator is unavailable"
            )
            return

        attachments = []

        # Generate approved PDF.
        try:
            approved_path = self.report.generate(
                "APPROVED",
                scan_date,
                generated_at,
            )

            if approved_path:
                attachments.append(approved_path)

        except Exception:
            logger.exception(
                "Morning approved PDF generation failed"
            )

        # Generate rejected PDF.
        try:
            rejected_path = self.report.generate(
                "REJECTED",
                scan_date,
                generated_at,
            )

            if rejected_path:
                attachments.append(rejected_path)

        except Exception:
            logger.exception(
                "Morning rejected PDF generation failed"
            )

        if not attachments:
            logger.error(
                "No morning PDF reports could be generated"
            )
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

        try:
            sent = EmailService.send(
                subject=f"Morning Decision Report - {scan_date}",
                body=body,
                attachments=attachments,
            )

            logger.info(
                "Morning report email status: %s",
                "SENT" if sent else "FAILED",
            )

        except Exception:
            logger.exception(
                "Morning report email delivery failed"
            )
