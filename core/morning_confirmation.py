
import json
from datetime import datetime

from config.paths import PROJECT_ROOT
from config.trading_config import MORNING_CONFIRM_TIMES
from repositories.trade_repository import TradeRepository
from utils.logger import get_logger
from utils.trading_time import (
    MARKET_TIMEZONE,
    current_market_time,
    is_trading_day,
)

logger = get_logger(__name__)


class MorningConfirmation:
    STATE_FILE = (
        PROJECT_ROOT / "dbdata" / "morning_confirmation_state.json"
    )

    def __init__(self, trade_repo=None):
        self.trade_repo = trade_repo or TradeRepository()

    def _get_slot(self, now):
        for hour, minute in MORNING_CONFIRM_TIMES:
            if (now.hour, now.minute) == (hour, minute):
                return f"{hour:02d}:{minute:02d}"

        return None

    def _load_state(self):
        if not self.STATE_FILE.exists():
            return {}

        try:
            with self.STATE_FILE.open("r", encoding="utf-8") as file:
                state = json.load(file)

            return state if isinstance(state, dict) else {}

        except (OSError, json.JSONDecodeError):
            logger.exception("Could not load morning confirmation state")
            raise

    def _save_state(self, state):
        self.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)

        with self.STATE_FILE.open("w", encoding="utf-8") as file:
            json.dump(state, file, indent=2)

    def run(self, now=None):
        now = now or current_market_time()

        if now.tzinfo is None:
            now = now.replace(tzinfo=MARKET_TIMEZONE)
        else:
            now = now.astimezone(MARKET_TIMEZONE)

        if not is_trading_day(now):
            return {"status": "NOT_TRADING_DAY"}

        slot = self._get_slot(now)

        if slot is None:
            return {"status": "NOT_SCHEDULED"}

        run_key = f"{now.date().isoformat()}_{slot}"

        state = self._load_state()

        if state.get(run_key):
            return {"status": "ALREADY_COMPLETED"}

        trades = self.trade_repo.fetch_ready_trades()

        confirmed = 0
        skipped = 0

        for trade in trades:
            trade_id = trade["id"]

            try:
                if self.trade_repo.mark_confirmed(trade_id):
                    confirmed += 1
                else:
                    skipped += 1

            except Exception:
                logger.exception(
                    "Morning confirmation failed for trade %s",
                    trade_id,
                )
                raise

        state[run_key] = {
            "completed_at": now.isoformat(),
            "confirmed": confirmed,
            "skipped": skipped,
        }

        self._save_state(state)

        result = {
            "status": "COMPLETED",
            "slot": slot,
            "confirmed": confirmed,
            "skipped": skipped,
        }

        logger.info("Morning confirmation completed: %s", result)

        return result
