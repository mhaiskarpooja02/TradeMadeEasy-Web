"""Isolated HTTP coverage for Initial Scanner navigation and access."""

import importlib
import os
import re
import sqlite3
import sys
import tempfile
import unittest
from copy import deepcopy
from datetime import datetime
from unittest.mock import patch


class _MemoryWorkflowRunRepository:
    def __init__(self):
        self.scan_days = set()

    def fetch_latest_run(self):
        return None

    def save_run(self, _run):
        return None

    def claim_scan_day(self, trading_date, _run_id):
        if trading_date in self.scan_days:
            return False
        self.scan_days.add(trading_date)
        return True

    def has_scan_for_trading_date(self, trading_date):
        return trading_date in self.scan_days

    def close(self):
        return None


class _PersistedWorkflowRunRepository:
    def __init__(self, latest):
        self.latest = deepcopy(latest)
        self.runs = [deepcopy(latest)] if latest else []
        self.scan_days = set()

    def fetch_latest_run(self):
        return deepcopy(self.latest)

    def save_run(self, run):
        self.latest = deepcopy(run)
        self.runs.append(deepcopy(run))

    def claim_scan_day(self, trading_date, _run_id):
        if trading_date in self.scan_days:
            return False
        self.scan_days.add(trading_date)
        return True

    def has_scan_for_trading_date(self, trading_date):
        return trading_date in self.scan_days


def _fixed_clock(value):
    instant = datetime.fromisoformat(value)
    return lambda: instant

class _DeferredThread:
    created = []

    def __init__(self, target, args, **_kwargs):
        self.target = target
        self.args = args
        self.started = False
        self.created.append(self)

    def start(self):
        self.started = True


def _persisted_partial_run():
    return {
        "run_id": "persisted-partial-run",
        "status": "PARTIAL",
        "scan_status": "PARTIAL",
        "operation_status": "DECISION_FAILED",
        "decision_status": "PARTIAL",
        "processed": 329,
        "total": 329,
        "scan_loop_completed": True,
        "decision_eligible": True,
        "qualified_plan_ids": [715],
        "results": [{"symbol": "TEST-EQ", "swing_plan_id": 715}],
        "decision_summary": {"failed": 1},
        "errors": {"scan": None, "decision": "Prior decision failure"},
        "message": "DecisionRunner did not complete successfully.",
        "started_at": "2026-12-29T17:39:14+05:30",
        "completed_at": "2027-01-01T09:55:10+05:30",
    }


def _load_web_main():
    if "web.main" in sys.modules:
        return importlib.import_module("web.main")

    workflow_repository = importlib.import_module(
        "repositories.workflow_run_repository"
    )
    with patch.object(
        workflow_repository,
        "WorkflowRunRepository",
        _MemoryWorkflowRunRepository,
    ):
        return importlib.import_module("web.main")


class InitialScannerVisibilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from fastapi.testclient import TestClient

        cls.web_main = _load_web_main()
        cls.client = TestClient(cls.web_main.app)
        cls.idle_scan = {
            "run_id": None,
            "status": "IDLE",
            "scan_status": "IDLE",
            "operation_status": "IDLE",
            "decision_status": "NOT_STARTED",
            "scan_trading_date": None,
            "trading_date": "2027-01-01",
            "daily_scan_available": True,
            "show_start_scan": True,
            "stage1_active": False,
            "decision_active": False,
            "operation_active": False,
            "processed": 0,
            "total": 0,
            "total_symbols": 0,
            "scanned": 0,
            "failed": 0,
            "results": [],
            "errors": {"scan": None, "decision": None},
            "decision_summary": {},
            "message": "No scan has been started.",
            "started_at": None,
            "completed_at": None,
        }

    def request_scanner(self):
        with patch.object(
            self.web_main.scan_controller,
            "status",
            return_value=self.idle_scan,
        ):
            return self.client.get("/scanner")

    def test_scanner_menu_is_visible_under_operation(self):
        response = self.request_scanner()

        self.assertEqual(response.status_code, 200)
        self.assertRegex(
            response.text,
            r'(?s)<details class="nav-submenu" open>\s*'
            r'<summary[^>]*>\s*.*?Operation',
        )
        self.assertIn(
            'href="/scanner" class="nav-link active" title="Scanner"',
            response.text,
        )

    def test_scanner_route_is_accessible_in_paper_mode(self):
        with patch("config.trading_config.PAPER_TRADE", True), patch(
            "config.trading_config.LIVE_TRADING_ENABLED", False
        ):
            response = self.request_scanner()

        self.assertEqual(response.status_code, 200)
        self.assertIn("Initial Scan and Decision Preparation", response.text)

    def test_start_scan_is_enabled_while_trade_monitor_is_stopped(self):
        class StoppedMonitor:
            def status(self):
                return {"state": "STOPPED"}

        with patch.object(
            self.web_main,
            "monitor_controller",
            StoppedMonitor(),
        ), patch("config.trading_config.PAPER_TRADE", True):
            self.assertEqual(
                self.web_main.monitor_controller.status()["state"],
                "STOPPED",
            )
            response = self.request_scanner()

        self.assertEqual(response.status_code, 200)
        button = re.search(
            r'<button[^>]*id="start-scan-button"[^>]*>',
            response.text,
        )
        self.assertIsNotNone(button)
        self.assertNotIn("disabled", button.group(0))
        self.assertNotIn("hidden", button.group(0))
        self.assertIn("Run Initial Scan", response.text)
        self.assertIn('onclick="startInitialScan()"', button.group(0))
        self.assertIn('fetch(url, { method: "POST" })', response.text)
        self.assertIn('await startScanRequest("/api/scan/start")', response.text)

    def test_initial_scan_button_is_prominent_before_status_kpis(self):
        response = self.request_scanner()
        html = response.text
        button_start = html.index('id="start-scan-button"')
        kpis_start = html.index('<div class="kpis">')

        self.assertLess(button_start, kpis_start)
        self.assertIn('class="scanner-start-button"', html)
        self.assertIn('aria-describedby="scan-action-description"', html)
        self.assertIn("PAPER-safe", html)

    def test_initial_scan_button_remains_visible_in_mobile_layout(self):
        response = self.request_scanner()
        css_response = self.client.get("/static/style.css")

        self.assertEqual(css_response.status_code, 200)
        self.assertIn(
            ".scanner-start-button { width: 100%; }",
            css_response.text,
        )
        self.assertIn(
            "@media (max-width: 800px)",
            css_response.text,
        )

    def test_live_disabled_does_not_hide_scanner_or_start_control(self):
        with patch("config.trading_config.PAPER_TRADE", True), patch(
            "config.trading_config.LIVE_TRADING_ENABLED", False
        ), patch.object(self.web_main, "ENGINE_STARTED", False):
            response = self.request_scanner()

        self.assertEqual(response.status_code, 200)
        self.assertIn(
            'href="/scanner" class="nav-link active" title="Scanner"',
            response.text,
        )
        button = re.search(
            r'<button[^>]*id="start-scan-button"[^>]*>',
            response.text,
        )
        self.assertIsNotNone(button)
        self.assertNotIn("disabled", button.group(0))

    def test_persisted_partial_decision_failure_hides_button_same_day(self):
        state = _persisted_partial_run()
        state.update({
            "scan_trading_date": "2027-01-01",
            "trading_date": "2027-01-01",
            "daily_scan_available": False,
            "show_start_scan": False,
            "stage1_active": False,
            "decision_active": False,
            "operation_active": False,
        })
        with patch.object(
            self.web_main.scan_controller,
            "status",
            return_value=state,
        ):
            api_response = self.client.get("/api/scan/status")
            page_response = self.client.get("/scanner")

        self.assertEqual(api_response.status_code, 200)
        self.assertEqual(api_response.json()["scan_status"], "PARTIAL")
        self.assertEqual(api_response.json()["operation_status"], "DECISION_FAILED")
        self.assertFalse(api_response.json()["operation_active"])
        self.assertFalse(api_response.json()["daily_scan_available"])
        self.assertEqual(page_response.status_code, 200)
        self.assertRegex(
            page_response.text,
            r'<button[^>]*id="start-scan-button"[^>]*\shidden',
        )

    def test_stage_one_running_keeps_button_visible_and_disabled(self):
        state = dict(self.idle_scan)
        state.update({
            "daily_scan_available": False,
            "show_start_scan": True,
            "stage1_active": True,
            "operation_active": True,
        })
        with patch.object(
            self.web_main.scan_controller,
            "status",
            return_value=state,
        ):
            response = self.client.get("/scanner")

        button = re.search(
            r'<button[^>]*id="start-scan-button"[^>]*>',
            response.text,
        )
        self.assertIsNotNone(button)
        self.assertIn("disabled", button.group(0))
        self.assertNotIn("hidden", button.group(0))

    def test_start_api_allows_failed_prior_run_and_serializes_stage_one(self):
        from web.scan_control import WebScanController

        _DeferredThread.created = []
        repository = _PersistedWorkflowRunRepository(
            _persisted_partial_run()
        )

        class ScannerMustNotRunInThisTest:
            def run(self, **_kwargs):
                raise AssertionError(
                    "The API test must not execute a real scanner."
                )

        controller = WebScanController(
            run_repo=repository,
            scanner_factory=ScannerMustNotRunInThisTest,
            thread_factory=_DeferredThread,
            clock=_fixed_clock("2027-01-02T10:00:00+05:30"),
        )

        with patch.object(self.web_main, "scan_controller", controller):
            first_response = self.client.post("/api/scan/start")
            second_response = self.client.post("/api/scan/start")
            status_response = self.client.get("/api/scan/status")

        self.assertEqual(first_response.status_code, 200)
        first = first_response.json()
        self.assertEqual(first["scan_status"], "RUNNING")
        self.assertTrue(first["stage1_active"])
        self.assertTrue(first["operation_active"])
        self.assertFalse(first["daily_scan_available"])
        self.assertTrue(first["show_start_scan"])
        self.assertNotEqual(first["run_id"], "persisted-partial-run")

        self.assertEqual(second_response.status_code, 200)
        second = second_response.json()
        self.assertFalse(second["success"])
        self.assertTrue(second["operation_active"])
        self.assertEqual(
            second["message"],
            "A scan or decision operation is already running.",
        )
        self.assertEqual(len(_DeferredThread.created), 1)
        self.assertTrue(_DeferredThread.created[0].started)
        self.assertEqual(status_response.json()["run_id"], first["run_id"])
        self.assertTrue(status_response.json()["operation_active"])
        self.assertEqual(len(repository.runs), 2)
        self.assertEqual(
            repository.runs[0]["run_id"],
            "persisted-partial-run",
        )

    def test_completed_failed_and_interrupted_runs_can_be_restarted(self):
        from web.scan_control import WebScanController

        prior_states = (
            ("COMPLETED", "COMPLETED", "COMPLETED", "COMPLETED"),
            ("FAILED", "FAILED", "FAILED", "NOT_STARTED"),
            ("INTERRUPTED", "INTERRUPTED", "INTERRUPTED", "NOT_STARTED"),
        )
        for index, (
            status,
            scan_status,
            operation_status,
            decision_status,
        ) in enumerate(prior_states):
            with self.subTest(scan_status=scan_status):
                _DeferredThread.created = []
                prior = _persisted_partial_run()
                prior.update({
                    "run_id": f"prior-{index}",
                    "status": status,
                    "scan_status": scan_status,
                    "operation_status": operation_status,
                    "decision_status": decision_status,
                })
                repository = _PersistedWorkflowRunRepository(prior)
                controller = WebScanController(
                    run_repo=repository,
                    thread_factory=_DeferredThread,
                    clock=_fixed_clock("2027-01-02T10:00:00+05:30"),
                )

                result = controller.start()

                self.assertEqual(result["scan_status"], "RUNNING")
                self.assertTrue(result["stage1_active"])
                self.assertEqual(len(_DeferredThread.created), 1)
                self.assertEqual(repository.runs[0]["run_id"], f"prior-{index}")

    def test_terminal_completed_and_partial_runs_hide_and_reject_same_day(self):
        from web.scan_control import WebScanController

        for scan_status, decision_status, operation_status in (
            ("COMPLETED", "FAILED", "DECISION_FAILED"),
            ("PARTIAL", "PARTIAL", "DECISION_FAILED"),
        ):
            with self.subTest(scan_status=scan_status):
                prior = _persisted_partial_run()
                prior.update({
                    "status": scan_status,
                    "scan_status": scan_status,
                    "scan_trading_date": "2027-01-01",
                    "decision_status": decision_status,
                    "operation_status": operation_status,
                })
                repository = _PersistedWorkflowRunRepository(prior)
                controller = WebScanController(
                    run_repo=repository,
                    thread_factory=_DeferredThread,
                    clock=_fixed_clock("2027-01-01T16:00:00+05:30"),
                )

                with patch.object(self.web_main, "scan_controller", controller):
                    page = self.client.get("/scanner")
                    status = self.client.get("/api/scan/status").json()
                    response = self.client.post("/api/scan/start")

                button = re.search(
                    r'<button[^>]*id="start-scan-button"[^>]*>',
                    page.text,
                )
                self.assertIsNotNone(button)
                self.assertIn("hidden", button.group(0))
                self.assertEqual(status["scan_status"], scan_status)
                self.assertFalse(status["daily_scan_available"])
                self.assertFalse(status["show_start_scan"])
                self.assertFalse(response.json()["success"])
                self.assertIn(
                    "already been started for trading date 2027-01-01",
                    response.json()["message"],
                )

    def test_daily_restriction_survives_restart_and_resets_next_ist_date(self):
        from repositories.workflow_run_repository import WorkflowRunRepository
        from web.scan_control import WebScanController

        class ScannerMustNotRun:
            def run(self, **_kwargs):
                raise AssertionError(
                    "The test must not execute a real scanner."
                )

        _DeferredThread.created = []
        with tempfile.TemporaryDirectory() as directory:
            db_path = os.path.join(directory, "workflow.sqlite")
            sqlite3.connect(db_path).close()
            first_repository = WorkflowRunRepository(db_path=db_path)
            first_controller = WebScanController(
                run_repo=first_repository,
                scanner_factory=ScannerMustNotRun,
                thread_factory=_DeferredThread,
                clock=_fixed_clock("2027-01-01T23:55:00+05:30"),
            )

            first = first_controller.start()
            self.assertEqual(first["scan_trading_date"], "2027-01-01")
            self.assertTrue(first["stage1_active"])
            self.assertFalse(first["daily_scan_available"])
            self.assertEqual(len(_DeferredThread.created), 1)

            restarted_repository = WorkflowRunRepository(db_path=db_path)
            restarted = WebScanController(
                run_repo=restarted_repository,
                scanner_factory=ScannerMustNotRun,
                thread_factory=_DeferredThread,
                clock=_fixed_clock("2027-01-01T23:59:00+05:30"),
            )
            self.assertEqual(restarted.status()["scan_status"], "INTERRUPTED")
            self.assertFalse(restarted.status()["daily_scan_available"])
            same_day = restarted.start()
            self.assertFalse(same_day["success"])
            self.assertIn("2027-01-01", same_day["message"])
            self.assertEqual(len(_DeferredThread.created), 1)

            next_day_repository = WorkflowRunRepository(db_path=db_path)
            next_day = WebScanController(
                run_repo=next_day_repository,
                scanner_factory=ScannerMustNotRun,
                thread_factory=_DeferredThread,
                clock=_fixed_clock("2027-01-02T00:01:00+05:30"),
            )
            self.assertTrue(next_day.status()["daily_scan_available"])
            accepted = next_day.start()
            self.assertEqual(accepted["scan_trading_date"], "2027-01-02")
            self.assertTrue(accepted["stage1_active"])
            self.assertEqual(len(_DeferredThread.created), 2)

            connection = sqlite3.connect(db_path)
            try:
                run_count = connection.execute(
                    "SELECT COUNT(*) FROM tradefriend_workflow_runs"
                ).fetchone()[0]
                scan_days = connection.execute(
                    "SELECT trading_date FROM tradefriend_initial_scan_days "
                    "ORDER BY trading_date"
                ).fetchall()
            finally:
                connection.close()
            self.assertEqual(run_count, 2)
            self.assertEqual(
                scan_days,
                [("2027-01-01",), ("2027-01-02",)],
            )


if __name__ == "__main__":
    unittest.main()
