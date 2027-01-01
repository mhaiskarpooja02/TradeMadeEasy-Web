import logging
import threading
import uuid
from copy import deepcopy
from datetime import datetime
from zoneinfo import ZoneInfo

from core.daily_scanner import DailyScanner
from core.decision_runner import DecisionRunner
from repositories.workflow_run_repository import WorkflowRunRepository


logger = logging.getLogger(__name__)
TRADING_TIMEZONE = ZoneInfo("Asia/Kolkata")


class WebScanController:

    def __init__(
        self,
        run_repo=None,
        scanner_factory=DailyScanner,
        decision_runner_factory=DecisionRunner,
        thread_factory=threading.Thread,
        clock=None,
    ):
        self._lock = threading.RLock()
        self._thread = None
        self._active_stage1_run_id = None
        self._active_decision_run_id = None
        self._clock = clock or (lambda: datetime.now(TRADING_TIMEZONE))
        self._run_repo = run_repo or WorkflowRunRepository()
        self._scanner_factory = scanner_factory
        self._decision_runner_factory = decision_runner_factory
        self._thread_factory = thread_factory
        self._data = self._initial_state()
        self._restore_latest_run()

    def _now(self):
        now = self._clock()
        if now.tzinfo is None:
            now = now.replace(tzinfo=TRADING_TIMEZONE)
        return now.astimezone(TRADING_TIMEZONE).isoformat(
            timespec="seconds"
        )

    def _trading_date(self):
        now = self._clock()
        if now.tzinfo is None:
            now = now.replace(tzinfo=TRADING_TIMEZONE)
        return now.astimezone(TRADING_TIMEZONE).date().isoformat()

    @staticmethod
    def _date_from_timestamp(value):
        if not value:
            return None
        try:
            parsed = datetime.fromisoformat(str(value))
        except ValueError:
            logger.warning(
                "WEB SCAN | Could not parse historical scan start timestamp."
            )
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=TRADING_TIMEZONE)
        return parsed.astimezone(TRADING_TIMEZONE).date().isoformat()

    @staticmethod
    def _initial_state():
        return {
            "run_id": None,
            "status": "IDLE",
            "scan_status": "IDLE",
            "operation_status": "IDLE",
            "decision_status": "NOT_STARTED",
            "scan_trading_date": None,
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

    def _status_locked(self):
        snapshot = deepcopy(self._data)
        snapshot["stage1_active"] = self._active_stage1_run_id is not None
        snapshot["decision_active"] = (
            self._active_decision_run_id is not None
        )
        snapshot["operation_active"] = (
            snapshot["stage1_active"] or snapshot["decision_active"]
        )
        today = self._trading_date()
        snapshot["trading_date"] = today
        snapshot["daily_scan_available"] = (
            not self._run_repo.has_scan_for_trading_date(today)
        )
        snapshot["show_start_scan"] = (
            snapshot["daily_scan_available"] or snapshot["stage1_active"]
        )
        return snapshot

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
        scan_trading_date = self._data.get("scan_trading_date")
        if not scan_trading_date:
            scan_trading_date = self._date_from_timestamp(
                self._data.get("started_at")
            )
            self._data["scan_trading_date"] = scan_trading_date
        if scan_trading_date and self._data.get("run_id"):
            self._run_repo.claim_scan_day(
                scan_trading_date,
                self._data["run_id"],
            )
        self._data.setdefault("scan_progress_received", False)
        self._data.setdefault("scan_loop_completed", False)
        self._data.setdefault("qualified_plan_ids", [])
        self._data.setdefault("decision_eligible", False)
        self._data.setdefault("decision_eligibility_error", None)
        if not isinstance(self._data.get("errors"), dict):
            self._data["errors"] = {
                "scan": self._data.get("errors"),
                "decision": None,
            }

        if (
            stored_operation_status != "RUNNING"
            and self._data.get("decision_status") != "RUNNING"
        ):
            return

        self._data["completed_at"] = self._now()
        scan_status = self._data.get("scan_status")
        decision_status = self._data.get("decision_status")
        if scan_status in {"COMPLETED", "PARTIAL"}:
            self._data["status"] = scan_status
            if decision_status == "RUNNING":
                self._data["operation_status"] = "DECISION_FAILED"
                self._data["decision_status"] = "FAILED"
                self._data.setdefault("errors", {})["decision"] = (
                    "Application restarted while DecisionRunner was running. "
                    "Retry decision processing; the completed scan is retained."
                )
                self._data["message"] = (
                    "Scan completed before restart; DecisionRunner can be "
                    "retried."
                )
            elif decision_status in {"FAILED", "PARTIAL"}:
                self._data["operation_status"] = "DECISION_FAILED"
                self._data["message"] = (
                    "DecisionRunner did not finish before restart; retry is "
                    "available."
                )
            elif decision_status == "COMPLETED":
                self._data["operation_status"] = "COMPLETED"
                self._data["message"] = (
                    "DecisionRunner completed before restart."
                )
            else:
                self._data["operation_status"] = (
                    "COMPLETED"
                    if scan_status == "COMPLETED"
                    else "SCAN_PARTIAL"
                )
                self._data["message"] = (
                    "Initial Scan finished before restart. Run DecisionRunner "
                    "to process current persisted candidates."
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
        def run_target():
            try:
                target(run_id)
            finally:
                with self._lock:
                    if (
                        name == "web-initial-scan"
                        and self._active_stage1_run_id == run_id
                    ):
                        self._active_stage1_run_id = None
                    elif (
                        name in {"web-automatic-decision", "web-decision-retry"}
                        and self._active_decision_run_id == run_id
                    ):
                        self._active_decision_run_id = None

        try:
            worker = self._thread_factory(
                target=run_target,
                args=(),
                daemon=True,
                name=name,
            )
            worker.start()
            self._thread = worker
            return True
        except Exception as exc:
            logger.exception("WEB SCAN | Could not start %s", name)
            with self._lock:
                if (
                    name == "web-initial-scan"
                    and self._active_stage1_run_id == run_id
                ):
                    self._active_stage1_run_id = None
                elif (
                    name in {"web-automatic-decision", "web-decision-retry"}
                    and self._active_decision_run_id == run_id
                ):
                    self._active_decision_run_id = None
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

        with self._lock:
            if (
                self._active_stage1_run_id is not None
                or self._active_decision_run_id is not None
            ):
                return {
                    **self._status_locked(),
                    "success": False,
                    "message": "A scan or decision operation is already running.",
                }

            trading_date = self._trading_date()
            run_id = str(uuid.uuid4())
            if not self._run_repo.claim_scan_day(trading_date, run_id):
                return {
                    **self._status_locked(),
                    "success": False,
                    "message": (
                        "Initial Scan has already been started for trading "
                        f"date {trading_date}."
                    ),
                }

            self._data = self._initial_state()
            now = self._now()
            self._data.update({
                "run_id": run_id,
                "scan_trading_date": trading_date,
                "status": "RUNNING",
                "scan_status": "RUNNING",
                "operation_status": "RUNNING",
                "decision_status": "NOT_STARTED",
                "message": "Initial scan started.",
                "started_at": now,
                "scan_started_at": now,
            })
            self._active_stage1_run_id = run_id
            self._persist_locked()

        self._launch(self._run_scan, run_id, "web-initial-scan")

        return self.status()

    def _begin_decision_locked(self, run_id):
        self._active_decision_run_id = run_id
        scan_error = (self._data.get("errors") or {}).get("scan")
        self._data.update({
            "status": self._data.get("scan_status"),
            "decision_status": "RUNNING",
            "operation_status": "RUNNING",
            "decision_started_at": self._now(),
            "decision_completed_at": None,
            "completed_at": None,
            "errors": {"scan": scan_error, "decision": None},
            "message": (
                "Starting DecisionRunner for current persisted candidates."
            ),
        })
        self._persist_locked()

    def retry_decisions(self):
        with self._lock:
            if (
                self._active_stage1_run_id is not None
                or self._active_decision_run_id is not None
            ):
                return {
                    **self._status_locked(),
                    "success": False,
                    "message": "A scan or decision operation is already running.",
                }
            if (
                not self._data.get("run_id")
                or self._data.get("scan_status")
                not in {"COMPLETED", "PARTIAL"}
            ):
                return {
                    **deepcopy(self._data),
                    "success": False,
                    "message": (
                        "DecisionRunner requires a finished COMPLETED or "
                        "PARTIAL Initial Scan."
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
            self._begin_decision_locked(run_id)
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

        scanned_value = summary.get("scanned")
        if isinstance(scanned_value, bool):
            return False, False, [], (
                "Scanner returned an invalid qualified count."
            )
        try:
            scanned = int(scanned_value)
        except (TypeError, ValueError, OverflowError):
            return False, False, [], (
                "Scanner returned an invalid qualified count."
            )
        if (
            isinstance(scanned_value, float)
            and scanned_value != scanned
        ):
            return False, False, [], (
                "Scanner returned an invalid qualified count."
            )
        if scanned < 0 or scanned != len(results):
            return False, False, [], (
                "Not all qualified scan results were returned for decisions."
            )

        if progress_received:
            loop_completed = processed == total
            summary_processed = summary.get("processed")
            summary_total = summary.get("total")
            if summary_processed is not None or summary_total is not None:
                try:
                    loop_completed = (
                        loop_completed
                        and summary_processed is not None
                        and summary_total is not None
                        and int(summary_processed) == int(summary_total)
                        and int(summary_processed) == processed
                        and int(summary_total) == total
                    )
                except (TypeError, ValueError, OverflowError):
                    loop_completed = False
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
            if (
                summary_processed is not None
                or summary_total is not None
            ):
                try:
                    loop_completed = (
                        summary_processed is not None
                        and summary_total is not None
                        and int(summary_processed) == int(summary_total)
                    )
                except (TypeError, ValueError, OverflowError):
                    loop_completed = False
            else:
                loop_completed = False

        if not loop_completed:
            return False, False, [], (
                f"Scanner loop did not complete ({processed}/{total} items)."
            )

        plan_ids = []
        for item in results:
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("symbol"), str)
                or not item["symbol"].strip()
            ):
                return True, False, [], (
                    "A qualified scan result is missing its symbol."
                )
            raw_plan_id = item.get("swing_plan_id")
            if isinstance(raw_plan_id, bool):
                return True, False, [], (
                    "A qualified scan result has an invalid swing plan ID."
                )
            try:
                plan_id = int(raw_plan_id)
            except (TypeError, ValueError, OverflowError):
                return True, False, [], (
                    "A qualified scan result is missing its persisted "
                    "swing plan ID."
                )
            if (
                isinstance(raw_plan_id, float)
                and raw_plan_id != plan_id
            ):
                return True, False, [], (
                    "A qualified scan result has an invalid swing plan ID."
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
        start_decision = False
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
                        or f"DecisionRunner is unavailable after a "
                        f"{scan_status} scan."
                    )
                    self._data["completed_at"] = self._now()
                    self._persist_locked()
                    return

                if scan_status == "PARTIAL" and not decision_eligible:
                    self._data["operation_status"] = "SCAN_PARTIAL"
                    self._data["errors"]["scan"] = (
                        eligibility_error or self._data["errors"]["scan"]
                    )
                    self._data["message"] = (
                        eligibility_error
                        or "DecisionRunner was not started because the "
                        "partial scan was not eligible."
                    )
                    self._data["completed_at"] = self._now()
                    self._persist_locked()
                    return

                self._begin_decision_locked(run_id)
                self._data["message"] = (
                    "Initial Scan finished. DecisionRunner started "
                    "automatically for the persisted candidates."
                )
                self._persist_locked()
                start_decision = True

            if start_decision:
                self._launch(
                    self._run_decisions,
                    run_id,
                    "web-automatic-decision",
                )
            return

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

    @staticmethod
    def _candidate_plan_ids(raw_plan_ids):
        if not isinstance(raw_plan_ids, list):
            raise ValueError(
                "DecisionRunner candidate selection returned an invalid list."
            )

        plan_ids = []
        for raw_plan_id in raw_plan_ids:
            if isinstance(raw_plan_id, bool):
                raise ValueError(
                    "DecisionRunner candidate selection returned an "
                    "invalid plan ID."
                )
            try:
                plan_id = int(raw_plan_id)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError(
                    "DecisionRunner candidate selection returned an "
                    "invalid plan ID."
                ) from exc
            if plan_id <= 0 or (
                isinstance(raw_plan_id, float)
                and raw_plan_id != plan_id
            ):
                raise ValueError(
                    "DecisionRunner candidate selection returned an "
                    "invalid plan ID."
                )
            plan_ids.append(plan_id)

        if len(set(plan_ids)) != len(plan_ids):
            raise ValueError(
                "DecisionRunner candidate selection returned duplicate "
                "plan IDs."
            )
        return plan_ids

    @staticmethod
    def _decision_response_error(summary, requested_plan_ids):
        if not isinstance(summary, dict):
            return "DecisionRunner returned a non-dictionary response."

        raw_status = summary.get("status")
        if not isinstance(raw_status, str) or not raw_status.strip():
            return "DecisionRunner response is missing a status."
        runner_status = raw_status.strip().upper()
        if runner_status not in {"COMPLETED", "PARTIAL", "FAILED"}:
            return (
                "DecisionRunner returned an unknown status: "
                f"{raw_status!r}."
            )

        raw_processed = summary.get("processed")
        if isinstance(raw_processed, bool):
            return "DecisionRunner returned an invalid processed count."
        try:
            processed = int(raw_processed)
        except (TypeError, ValueError, OverflowError):
            return "DecisionRunner returned an invalid processed count."
        if (
            isinstance(raw_processed, float)
            and raw_processed != processed
        ):
            return "DecisionRunner returned an invalid processed count."
        if processed != len(requested_plan_ids):
            return (
                "DecisionRunner processed "
                f"{processed} of {len(requested_plan_ids)} requested plans."
            )

        results = summary.get("results")
        if not isinstance(results, list):
            return "DecisionRunner response results must be a list."
        if len(results) != len(requested_plan_ids):
            return (
                "DecisionRunner returned "
                f"{len(results)} outcomes for "
                f"{len(requested_plan_ids)} requested plans."
            )

        expected_ids = set(requested_plan_ids)
        returned_ids = set()
        failed_results = 0
        valid_result_statuses = {
            "APPROVED", "HOLD", "REJECTED", "EXPIRED", "SKIPPED", "FAILED"
        }
        for result in results:
            if not isinstance(result, dict):
                return "DecisionRunner returned a malformed per-plan result."

            raw_plan_id = result.get("plan_id")
            if isinstance(raw_plan_id, bool):
                return "DecisionRunner returned a result with an invalid ID."
            try:
                plan_id = int(raw_plan_id)
            except (TypeError, ValueError, OverflowError):
                return "DecisionRunner returned a result with an invalid ID."
            if (
                plan_id <= 0
                or (
                    isinstance(raw_plan_id, float)
                    and raw_plan_id != plan_id
                )
            ):
                return "DecisionRunner returned a result with an invalid ID."
            if plan_id not in expected_ids:
                return (
                    "DecisionRunner returned an unrequested plan ID: "
                    f"{plan_id}."
                )
            if plan_id in returned_ids:
                return (
                    "DecisionRunner returned duplicate outcomes for plan "
                    f"{plan_id}."
                )
            returned_ids.add(plan_id)

            raw_result_status = result.get("status")
            if not isinstance(raw_result_status, str):
                return (
                    f"DecisionRunner returned an invalid outcome for plan "
                    f"{plan_id}."
                )
            result_status = raw_result_status.strip().upper()
            if result_status not in valid_result_statuses:
                return (
                    f"DecisionRunner returned unknown outcome "
                    f"{raw_result_status!r} for plan {plan_id}."
                )
            if result_status == "FAILED":
                failed_results += 1

        missing_ids = expected_ids - returned_ids
        if missing_ids:
            return (
                "DecisionRunner did not return outcomes for plan IDs: "
                f"{sorted(missing_ids)}."
            )

        raw_failed = summary.get("failed")
        if isinstance(raw_failed, bool):
            return "DecisionRunner returned an invalid failed count."
        try:
            failed = int(raw_failed)
        except (TypeError, ValueError, OverflowError):
            return "DecisionRunner returned an invalid failed count."
        if failed != failed_results:
            return (
                "DecisionRunner failed count does not match its per-plan "
                "results."
            )
        if runner_status == "COMPLETED" and failed:
            return (
                "DecisionRunner reported COMPLETED with failed plan results."
            )
        if runner_status == "PARTIAL" and not failed:
            return (
                "DecisionRunner reported PARTIAL without failed plan results."
            )
        return None

    def _run_decisions(self, run_id):
        runner = None
        try:
            with self._lock:
                if self._data.get("run_id") != run_id:
                    return

            runner = self._decision_runner_factory()
            try:
                with self._lock:
                    persisted_plan_ids = self._data.get(
                        "qualified_plan_ids"
                    )
                if persisted_plan_ids is None:
                    persisted_plan_ids = runner.select_candidate_plan_ids()
                plan_ids = self._candidate_plan_ids(persisted_plan_ids)
            except Exception:
                close = getattr(runner, "close", None)
                if callable(close):
                    close()
                raise

            summary = runner.run(plan_ids=plan_ids)
            response_error = self._decision_response_error(
                summary,
                plan_ids,
            )
            runner_status = (
                str(summary["status"]).strip().upper()
                if response_error is None
                else "FAILED"
            )
            success = response_error is None and runner_status == "COMPLETED"
            decision_status = runner_status if response_error is None else "FAILED"

            with self._lock:
                if self._data.get("run_id") != run_id:
                    return
                scan_status = self._data.get("scan_status")
                scan_error = (self._data.get("errors") or {}).get("scan")
                summary_errors = (
                    summary.get("error") or summary.get("errors")
                    if isinstance(summary, dict)
                    else None
                )
                if response_error:
                    decision_error = (
                        {
                            "validation_error": response_error,
                            "runner_errors": summary_errors,
                        }
                        if summary_errors
                        else response_error
                    )
                else:
                    decision_error = (
                        summary_errors
                        or f"DecisionRunner returned {runner_status}."
                        if not success
                        else None
                    )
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
                        "decision": decision_error,
                    },
                    "message": (
                        "DecisionRunner completed for all current persisted "
                        "candidates."
                        if success
                        else (
                            "DecisionRunner response could not be validated; "
                            "review errors and retry."
                            if response_error
                            else "DecisionRunner did not complete successfully; "
                            "review per-plan results and retry."
                        )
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
                        "DecisionRunner failed. Review the error and retry "
                        "without repeating Initial Scan."
                    ),
                })
                self._persist_locked()

    def status(self):
        with self._lock:
            return self._status_locked()


scan_controller = WebScanController()
