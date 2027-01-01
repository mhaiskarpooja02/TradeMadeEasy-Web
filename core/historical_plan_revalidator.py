from datetime import date, datetime
from zoneinfo import ZoneInfo

from core.market_data_processor import MarketDataProcessor
from core.indicator_calculator import IndicatorCalculator
from core.scan_result_builder import ScanResultBuilder
from utils.logger import get_logger


class HistoricalPlanRevalidator:
    """Recalculate an unowned WATCH plan using completed daily candles."""

    TOLERANCES = {
        "entry": 0.01,
        "sl": 0.01,
        "target1": 0.01,
        "rr": 0.001,
        "atr": 0.01,
        "confidence": 0.01,
    }

    def __init__(
        self,
        plan_repo,
        trade_repo,
        market_data_processor=None,
        result_builder=None,
        indicator_calculator=None,
        today=None,
    ):
        self.plan_repo = plan_repo
        self.trade_repo = trade_repo
        self.market_data_processor = market_data_processor
        self.result_builder = result_builder or ScanResultBuilder()
        self.indicator_calculator = indicator_calculator or IndicatorCalculator()
        self.today = today or date.today()
        self.logger = get_logger(__name__)

    def _processor(self):
        if self.market_data_processor is None:
            from providers.nse_historical_provider import NSEHistoricalProvider
            from providers.symbol_resolver import SymbolResolver

            self.market_data_processor = MarketDataProcessor(
                NSEHistoricalProvider(),
                SymbolResolver(),
            )
        return self.market_data_processor

    def _completed_candles(self, symbol):
        candles = self._processor().fetch_daily_candles({"symbol": symbol})
        completed = []
        for candle in candles or []:
            timestamp = str(candle.get("timestamp") or "")[:10]
            try:
                candle_date = datetime.strptime(timestamp, "%Y-%m-%d").date()
            except ValueError as exc:
                raise ValueError("Historical candle has an invalid date.") from exc
            if candle_date < self.today:
                completed.append(candle)
        return completed

    @staticmethod
    def _close_matches(old, new, tolerance):
        try:
            return abs(float(old) - float(new)) <= tolerance
        except (TypeError, ValueError):
            return False

    def revalidate(self, plan):
        plan_id = int(plan["id"])
        symbol = str(plan.get("symbol") or "").strip().upper()
        if not symbol:
            return {"status": "INVALID", "reason": "Missing plan symbol."}

        linked = self.trade_repo.fetch_by_swing_plan_id(plan_id)
        if linked:
            return {
                "status": "SKIPPED",
                "reason": "Plan is linked to an existing trade; values were not refreshed.",
            }

        if str(plan.get("watchlist_status") or "").strip().upper() != "WATCH":
            return {"status": "SKIPPED", "reason": "Plan is not an eligible WATCH plan."}
        if int(plan.get("watchlist_match_count") or 0) != 1:
            return {"status": "HOLD", "reason": "Exact Watchlist association is missing or ambiguous."}

        try:
            candles = self._completed_candles(symbol)
            recalculated = self.result_builder.build(
                symbol,
                candles,
                # The builder's calculation input is supplied by the caller's
                # scanner seam in normal use; this is populated below.
                self.indicator_calculator.calculate(candles),
            )
        except Exception as exc:
            return {
                "status": "HOLD",
                "reason": f"Historical data unavailable or invalid; retryable: {exc}",
            }

        if not recalculated:
            return {"status": "INVALID", "reason": "Fresh BUY setup no longer qualifies."}

        fields = ("entry", "sl", "target1", "rr", "atr", "confidence")
        changed = any(
            not self._close_matches(
                plan.get(field),
                recalculated.get(field),
                self.TOLERANCES[field],
            )
            for field in fields
        )
        if not changed:
            return {"status": "VALID_UNCHANGED", "plan": plan}

        updates = {field: recalculated.get(field) for field in fields}
        updates["score"] = recalculated.get("confidence")
        refreshed = self.plan_repo.refresh_watch_plan(
            plan_id=plan_id,
            symbol=symbol,
            updates=updates,
            old_values={field: plan.get(field) for field in fields},
            reason="DecisionRunner historical revalidation refreshed BUY setup.",
        )
        if not refreshed:
            return {
                "status": "HOLD",
                "reason": "Plan changed concurrently; retry DecisionRunner.",
            }
        plan.update(updates)
        plan["confidence"] = updates["confidence"]
        return {"status": "VALID_REFRESHED", "plan": plan}
