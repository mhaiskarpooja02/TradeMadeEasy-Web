
from datetime import datetime

from utils.logger import get_logger


class TradeFinalizer:
    """
    Archives fully exited trades and releases their capital.

    Both operations are independently idempotent:
    - TradeHistoryRepository prevents duplicate history records.
    - SettingsRepository prevents duplicate capital credits.
    """

    def __init__(
        self,
        trade_repo,
        trade_history_repo,
        settings_repo,
    ):
        self.trade_repo = trade_repo
        self.trade_history_repo = trade_history_repo
        self.settings_repo = settings_repo
        self.logger = get_logger(__name__)

    def finalize(self, trade_id, exit_reason="FULL_EXIT"):
        trade = self.trade_repo.fetch_by_id(trade_id)

        if not trade:
            raise ValueError(f"Trade {trade_id} not found.")

        if (
            str(trade.get("status", "")).upper() != "EXITED"
            or int(trade.get("remaining_qty") or 0) != 0
        ):
            return {
                "success": False,
                "message": "Trade is not fully exited.",
            }

        side = str(trade.get("side") or "BUY").upper()

        # Current workflow is Swing Long only.
        if side != "BUY":
            raise ValueError(
                "Capital finalization currently supports BUY trades only."
            )

        quantity = int(trade.get("qty") or 0)
        entry = float(trade.get("entry") or 0)
        realized_pnl = float(trade.get("realized_pnl") or 0)

        if quantity <= 0 or entry <= 0:
            raise ValueError("Invalid filled trade quantity or entry price.")

        # Total exit proceeds = original entry cost + realized P&L.
        original_value = round(quantity * entry, 2)
        capital_returned = round(original_value + realized_pnl, 2)

        if capital_returned < 0:
            raise ValueError("Calculated capital return cannot be negative.")

        # Derive weighted average exit price from total realized P&L.
        exit_price = round(
            entry + (realized_pnl / quantity), 4
        )

        if exit_price < 0:
            raise ValueError("Calculated exit price is invalid.")

        closed_on = datetime.now().isoformat(timespec="seconds")

        history_trade = {
            **trade,
            "id": trade_id,
            "qty": quantity,
            "initial_qty": trade.get("initial_qty") or quantity,
            "exit_price": exit_price,
            "exit_reason": exit_reason,
            "position_value": original_value,
            "status": "EXITED",
            "closed_on": closed_on,
        }

        # Safe to retry: an existing history record is returned.
        history_id = self.trade_history_repo.archive_trade(
            history_trade
        )

        # Safe to retry: settings repository credits each trade once.
        if capital_returned > 0:
            available_capital = (
                self.settings_repo.credit_trade_capital(
                    trade_id,
                    capital_returned,
                )
            )
        else:
            available_capital = None

        self.logger.info(
            "Trade finalized: trade=%s history=%s "
            "capital_returned=%.2f pnl=%.2f",
            trade_id,
            history_id,
            capital_returned,
            realized_pnl,
        )

        return {
            "success": True,
            "trade_id": trade_id,
            "history_id": history_id,
            "realized_pnl": round(realized_pnl, 2),
            "capital_returned": capital_returned,
            "available_capital": available_capital,
        }
