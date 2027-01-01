from config import trading_config
from utils.logger import get_logger


logger = get_logger(__name__)


class TrailingStopManager:

    def __init__(self, trade_repo):
        self.trade_repo = trade_repo

    @staticmethod
    def _hold_mode(trade):
        value = trade.get("hold_mode", 0)

        if hasattr(value, "value"):
            value = value.value

        try:
            value = int(value)
        except (TypeError, ValueError):
            value = str(value).split(".")[-1].upper()
            return {
                "OPEN": "OPEN",
                "PARTIAL": "PARTIAL",
                "RUNNER": "RUNNER",
            }.get(value, "UNKNOWN")

        return {
            0: "OPEN",
            1: "PARTIAL",
            2: "RUNNER",
        }.get(value, "UNKNOWN")

    @staticmethod
    def _improves_stop(side, candidate, existing):
        if side == "BUY":
            return candidate > existing
        return candidate < existing

    def _save_stop(self, trade_id, side, old_sl, new_sl, reason):
        new_sl = round(float(new_sl), 2)

        if not self._improves_stop(side, new_sl, old_sl):
            return {
                "trade_id": trade_id,
                "status": "UNCHANGED",
                "stop_loss": old_sl,
            }

        updated = self.trade_repo.update_sl(
            trade_id,
            new_sl,
            new_sl,
        )

        if not updated:
            raise RuntimeError(
                f"Could not update stop-loss for trade {trade_id}."
            )

        logger.info(
            "Trade stop updated: trade=%s old=%.2f new=%.2f reason=%s",
            trade_id,
            old_sl,
            new_sl,
            reason,
        )

        return {
            "trade_id": trade_id,
            "status": "UPDATED",
            "old_sl": old_sl,
            "new_sl": new_sl,
            "reason": reason,
        }

    def update_trailing_stop(self, trade, ltp):
        trade_id = trade["id"]
        side = str(trade["side"]).upper()

        if side not in ("BUY", "SELL"):
            raise ValueError(f"Unsupported trade side: {side}")

        ltp = float(ltp)
        entry = float(trade.get("entry") or 0)
        initial_sl = float(trade.get("sl") or 0)

        if min(ltp, entry, initial_sl) <= 0:
            raise ValueError("Invalid trade values for stop management.")

        risk_per_share = abs(entry - initial_sl)

        if risk_per_share <= 0:
            raise ValueError("Initial risk per share must be positive.")

        existing_sl = float(
            trade.get("trailing_sl") or initial_sl
        )

        # Protective BUY milestone stops are based only on the original
        # entry/target. They do not depend on adverse or booked quantity.
        target = float(trade.get("target") or 0)
        if target > entry and side == "BUY":
            progress = (ltp - entry) / (target - entry)
            milestone_sl = None
            milestone_reason = None
            if progress >= 0.75:
                milestone_sl = entry + (target - entry) * 0.50
                milestone_reason = "PROFIT_MILESTONE_75"
            elif progress >= 0.50:
                milestone_sl = entry + (target - entry) * 0.25
                milestone_reason = "PROFIT_MILESTONE_50"
            elif progress >= 0.25:
                milestone_sl = entry
                milestone_reason = "PROFIT_MILESTONE_25"
            if milestone_sl is not None:
                return self._save_stop(
                    trade_id, side, existing_sl, milestone_sl, milestone_reason
                )

        # Apply four-stage protection when the trade follows the
        # new divisible-by-four booking plan.
        initial_qty = int(
            trade.get("initial_qty") or trade.get("qty") or 0
        )
        booked_qty = int(trade.get("partial_booked_qty") or 0)

        if (
            initial_qty >= 4
            and initial_qty % 4 == 0
            and booked_qty >= 0
            and booked_qty <= initial_qty
            and booked_qty % (initial_qty // 4) == 0
        ):
            quarter_qty = initial_qty // 4
            completed_stages = booked_qty // quarter_qty

            if completed_stages == 1:
                protective_sl = entry
                reason = "BREAKEVEN"

            elif completed_stages == 2:
                # Lock one initial risk unit of profit.
                if side == "BUY":
                    protective_sl = entry + risk_per_share
                else:
                    protective_sl = entry - risk_per_share

                reason = "PROFIT_LOCK"

            else:
                protective_sl = None
                reason = None

            if protective_sl is not None:
                return self._save_stop(
                    trade_id,
                    side,
                    existing_sl,
                    protective_sl,
                    reason,
                )

        if not trading_config.ALLOW_TRAILING_SL:
            return {
                "trade_id": trade_id,
                "status": "DISABLED",
                "stop_loss": existing_sl,
            }

        if self._hold_mode(trade) != "RUNNER":
            return {
                "trade_id": trade_id,
                "status": "SKIPPED",
                "reason": "Trade is not in RUNNER mode.",
                "stop_loss": existing_sl,
            }

        atr = float(trade.get("atr") or 0)

        if atr <= 0:
            return {
                "trade_id": trade_id,
                "status": "SKIPPED",
                "reason": "Valid stored ATR is unavailable.",
                "stop_loss": existing_sl,
            }

        activation_distance = (
            risk_per_share * float(trading_config.TRAIL_START_R)
        )

        if side == "BUY":
            activated = ltp >= entry + activation_distance
        else:
            activated = ltp <= entry - activation_distance

        if not activated:
            return {
                "trade_id": trade_id,
                "status": "WAITING",
                "stop_loss": existing_sl,
                "activation_price": round(
                    entry + activation_distance
                    if side == "BUY"
                    else entry - activation_distance,
                    2,
                ),
            }

        trail_distance = (
            atr * float(trading_config.TRAIL_ATR_MULTIPLE)
        )

        if side == "BUY":
            candidate_sl = ltp - trail_distance
        else:
            candidate_sl = ltp + trail_distance

        result = self._save_stop(
            trade_id,
            side,
            existing_sl,
            candidate_sl,
            "ATR_TRAILING",
        )
        result["atr"] = atr
        return result
