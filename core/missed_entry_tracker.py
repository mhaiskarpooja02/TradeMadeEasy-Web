"""PAPER shadow-only missed-entry LTP tracking service."""

import logging

from repositories.missed_entry_repository import MissedEntryRepository
from core.entry_eligibility import ENTRY_PRICE_TOLERANCE


logger = logging.getLogger(__name__)


class MissedEntryTracker:
    """Record READY-trade observations without affecting trade decisions."""

    def __init__(self, repository=None):
        self.repository = repository or MissedEntryRepository()

    @staticmethod
    def _number(value):
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return number if number > 0 else None

    def observe(
        self,
        *,
        trade,
        planned_entry,
        ltp=None,
        observed_at=None,
        data_quality="VALID",
        data_quality_reason=None,
    ):
        """Record one observation; exceptions are intentionally caller-isolated."""
        trade_id = trade.get("id")
        swing_plan_id = trade.get("swing_plan_id")
        symbol = str(trade.get("symbol") or "").strip().upper()
        planned_entry = self._number(planned_entry)
        swing_plan_id = self._number(swing_plan_id)
        if trade_id is None or swing_plan_id is None or not symbol:
            raise ValueError("READY trade lacks exact tracking identity.")
        if planned_entry is None:
            raise ValueError("READY trade lacks a valid planned entry.")

        maximum = planned_entry + ENTRY_PRICE_TOLERANCE
        trading_date = (
            observed_at.date().isoformat()
            if observed_at is not None
            else None
        )
        if trading_date is None:
            from utils.trading_time import current_market_time
            trading_date = current_market_time().date().isoformat()

        return self.repository.observe(
            trade_id=int(trade_id),
            swing_plan_id=int(swing_plan_id),
            symbol=symbol,
            trading_date=trading_date,
            planned_entry=planned_entry,
            maximum_permitted_entry=maximum,
            ltp=ltp,
            observed_at=observed_at,
            data_quality=data_quality,
            data_quality_reason=data_quality_reason,
        )

    def close_eod(self, trading_date, *, now=None):
        return self.repository.close_eod(trading_date, now=now)

    def close(self):
        close = getattr(self.repository, "close", None)
        if callable(close):
            close()
