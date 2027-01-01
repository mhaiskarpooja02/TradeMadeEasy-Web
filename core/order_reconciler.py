
import logging

logger = logging.getLogger(__name__)


class OrderReconciler:

    STATUS_MAP = {
        "open": "OPEN",
        "pending": "PENDING",
        "trigger pending": "PENDING",
        "validation pending": "PENDING",
        "complete": "FILLED",
        "completed": "FILLED",
        "filled": "FILLED",
        "partially filled": "PARTIALLY_FILLED",
        "partial": "PARTIALLY_FILLED",
        "rejected": "REJECTED",
        "cancelled": "CANCELLED",
        "canceled": "CANCELLED",
    }

    ACTIVE_LEG_TYPES = ("ENTRY", "EXIT", "PARTIAL_EXIT")

    def __init__(
        self,
        order_repo,
        trade_repo,
        status_provider,
        settings_repo=None,
        *,
        trade_finalizer,
    ):
        if trade_finalizer is None:
            raise ValueError("TradeFinalizer is required.")

        self.order_repo = order_repo
        self.trade_repo = trade_repo
        self.status_provider = status_provider
        self.settings_repo = settings_repo
        self.trade_finalizer = trade_finalizer

    def reconcile_pending(self, limit=100):
        orders = self.order_repo.fetch_pending_reconciliation(limit)

        results = {
            "total": len(orders),
            "reconciled": 0,
            "failed": 0,
            "unchanged": 0,
        }

        for order in orders:
            try:
                result = self.reconcile_order(order)
                results[result] += 1

            except Exception as exc:
                results["failed"] += 1

                logger.exception(
                    "Order reconciliation failed: %s",
                    order.get("id"),
                )

                try:
                    self.record_failure(order, exc)
                except Exception:
                    logger.exception(
                        "Could not record reconciliation failure "
                        "for order %s",
                        order.get("id"),
                    )

        return results


    def _archive_if_fully_closed(self, trade_id):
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
            return False

        result = self.trade_finalizer.finalize(trade_id)

        if not result or not result.get("success"):
            raise RuntimeError(
                f"Trade {trade_id} could not be finalized: "
                f"{(result or {}).get('message', 'Unknown error')}"
            )

        logger.info(
            "Trade finalization completed: trade=%s history=%s",
            trade_id,
            result.get("history_id"),
        )

        return True

    def reconcile_order(self, order):
        order_id = order["id"]
        trade_id = order["trade_id"]
        leg_type = str(
            order.get("leg_type") or ""
        ).strip().upper()

        if leg_type not in self.ACTIVE_LEG_TYPES:
            raise ValueError(
                f"Unsupported order leg type: {leg_type}"
            )

        response = self.status_provider(order)

        if not isinstance(response, dict):
            raise RuntimeError("Invalid broker order response.")

        raw_status = str(
            response.get("status")
            or response.get("orderstatus")
            or ""
        ).strip().lower()

        status = self.STATUS_MAP.get(raw_status)

        if not status:
            raise RuntimeError(
                f"Unsupported broker order status: {raw_status}"
            )

        filled_qty = int(
            response.get("filled_qty")
            or response.get("filledshares")
            or 0
        )

        avg_price = float(
            response.get("avg_price")
            or response.get("averageprice")
            or 0
        )

        requested_qty = int(order["qty"])
        previous_filled_qty = int(
            order.get("filled_qty") or 0
        )

        if requested_qty <= 0:
            raise ValueError("Invalid requested order quantity.")

        if filled_qty < 0 or filled_qty > requested_qty:
            raise ValueError("Invalid broker filled quantity.")

        if filled_qty < previous_filled_qty:
            raise ValueError(
                "Broker cumulative filled quantity decreased."
            )

        if avg_price < 0:
            raise ValueError("Invalid average fill price.")

        if filled_qty > 0 and avg_price <= 0:
            raise ValueError("Missing average fill price.")

        if status == "FILLED" and filled_qty != requested_qty:
            raise ValueError(
                "Broker reports FILLED but filled quantity is incomplete."
            )

        if status == "PARTIALLY_FILLED" and filled_qty == 0:
            raise ValueError(
                "Partial-fill status has zero filled quantity."
            )

        if (
            0 < filled_qty < requested_qty
            and status not in ("CANCELLED", "REJECTED")
        ):
            status = "PARTIALLY_FILLED"

        terminal_failure = (
            status in ("REJECTED", "CANCELLED")
            and filled_qty == 0
        )

        # 1. Apply trade quantity and P&L accounting.
        if leg_type == "ENTRY":
            updated = self.trade_repo.apply_entry_fill(
                order_id=order_id,
                trade_id=trade_id,
                filled_qty=filled_qty,
                avg_price=avg_price,
                complete=(status == "FILLED"),
                failed=terminal_failure,
                execution_time=(
                    response.get("execution_time")
                    or response.get("executed_at")
                    or response.get("fill_time")
                    or order.get("paper_fill_at")
                ),
            )

            if not updated:
                raise RuntimeError(
                    f"Could not apply entry fill to trade {trade_id}."
                )

        elif leg_type in ("EXIT", "PARTIAL_EXIT") and filled_qty > 0:
            fetch_exit_reason = getattr(
                self.order_repo,
                "fetch_exit_reason",
                None,
            )

            exit_reason = (
                fetch_exit_reason(
                    trade_id,
                    order.get("broker_order_id"),
                )
                if callable(fetch_exit_reason)
                else None
            )

            updated = self.trade_repo.apply_exit_order_fill(
                order_id=order_id,
                trade_id=trade_id,
                cumulative_qty=filled_qty,
                cumulative_avg_price=avg_price,
                leg_type=leg_type,
                order_complete=(status == "FILLED"),
                exit_reason=exit_reason,
                action_type=order.get("action_type"),
            )

            if not updated:
                raise RuntimeError(
                    f"Could not apply exit fill to trade {trade_id}."
                )

        elif leg_type in ("EXIT", "PARTIAL_EXIT") and terminal_failure:
            if str(order.get("action_type") or "").upper() == "ADVERSE_REDUCTION":
                apply_adverse = getattr(
                    self.trade_repo, "apply_adverse_reduction_fill", None
                )
                if callable(apply_adverse):
                    apply_adverse(trade_id, order_id, 0, rejected=True)
            elif str(order.get("action_type") or "").upper() == "PROFIT_BOOKING":
                release_profit = getattr(self.trade_repo, "release_profit_milestone", None)
                if callable(release_profit):
                    release_profit(trade_id, 50)

        if leg_type in ("EXIT", "PARTIAL_EXIT") and filled_qty > 0:
            if str(order.get("action_type") or "").upper() == "PROFIT_BOOKING":
                apply_profit = getattr(self.trade_repo, "apply_profit_milestone_fill", None)
                if callable(apply_profit):
                    apply_profit(trade_id, 50, order_id, filled_qty, status == "FILLED")

        # 2. Apply capital accounting using the cumulative-fill ledger.
        if self.settings_repo is not None and filled_qty > 0:
            self.settings_repo.apply_order_capital_fill(
                order_id,
                leg_type,
                filled_qty,
                avg_price,
            )

        # 3. Finalize only after a confirmed full exit.
        # If finalization fails, the order checkpoint is not advanced.
        # The next reconciliation can safely retry because trade and
        # capital repositories use cumulative-fill ledgers.
        if leg_type in ("EXIT", "PARTIAL_EXIT") and filled_qty > 0:
            self._archive_if_fully_closed(trade_id)

        # 4. Update the order checkpoint after accounting/finalization.
        changed = self.order_repo.update_order_status(
            order_id=order_id,
            status=status,
            filled_qty=filled_qty,
            avg_price=avg_price if filled_qty else None,
            rejection_reason=response.get("rejection_reason"),
        )

        if not changed:
            raise RuntimeError(
                f"Could not update order {order_id}."
            )

        self.order_repo.update_reconciliation(
            order_id=order_id,
            retry_count=0,
            error=None,
        )

        logger.info(
            "Order %s reconciled: %s, filled=%s/%s",
            order_id,
            status,
            filled_qty,
            requested_qty,
        )

        return "reconciled"

    def record_failure(self, order, error):
        retry_count = int(
            order.get("recon_retry_count") or 0
        ) + 1

        updated = self.order_repo.update_reconciliation(
            order_id=order["id"],
            retry_count=retry_count,
            error=str(error),
        )

        if not updated:
            raise RuntimeError(
                f"Could not record retry for order {order['id']}."
            )

        logger.warning(
            "Order %s reconciliation retry count: %s",
            order["id"],
            retry_count,
        )
