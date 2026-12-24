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

        if stored_operation_status != "RUNNING":
            return

        self._data["completed_at"] = self._now()
        if self._data.get("scan_status") == "COMPLETED":
            self._data["status"] = "COMPLETED"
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
                self._data.get("scan_status") == "COMPLETED"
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
        self._data.update({
            "status": self._data.get("scan_status"),
            "decision_status": "RUNNING",
            "operation_status": "RUNNING",
            "decision_started_at": self._now(),
            "decision_completed_at": None,
            "completed_at": None,
            "errors": {"scan": None, "decision": None},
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
            if self._data.get("scan_status") != "COMPLETED":
                return {
                    **deepcopy(self._data),
                    "success": False,
                    "message": (
                        "Decision retry requires a completed scan. "
                        "Run Initial Scan first."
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
            self._data["status"] = "RUNNING"
            self._data["scan_status"] = "RUNNING"
            self._data["operation_status"] = "RUNNING"
            self._persist_locked()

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
                self._data.update(summary)
                self._data["scan_status"] = scan_status
                self._data["status"] = scan_status
                self._data["operation_status"] = (
                    "RUNNING" if scan_status == "COMPLETED" else scan_status
                )
                self._data["scan_completed_at"] = self._now()
                self._data["errors"]["scan"] = (
                    summary.get("error") or summary.get("failed_symbols")
                    if scan_status != "COMPLETED"
                    else None
                )
                self._data["decision_status"] = "NOT_STARTED"
                self._data["message"] = (
                    "Scan completed; decision processing is pending."
                    if scan_status == "COMPLETED"
                    else self._data.get("message")
                )
                # Known limitation: a process crash after DailyScanner has
                # persisted its plans/Watchlist changes but before this
                # completion checkpoint can make the next manual scan repeat
                # scanner persistence and potentially create duplicate plans.
                # Scanner-level idempotency is intentionally deferred.
                # Persist successful scan completion before decision work so a
                # restart can retry decisions without repeating the scan.
                self._persist_locked()
                if scan_status != "COMPLETED":
                    self._data["status"] = scan_status
                    self._data["operation_status"] = (
                        "SCAN_PARTIAL" if scan_status == "PARTIAL" else "FAILED"
                    )
                    self._data["decision_status"] = "NOT_STARTED"
                    self._data["message"] = (
                        "DecisionRunner was not started because the scan "
                        f"status was {scan_status}."
                    )
                    self._data["completed_at"] = self._now()
                    self._persist_locked()
                    return

                self._data.update({
                    "status": "COMPLETED",
                    "scan_status": "COMPLETED",
                    "operation_status": "RUNNING",
                    "decision_status": "RUNNING",
                    "decision_started_at": self._now(),
                    "message": "Scan completed; decision processing started.",
                })
                self._persist_locked()

            self._run_decisions(run_id)

        except Exception as exc:
            logger.exception("WEB SCAN | Stage 1 failed | run_id=%s", run_id)
            with self._lock:
                if self._data.get("run_id") != run_id:
                    return
                if self._data.get("scan_status") == "COMPLETED":
                    self._data["status"] = "COMPLETED"
                    self._data["operation_status"] = "DECISION_FAILED"
                    self._data["decision_status"] = "FAILED"
                    self._data["errors"]["decision"] = str(exc)
                else:
                    self._data["status"] = "FAILED"
                    self._data["scan_status"] = "FAILED"
                    self._data["operation_status"] = "FAILED"
                    self._data["errors"]["scan"] = str(exc)
                self._data["message"] = str(exc)
                self._data["completed_at"] = self._now()
                self._persist_locked()

    def _run_decisions(self, run_id):
        try:
            runner = self._decision_runner_factory()
            summary = runner.run()
            if not isinstance(summary, dict):
                summary = {"status": "COMPLETED"}

            decision_status = str(
                summary.get("status", "COMPLETED")
            ).upper()
            success = decision_status == "COMPLETED"
            with self._lock:
                if self._data.get("run_id") != run_id:
                    return
                self._data.update({
                    "decision_status": "COMPLETED" if success else "PARTIAL",
                    "decision_completed_at": self._now(),
                    "decision_summary": summary,
                    "status": "COMPLETED",
                    "scan_status": "COMPLETED",
                    "operation_status": (
                        "COMPLETED" if success else "DECISION_FAILED"
                    ),
                    "completed_at": self._now(),
                    "errors": {
                        "scan": None,
                        "decision": (
                            summary.get("error")
                            or summary.get("errors")
                            if not success
                            else None
                        ),
                    },
                    "message": (
                        "Initial scan and decision processing completed."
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
                self._data.update({
                    "status": "COMPLETED",
                    "scan_status": "COMPLETED",
                    "operation_status": "DECISION_FAILED",
                    "decision_status": "FAILED",
                    "decision_completed_at": self._now(),
                    "completed_at": self._now(),
                    "errors": {"scan": None, "decision": str(exc)},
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
