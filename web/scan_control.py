import logging
import threading
import uuid
from copy import deepcopy
from datetime import datetime

from core.daily_scanner import DailyScanner
from core.decision_runner import DecisionRunner
from repositories.workflow_run_repository import WorkflowRunRepository


logger = logging.getLogger(__name__)


class WebScanController:

    def __init__(
        self,
        run_repo=None,
        scanner_factory=DailyScanner,
        decision_runner_factory=DecisionRunner,
        thread_factory=threading.Thread,
    ):
        self._lock = threading.RLock()
        self._thread = None
        self._run_repo = run_repo or WorkflowRunRepository()
        self._scanner_factory = scanner_factory
        self._decision_runner_factory = decision_runner_factory
        self._thread_factory = thread_factory
        self._data = self._initial_state()
        self._restore_latest_run()

    @staticmethod
    def _now():
        return datetime.now().astimezone().isoformat(timespec="seconds")

    @staticmethod
    def _initial_state():
        return {
            "run_id": None,
            "status": "IDLE",
            "scan_status": "IDLE",
            "operation_status": "IDLE",
            "decision_status": "NOT_STARTED",
            "processed": 0,
            "total": 0,
            "scan_progress_received": False,
            "scan_loop_completed": False,
            "qualified_plan_ids": [],
            "decision_eligible": False,
            "decision_eligibility_error": None,
            "eligible_symbols": 0,
            "scanned": 0,
            "skipped": 0,
            "failed": 0,
            "excluded_watchlist": 0,
            "excluded_active_trade": 0,
            "insufficient_data": 0,
            "no_signal": 0,
            "results": [],
            "failed_symbols": [],
            "decision_summary": None,
            "errors": {"scan": None, "decision": None},
            "message": "No scan has been started.",
            "started_at": None,
            "scan_started_at": None,
            "scan_completed_at": None,
            "decision_started_at": None,
            "decision_completed_at": None,
            "completed_at": None,
        }

    def _persist_locked(self):
        self._run_repo.save_run(deepcopy(self._data))

    def _restore_latest_run(self):
        latest = self._run_repo.fetch_latest_run()
        if not latest:
            return

        self._data.update(latest)
        stored_status = self._data.get("status", "IDLE")
        stored_scan_status = self._data.get("scan_status")
        if stored_scan_status is None:
            stored_scan_status = stored_status
        stored_operation_status = self._data.get(
            "operation_status", stored_status
        )
        self._data["scan_status"] = stored_scan_status
        self._data["status"] = stored_scan_status
        self._data["operation_status"] = stored_operation_status
        self._data.setdefault("scan_progress_received", False)
        self._data.setdefault("scan_loop_completed", False)
        self._data.setdefault("qualified_plan_ids", [])
        self._data.setdefault("decision_eligible", False)
        self._data.setdefault("decision_eligibility_error", None)

        if stored_operation_status != "RUNNING":
            return

        self._data["completed_at"] = self._now()
        if (
            self._data.get("scan_status") in {"COMPLETED", "PARTIAL"}
            and self._data.get("scan_loop_completed")
            and self._data.get("decision_eligible")
        ):
            self._data["status"] = self._data["scan_status"]
            self._data["operation_status"] = "DECISION_FAILED"
            self._data["decision_status"] = "FAILED"
            self._data.setdefault("errors", {})["decision"] = (
                "Application restarted while DecisionRunner was running. "
                "Retry decision processing; the completed scan is retained."
            )
            self._data["message"] = (
                "Scan completed before restart; decision processing needs retry."
            )
        else:
            self._data["status"] = "INTERRUPTED"
            self._data["scan_status"] = "INTERRUPTED"
            self._data["operation_status"] = "INTERRUPTED"
            self._data["scan_loop_completed"] = False
            self._data["decision_eligible"] = False
            self._data["decision_status"] = "NOT_STARTED"
            self._data.setdefault("errors", {})["scan"] = (
                "Application restarted while the scan was running."
            )
            self._data["message"] = (
                "The scan was interrupted by an application restart."
            )
        self._persist_locked()

    def _launch(self, target, run_id, name):
        try:
            worker = self._thread_factory(
                target=target,
                args=(run_id,),
                daemon=True,
                name=name,
            )
            worker.start()
            self._thread = worker
            return True
        except Exception as exc:
            logger.exception("WEB SCAN | Could not start %s", name)
            with self._lock:
                field = "scan" if name == "web-initial-scan" else "decision"
                substate = "scan_status" if field == "scan" else "decision_status"
                timestamp = (
                    "scan_completed_at"
                    if field == "scan"
                    else "decision_completed_at"
                )
                self._data[substate] = "FAILED"
                if field == "scan":
                    self._data["status"] = "FAILED"
                    self._data["scan_status"] = "FAILED"
                    self._data["operation_status"] = "FAILED"
                else:
                    self._data["status"] = self._data.get("scan_status")
                    self._data["operation_status"] = "DECISION_FAILED"
                self._data[timestamp] = self._now()
                self._data["errors"][field] = str(exc)
                self._data["message"] = str(exc)
                self._data["completed_at"] = self._now()
                self._persist_locked()
            return False

    def start(self):
        logger.info("WEB SCAN | Start request received")
        retry_decisions = False

        with self._lock:
            if self._data["operation_status"] == "RUNNING":
                return {
                    **deepcopy(self._data),
                    "message": "A Stage 1 operation is already running.",
                }

            if (
                self._data.get("scan_status") in {"COMPLETED", "PARTIAL"}
                and self._data.get("scan_loop_completed")
                and self._data.get("decision_eligible")
                and self._data.get("decision_status") in {"FAILED", "PARTIAL"}
            ):
                retry_decisions = True
                run_id = self._data["run_id"]
                self._begin_decision_locked()
            else:
                self._data = self._initial_state()
                run_id = str(uuid.uuid4())
                now = self._now()
                self._data.update({
                    "run_id": run_id,
                    "status": "RUNNING",
                    "scan_status": "RUNNING",
                    "operation_status": "RUNNING",
                    "decision_status": "NOT_STARTED",
                    "message": "Initial scan started.",
                    "started_at": now,
                    "scan_started_at": now,
                })
                self._persist_locked()

        if retry_decisions:
            self._launch(
                self._run_decisions,
                run_id,
                "web-decision-retry",
            )
        else:
            self._launch(self._run_scan, run_id, "web-initial-scan")

        return self.status()

    def _begin_decision_locked(self):
        scan_error = (self._data.get("errors") or {}).get("scan")
        self._data.update({
            "status": self._data.get("scan_status"),
            "decision_status": "RUNNING",
            "operation_status": "RUNNING",
            "decision_started_at": self._now(),
            "decision_completed_at": None,
            "completed_at": None,
            "errors": {"scan": scan_error, "decision": None},
            "message": "Retrying decision processing for the completed scan.",
        })
        self._persist_locked()

    def retry_decisions(self):
        with self._lock:
            if self._data.get("operation_status") == "RUNNING":
                return {
                    **deepcopy(self._data),
                    "message": "A Stage 1 operation is already running.",
                }
            if (
                self._data.get("scan_status") not in {"COMPLETED", "PARTIAL"}
                or not self._data.get("scan_loop_completed")
            ):
                return {
                    **deepcopy(self._data),
                    "success": False,
                    "message": (
                        "Decision retry requires a fully processed scan. "
                        "Run Initial Scan first."
                    ),
                }
            if not self._data.get("decision_eligible"):
                return {
                    **deepcopy(self._data),
                    "success": False,
                    "message": (
                        self._data.get("decision_eligibility_error")
                        or "Persisted qualified plans are not available "
                        "for decision processing."
                    ),
                }
            if self._data.get("decision_status") == "COMPLETED":
                return {
                    **deepcopy(self._data),
                    "message": (
                        "DecisionRunner already completed for this scan. "
                        "Run Initial Scan to create a new Stage 1 run."
                    ),
                }

            run_id = self._data["run_id"]
            self._begin_decision_locked()
        self._launch(self._run_decisions, run_id, "web-decision-retry")
        return self.status()

    def _update_progress(self, run_id, progress):
        with self._lock:
            if (
                self._data.get("run_id") != run_id
                or self._data.get("scan_status") != "RUNNING"
            ):
                return
            self._data.update(progress)
            self._data["scan_progress_received"] = True
            self._data["status"] = "RUNNING"
            self._data["scan_status"] = "RUNNING"
            self._data["operation_status"] = "RUNNING"
            self._persist_locked()

    @staticmethod
    def _decision_scope(summary, processed, total, progress_received):
        results = summary.get("results", [])
        if not isinstance(results, list):
            return False, False, [], "Scanner results were not a list."

        try:
            scanned = int(summary.get("scanned", len(results)))
        except (TypeError, ValueError, OverflowError):
            return False, False, [], (
                "Scanner returned an invalid qualified count."
            )
        if scanned < 0 or scanned != len(results):
            return False, False, [], (
                "Not all qualified scan results were returned for decisions."
            )

        if progress_received:
            loop_completed = processed == total
            try:
                eligible_total = summary.get("eligible_symbols")
                if (
                    eligible_total is not None
                    and int(eligible_total) != total
                ):
                    loop_completed = False
            except (TypeError, ValueError, OverflowError):
                loop_completed = False
        else:
            summary_processed = summary.get("processed")
            summary_total = summary.get("total")
            if summary_processed is not None or summary_total is not None:
                try:
                    loop_completed = (
                        summary_processed is not None
                        and summary_total is not None
                        and int(summary_processed) == int(summary_total)
                    )
                except (TypeError, ValueError, OverflowError):
                    loop_completed = False
            else:
                loop_completed = True

        if not loop_completed:
            return False, False, [], (
                f"Scanner loop did not complete ({processed}/{total} items)."
            )

        plan_ids = []
        for item in results:
            if not isinstance(item, dict) or not item.get("symbol"):
                return True, False, [], (
                    "A qualified scan result is missing its symbol."
                )
            try:
                plan_id = int(item.get("swing_plan_id"))
            except (TypeError, ValueError, OverflowError):
                return True, False, [], (
                    "A qualified scan result is missing its persisted "
                    "swing plan ID."
                )
            if plan_id <= 0:
                return True, False, [], (
                    "A qualified scan result has an invalid swing plan ID."
                )
            plan_ids.append(plan_id)

        if len(set(plan_ids)) != len(plan_ids):
            return True, False, [], (
                "Qualified scan results contain duplicate swing plan IDs."
            )
        return True, True, plan_ids, None

    def _run_scan(self, run_id):
        logger.info("WEB SCAN | Stage 1 scanner entered | run_id=%s", run_id)
        try:
            scanner = self._scanner_factory()
            summary = scanner.run(
                progress_callback=lambda progress: self._update_progress(
                    run_id, progress
                )
            )
            summary = summary if isinstance(summary, dict) else {}
            scan_status = str(
                summary.get("scan_status", summary.get("status", "FAILED"))
            ).upper()

            with self._lock:
                if self._data.get("run_id") != run_id:
                    return

                processed = self._data.get("processed", 0)
                total = self._data.get("total", 0)
                progress_received = self._data.get(
                    "scan_progress_received", False
                )
                (
                    loop_completed,
                    scope_valid,
                    plan_ids,
                    eligibility_error,
                ) = (
                    self._decision_scope(
                        summary,
                        processed,
                        total,
                        progress_received,
                    )
                )
                decision_eligible = (
                    scan_status in {"COMPLETED", "PARTIAL"}
                    and loop_completed
                    and scope_valid
                )

                if scan_status == "COMPLETED" and not loop_completed:
                    scan_status = "INTERRUPTED"
                    eligibility_error = (
                        "Scanner reported completion without completing its "
                        "progress loop."
                    )

                self._data.update(summary)
                self._data["scan_status"] = scan_status
                self._data["status"] = scan_status
                self._data["scan_progress_received"] = progress_received
                self._data["scan_loop_completed"] = loop_completed
                self._data["qualified_plan_ids"] = plan_ids
                self._data["decision_eligible"] = decision_eligible
                self._data["decision_eligibility_error"] = eligibility_error
                self._data["scan_completed_at"] = self._now()
                if not isinstance(self._data.get("errors"), dict):
                    self._data["errors"] = {"scan": None, "decision": None}
                self._data["errors"]["scan"] = (
                    summary.get("error") or summary.get("failed_symbols")
                    if scan_status != "COMPLETED"
                    else None
                )
                self._data["decision_status"] = "NOT_STARTED"

                if scan_status not in {"COMPLETED", "PARTIAL"}:
                    self._data["operation_status"] = (
                        "INTERRUPTED"
                        if scan_status == "INTERRUPTED"
                        else "FAILED"
                    )
                    self._data["errors"]["scan"] = (
                        eligibility_error or self._data["errors"]["scan"]
                    )
                    self._data["message"] = (
                        eligibility_error
                        or f"DecisionRunner was not started after a "
                        f"{scan_status} scan."
                    )
                    self._data["completed_at"] = self._now()
                    self._persist_locked()
                    return

                if not loop_completed:
                    self._data["operation_status"] = (
                        "SCAN_PARTIAL"
                        if scan_status == "PARTIAL"
                        else "INTERRUPTED"
                    )
                    self._data["errors"]["decision"] = eligibility_error
                    self._data["message"] = (
                        eligibility_error
                        or "Scanner loop did not complete; decisions were "
                        "not started."
                    )
                    self._data["completed_at"] = self._now()
                    self._persist_locked()
                    return

                if not decision_eligible:
                    self._data["operation_status"] = "DECISION_FAILED"
                    self._data["decision_status"] = "FAILED"
                    self._data["errors"]["decision"] = eligibility_error
                    self._data["message"] = (
                        eligibility_error
                        or "Persisted qualified plans are unavailable."
                    )
                    self._data["completed_at"] = self._now()
                    self._persist_locked()
                    return

                self._data["operation_status"] = "RUNNING"
                self._data["decision_status"] = "RUNNING"
                self._data["decision_started_at"] = self._now()
                self._data["message"] = (
                    "Scan completed; decision processing started for "
                    "persisted qualified plans."
                )
                # Persist the scan checkpoint before decision work so a
                # restart can retry decisions without repeating the scan.
                self._persist_locked()

            self._run_decisions(run_id)

        except Exception as exc:
            logger.exception("WEB SCAN | Stage 1 failed | run_id=%s", run_id)
            with self._lock:
                if self._data.get("run_id") != run_id:
                    return
                self._data["status"] = "FAILED"
                self._data["scan_status"] = "FAILED"
                self._data["scan_loop_completed"] = False
                self._data["decision_eligible"] = False
                self._data["operation_status"] = "FAILED"
                self._data["decision_status"] = "NOT_STARTED"
                self._data["errors"]["scan"] = str(exc)
                self._data["message"] = str(exc)
                self._data["completed_at"] = self._now()
                self._persist_locked()

    def _run_decisions(self, run_id):
        try:
            with self._lock:
                if self._data.get("run_id") != run_id:
                    return
                plan_ids = list(
                    self._data.get("qualified_plan_ids") or []
                )

            runner = self._decision_runner_factory()
            summary = runner.run(plan_ids=plan_ids)
            if not isinstance(summary, dict):
                summary = {"status": "COMPLETED"}

            runner_status = str(
                summary.get("status", "COMPLETED")
            ).upper()
            success = runner_status == "COMPLETED"
            decision_status = (
                "COMPLETED"
                if success
                else "FAILED"
                if runner_status in {"FAILED", "ERROR"}
                else "PARTIAL"
            )

            with self._lock:
                if self._data.get("run_id") != run_id:
                    return
                scan_status = self._data.get("scan_status")
                scan_error = (self._data.get("errors") or {}).get("scan")
                self._data.update({
                    "decision_status": decision_status,
                    "decision_completed_at": self._now(),
                    "decision_summary": summary,
                    "status": scan_status,
                    "operation_status": (
                        "COMPLETED" if success else "DECISION_FAILED"
                    ),
                    "completed_at": self._now(),
                    "errors": {
                        "scan": scan_error,
                        "decision": (
                            summary.get("error")
                            or summary.get("errors")
                            if not success
                            else None
                        ),
                    },
                    "message": (
                        (
                            "Initial scan and decision processing completed."
                            if scan_status == "COMPLETED"
                            else "Partial scan completed; decisions finished "
                            "for persisted qualified plans."
                        )
                        if success
                        else "Scan completed; decision processing needs retry."
                    ),
                })
                self._persist_locked()
        except Exception as exc:
            logger.exception(
                "WEB SCAN | DecisionRunner failed | run_id=%s", run_id
            )
            with self._lock:
                if self._data.get("run_id") != run_id:
                    return
                scan_status = self._data.get("scan_status")
                scan_error = (self._data.get("errors") or {}).get("scan")
                self._data.update({
                    "status": scan_status,
                    "operation_status": "DECISION_FAILED",
                    "decision_status": "FAILED",
                    "decision_completed_at": self._now(),
                    "completed_at": self._now(),
                    "errors": {"scan": scan_error, "decision": str(exc)},
                    "message": (
                        "Scan completed, but decision processing failed. "
                        "Retry decisions without repeating the scan."
                    ),
                })
                self._persist_locked()

    def status(self):
        with self._lock:
            return deepcopy(self._data)


scan_controller = WebScanController()
