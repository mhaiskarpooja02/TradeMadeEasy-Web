
import logging
import threading
import time
from datetime import datetime, time as dtime

logger = logging.getLogger(__name__)


class TradeScheduler:

    def __init__(self, jobs=None):
        self.jobs = jobs or {}

        self.running = False
        self.thread = None

        self.last_scan_date = None
        self.decision_done_date = None
        self.eod_done_date = None

        self.last_morning_minute = None
        self.last_market_bucket = None
        self.last_reconcile_bucket = None

    def start(self):
        if self.running:
            return

        self.running = True
        self.thread = threading.Thread(
            target=self._loop,
            daemon=True
        )
        self.thread.start()

        logger.info("Scheduler started")

    def stop(self):
        self.running = False

        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=5)

        logger.info("Scheduler stopped")

    def _run_job(self, name, **kwargs):
        job = self.jobs.get(name)

        if not job:
            logger.warning("Job not configured: %s", name)
            return

        try:
            logger.info("Starting job: %s", name)
            job(**kwargs)
            logger.info("Completed job: %s", name)

        except Exception:
            logger.exception("Job failed: %s", name)

    @staticmethod
    def _five_minute_bucket(now):
        return now.replace(
            minute=(now.minute // 5) * 5,
            second=0,
            microsecond=0
        )

    def _loop(self):
        while self.running:
            now = datetime.now()
            today = now.date()

            try:
                current_time = now.time()

                # Daily cleanup and scan
                if dtime(7, 0) <= current_time <= dtime(8, 51):
                    if self.last_scan_date != today:
                        self._run_job("cleanup")
                        self._run_job("daily_scan")
                        self.last_scan_date = today

                # Decision processing
                if dtime(9, 15) <= current_time <= dtime(10, 7):
                    if self.decision_done_date != today:
                        self._run_job("decision")
                        self.decision_done_date = today

                # Morning confirmation - once per minute
                if dtime(9, 17) <= current_time <= dtime(10, 15):
                    minute = now.replace(second=0, microsecond=0)

                    if self.last_morning_minute != minute:
                        self._run_job("morning_confirmation")
                        self.last_morning_minute = minute

                # Entry and trade monitoring - every 5 minutes
                if dtime(9, 16) <= current_time <= dtime(15, 25):
                    bucket = self._five_minute_bucket(now)

                    if self.last_market_bucket != bucket:
                        self._run_job("entry_trigger")
                        self._run_job("trade_monitor")
                        self.last_market_bucket = bucket

                # Broker reconciliation - every 5 minutes
                if dtime(9, 16) <= current_time <= dtime(15, 30):
                    bucket = self._five_minute_bucket(now)

                    if self.last_reconcile_bucket != bucket:
                        self._run_job("reconciliation")
                        self.last_reconcile_bucket = bucket

                # End-of-day operations
                if dtime(15, 31) <= current_time <= dtime(18, 55):
                    if self.eod_done_date != today:
                        self._run_job("capital_resync")
                        self._run_job("eod_reports", report_date=today)
                        self.eod_done_date = today

            except Exception:
                logger.exception("Scheduler loop failed")

            time.sleep(10)
