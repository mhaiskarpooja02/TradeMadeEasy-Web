
import logging
import math

from config.trading_config import (
    MIN_SCAN_CONFIDENCE,
    DISABLE_NEW_TRADES,
)
from repositories.settings_repository import SettingsRepository
from core.position_sizer import PositionSizer
from core.risk_manager import RiskManager
from core.trade_status import PlanStatus

logger = logging.getLogger(__name__)


class DecisionEngine:

    def __init__(self, trade_repo, settings_repo=None):
        self.trade_repo = trade_repo
        self.settings_repo = settings_repo or SettingsRepository()
        self.sizer = PositionSizer(self.settings_repo)
        self.risk_manager = RiskManager(self.settings_repo)

    @staticmethod
    def _number(value, field):
        try:
            number = float(value)
        except (TypeError, ValueError):
            raise ValueError(f"Invalid {field}")

        if not math.isfinite(number):
            raise ValueError(f"Invalid {field}")

        return number

    def evaluate(self, plan):
        symbol = str(plan.get("symbol") or "").strip().upper()

        try:
            if DISABLE_NEW_TRADES:
                return self._hold("New trades are disabled")

            if not symbol:
                return self._reject("Missing trade symbol")

            side = str(
                plan.get("direction") or "BUY"
            ).strip().upper()

            # Current swing strategy supports BUY trades only.
            if side != "BUY":
                return self._reject(
                    "Only BUY trades are supported"
                )

            entry = self._number(plan.get("entry"), "entry")
            sl = self._number(plan.get("sl"), "stop-loss")
            target = self._number(
                plan.get("target1") or plan.get("target"),
                "target",
            )
            confidence = self._number(
                plan.get("confidence"),
                "confidence",
            )

            indicators = plan.get("indicators") or {}

            atr_value = plan.get("atr")
            if atr_value is None or atr_value == "":
                atr_value = indicators.get("atr")

            atr = (
                self._number(atr_value, "ATR")
                if atr_value is not None and atr_value != ""
                else None
            )

            if min(entry, sl, target) <= 0:
                return self._reject(
                    "Trade prices must be positive"
                )

            if atr is not None and atr <= 0:
                return self._reject("Invalid ATR value")

            if not sl < entry < target:
                return self._reject(
                    "Invalid BUY price levels"
                )

            if not 0 <= confidence <= 10:
                return self._reject(
                    "Confidence must be between 0 and 10"
                )

            if confidence < MIN_SCAN_CONFIDENCE:
                return self._reject(
                    f"Confidence below minimum: {confidence}"
                )

            # Actual active trades must block duplicate entries.
            if self.trade_repo.has_open_trade(
                symbol,
                include_ready=False,
            ):
                return self._hold(
                    "Active trade already exists"
                )

            # Find the existing READY reservation for this symbol.
            existing_ready = (
                self.trade_repo.fetch_ready_by_symbol(symbol)
            )

            exclude_trade_id = (
                existing_ready.get("id")
                if existing_ready
                else None
            )

            sizing = self.sizer.calculate(
                entry_price=entry
            )

            candidate_qty = int(sizing.get("qty") or 0)

            if candidate_qty <= 0:
                return self._reject(
                    "PositionSizer returned zero quantity"
                )

            # Exclude only this symbol's existing READY reservation.
            allowed, reason, final_qty = (
                self.risk_manager.can_take_trade(
                    trade_repo=self.trade_repo,
                    position_value=sizing["position_value"],
                    entry_price=entry,
                    candidate_qty=candidate_qty,
                    stop_loss=sl,
                    exclude_trade_id=exclude_trade_id,
                )
            )

            if not allowed:
                return self._reject(reason)

            final_qty = int(final_qty or 0)

            if final_qty < 4 or final_qty % 4 != 0:
                return self._reject(
                    "RiskManager returned an invalid planned quantity"
                )

            final_value = round(entry * final_qty, 2)
            risk_amount = round(
                abs(entry - sl) * final_qty,
                2,
            )

            trade = {
                "swing_plan_id": plan.get("id"),
                "symbol": symbol,
                "side": side,
                "entry": entry,
                "planned_entry": entry,
                "sl": sl,
                "target": target,
                "qty": final_qty,
                "initial_qty": final_qty,
                "remaining_qty": final_qty,
                "position_value": final_value,
                "risk_amount": risk_amount,
                "atr": atr,
                "confidence": confidence,
                "status": "READY",
                "hold_mode": 0,
                "entry_day": plan.get("entry_day"),
            }

            return {
                "decision": PlanStatus.APPROVED,
                "reason": "OK",
                "trade": trade,
            }

        except ValueError as exc:
            return self._reject(str(exc))

        except Exception as exc:
            logger.exception(
                "Decision failed for %s",
                symbol,
            )
            return self._hold(str(exc))

    @staticmethod
    def _reject(reason):
        return {
            "decision": PlanStatus.REJECTED,
            "reason": reason,
        }

    @staticmethod
    def _hold(reason):
        return {
            "decision": PlanStatus.HOLD,
            "reason": reason,
        }
