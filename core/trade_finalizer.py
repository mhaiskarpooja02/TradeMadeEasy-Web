
from datetime import datetime

from utils.logger import get_logger
from repositories.watchlist_repository import WatchlistRepository


class TradeFinalizer:
    """
    Archives fully exited trades.

    Capital is deliberately NOT released here.

    OrderReconciler applies capital changes through
    SettingsRepository.apply_order_capital_fill(), using its
    order-level cumulative fill ledger.

    TradeHistoryRepository prevents duplicate history records through
    source_trade_id idempotency.
    """

    def __init__(self, trade_repo, trade_history_repo):
        self.trade_repo = trade_repo
        self.trade_history_repo = trade_history_repo
        self.logger = get_logger(__name__)

    def finalize(self, trade_id, exit_reason=None):
        trade = self.trade_repo.fetch_by_id(trade_id)

        if not trade:
            raise ValueError(f"Trade {trade_id} not found.")

        status = str(trade.get("status") or "").upper()
        remaining_qty_value = trade.get("remaining_qty")

        if remaining_qty_value is None:
            raise ValueError(
                f"Trade {trade_id} has no remaining quantity."
            )

        remaining_qty = int(remaining_qty_value)

        if status != "EXITED" or remaining_qty != 0:
            return {
                "success": False,
                "message": "Trade is not fully exited.",
            }

        side = str(trade.get("side") or "BUY").upper()

        # Current workflow supports Swing Long trades only.
        if side != "BUY":
            raise ValueError(
                "Trade finalization currently supports BUY trades only."
            )

        # qty is the confirmed cumulative entry quantity. initial_qty is
        # only the planned quantity and may be larger after a partial entry.
        quantity = int(trade.get("qty") or trade.get("initial_qty") or 0)
        entry = float(trade.get("entry") or 0)
        realized_pnl = round(
            float(trade.get("realized_pnl") or 0),
            2,
        )

        if quantity <= 0 or entry <= 0:
            raise ValueError(
                "Invalid trade quantity or entry price."
            )

        # Prefer actual cumulative exit proceeds recorded from broker fills.
        exit_proceeds_value = trade.get("exit_proceeds")

        if exit_proceeds_value is not None:
            exit_proceeds = round(float(exit_proceeds_value), 2)
        else:
            # Compatibility fallback for records created before the
            # exit_proceeds column is introduced.
            exit_proceeds = round(
                (quantity * entry) + realized_pnl,
                2,
            )

        if exit_proceeds < 0:
            raise ValueError(
                "Actual exit proceeds cannot be negative."
            )

        exit_price = round(exit_proceeds / quantity, 4)

        if exit_price <= 0:
            raise ValueError(
                "Calculated average exit price is invalid."
            )

        # Prefer the reason persisted during exit-order creation/reconciliation.
        final_exit_reason = (
            trade.get("exit_reason")
            or exit_reason
            or "FULL_EXIT"
        )

        closed_on = (
            trade.get("closed_on")
            or datetime.now().isoformat(timespec="seconds")
        )

        original_value = round(quantity * entry, 2)

        history_trade = {
            **trade,
            "id": trade_id,
            "source_trade_id": trade_id,
            "qty": quantity,
            "initial_qty": quantity,
            "exit_price": exit_price,
            "exit_proceeds": exit_proceeds,
            "realized_pnl": realized_pnl,
            "exit_reason": final_exit_reason,
            "position_value": original_value,
            "status": "EXITED",
            "closed_on": closed_on,
        }

        # Idempotent archive: repeated reconciliation must not create
        # multiple history records for the same source trade.
        history_id = self.trade_history_repo.archive_trade(
            history_trade
        )

        try:
            watchlist_repo = WatchlistRepository()
            try:
                watchlist_repo.archive_for_plan(trade.get("swing_plan_id"))
            finally:
                watchlist_repo.close()
        except Exception:
            # History remains authoritative and idempotent; a transient
            # Watchlist database lock must not make a completed trade retry
            # its accounting.
            self.logger.exception(
                "Could not archive Watchlist for completed trade %s.",
                trade_id,
            )

        self.logger.info(
            "Trade archived: trade=%s history=%s "
            "exit_price=%.4f exit_proceeds=%.2f pnl=%.2f reason=%s",
            trade_id,
            history_id,
            exit_price,
            exit_proceeds,
            realized_pnl,
            final_exit_reason,
        )

        return {
            "success": True,
            "trade_id": trade_id,
            "history_id": history_id,
            "exit_price": exit_price,
            "exit_proceeds": exit_proceeds,
            "realized_pnl": realized_pnl,
            "exit_reason": final_exit_reason,
            "closed_on": closed_on,
        }
