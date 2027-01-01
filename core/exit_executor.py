
from datetime import datetime
import math
from uuid import uuid4
from zoneinfo import ZoneInfo

import config.trading_config as trading_config

from utils.logger import get_logger


class ExitExecutor:
    BROKER = "PAPER"
    ORDER_MODE = "PAPER"

    ACTIVE_ORDER_STATUSES = (
        "SUBMITTING",
        "SUBMISSION_UNKNOWN",
        "PENDING",
        "OPEN",
        "PARTIALLY_FILLED",
    )

    def __init__(
        self,
        trade_repo,
        order_repo,
        angel_client=None,
        symbol_resolver=None,
    ):
        self.trade_repo = trade_repo
        self.order_repo = order_repo
        self.angel_client = angel_client
        self.symbol_resolver = symbol_resolver
        self.logger = get_logger(__name__)

    def execute_partial_exit(
        self,
        trade_id,
        qty,
        reason="PARTIAL_BOOK",
        paper_fill_price=None,
        action_type=None,
    ):
        return self._execute(
            trade_id,
            qty,
            "PARTIAL_EXIT",
            reason,
            paper_fill_price,
            action_type,
        )

    def execute_full_exit(
        self,
        trade_id,
        reason="EXIT",
        paper_fill_price=None,
    ):
        trade = self.trade_repo.fetch_by_id(trade_id)

        if not trade:
            raise ValueError(f"Trade {trade_id} not found.")

        qty = int(trade.get("remaining_qty") or 0)

        if qty <= 0:
            raise ValueError("No remaining quantity to exit.")

        return self._execute(
            trade_id,
            qty,
            "EXIT",
            reason,
            paper_fill_price,
        )

    def _execute(
        self,
        trade_id,
        qty,
        leg_type,
        reason,
        paper_fill_price=None,
        action_type=None,
    ):
        trade = self.trade_repo.fetch_by_id(trade_id)

        if not trade:
            raise ValueError(f"Trade {trade_id} not found.")

        if str(trade.get("status", "")).upper() not in ("OPEN", "PARTIAL"):
            raise ValueError(
                f"Trade {trade_id} is not open for exit."
            )

        qty = int(qty)
        remaining_qty = int(trade.get("remaining_qty") or 0)

        if qty <= 0 or qty > remaining_qty:
            raise ValueError("Invalid exit quantity.")

        for order in self.order_repo.fetch_by_trade(trade_id):
            if (
                str(order.get("leg_type", "")).upper()
                in ("EXIT", "PARTIAL_EXIT")
                and str(order.get("status", "")).upper()
                in self.ACTIVE_ORDER_STATUSES
            ):
                raise RuntimeError(
                    f"An active exit order already exists for trade {trade_id}."
                )

        trade_side = str(trade.get("side", "")).upper()

        if trade_side == "BUY":
            order_side = "SELL"
        elif trade_side == "SELL":
            order_side = "BUY"
        else:
            raise ValueError(f"Unsupported trade side: {trade_side}")

        if trading_config.PAPER_TRADE:
            return self._execute_paper(
                trade_id,
                trade,
                qty,
                leg_type,
                order_side,
                reason,
                paper_fill_price,
                action_type,
            )

        if not getattr(trading_config, "LIVE_TRADING_ENABLED", False):
            raise RuntimeError(
                "LIVE trading is disabled by configuration."
            )

        return self._execute_live(
            trade_id, trade, qty, leg_type, order_side, reason, action_type
        )

    def _execute_paper(
        self,
        trade_id,
        trade,
        qty,
        leg_type,
        order_side,
        reason,
        paper_fill_price=None,
        action_type=None,
    ):
        timestamp = datetime.now().strftime("%Y%m%d%H%M%S%f")
        broker_order_id = f"PAPER-{leg_type}-{trade_id}-{timestamp}"

        persisted_fill_price = None
        paper_fill_at = None

        if paper_fill_price is not None:
            try:
                persisted_fill_price = float(paper_fill_price)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError(
                    "PAPER fill price must be a positive finite number."
                ) from exc

            if (
                not math.isfinite(persisted_fill_price)
                or persisted_fill_price <= 0
            ):
                raise ValueError(
                    "PAPER fill price must be a positive finite number."
                )

            paper_fill_at = datetime.now(
                ZoneInfo("Asia/Kolkata")
            ).isoformat()

        order = {
            "trade_id": trade_id,
            "broker": "PAPER",
            "broker_order_id": broker_order_id,
            "leg_type": leg_type,
            "order_mode": "PAPER",
            "side": order_side,
            "qty": qty,
            "filled_qty": 0,
            "avg_price": 0,
            "status": "PENDING",
            "paper_fill_qty": (
                qty if persisted_fill_price is not None else None
            ),
            "paper_fill_price": persisted_fill_price,
            "paper_fill_at": paper_fill_at,
            "action_type": action_type,
        }

        order_id = self.order_repo.create_order(order)

        self._record_audit(
            trade_id, trade, qty, order_side, leg_type,
            reason, broker_order_id, "PENDING", order, "PAPER",
            action_type=action_type,
        )

        self.logger.info(
            "PAPER %s order created: trade=%s qty=%s reason=%s",
            leg_type, trade_id, qty, reason,
        )

        return {
            "success": True,
            "order_id": order_id,
            "broker_order_id": broker_order_id,
            "trade_id": trade_id,
            "leg_type": leg_type,
            "side": order_side,
            "qty": qty,
            "status": "PENDING",
            "order_mode": "PAPER",
            "paper_fill_price": persisted_fill_price,
            "reason": reason,
            "action_type": action_type,
        }

    def _execute_live(
        self, trade_id, trade, qty, leg_type, order_side, reason, action_type=None
    ):
        if not self.angel_client or not self.angel_client.is_connected():
            raise RuntimeError(
                "Connected Angel One client is required for LIVE execution."
            )

        if not self.symbol_resolver:
            raise RuntimeError(
                "SymbolResolver is required for LIVE execution."
            )

        resolved = self.symbol_resolver.resolve(trade.get("symbol"))

        if not resolved:
            raise ValueError(
                f"Active NSE symbol not found: {trade.get('symbol')}"
            )

        local_reference = f"LOCAL-{uuid4().hex}"

        order = {
            "trade_id": trade_id,
            "broker": "ANGEL_ONE",
            "broker_order_id": local_reference,
            "leg_type": leg_type,
            "order_mode": "LIVE",
            "side": order_side,
            "qty": qty,
            "filled_qty": 0,
            "avg_price": 0,
            "status": "SUBMITTING",
            "action_type": action_type,
        }

        order_id = self.order_repo.create_order(order)

        params = {
            "variety": "NORMAL",
            "tradingsymbol": resolved["trading_symbol"],
            "symboltoken": str(resolved["symbol_token"]),
            "transactiontype": order_side,
            "exchange": "NSE",
            "ordertype": "MARKET",
            "producttype": "DELIVERY",
            "duration": "DAY",
            "price": "0",
            "quantity": str(qty),
        }

        try:
            response = self.angel_client.place_order(params)
            broker_order_id = str(response["data"]["orderid"])

        except Exception as exc:
            self.logger.exception("Angel One exit submission failed.")

            self.order_repo.update_order_status(
                order_id,
                "SUBMISSION_UNKNOWN",
                rejection_reason=str(exc),
            )

            self._record_audit(
                trade_id, trade, qty, order_side, leg_type,
                reason, local_reference, "SUBMISSION_UNKNOWN",
                params, "ANGEL_ONE", action_type=action_type,
                error=str(exc),
            )

            raise RuntimeError(
                "Exit submission outcome is unknown. Check Angel One "
                "orders before retrying. " + str(exc)
            ) from exc

        try:
            if not self.order_repo.update_broker_order_id(
                order_id, broker_order_id
            ):
                raise RuntimeError("Could not save broker order ID.")

            self.order_repo.update_order_status(order_id, "PENDING")

            self._record_audit(
                trade_id, trade, qty, order_side, leg_type,
                reason, broker_order_id, "SUBMITTED",
                params, "ANGEL_ONE", action_type=action_type,
                response=response,
            )

        except Exception as exc:
            self.logger.exception(
                "Broker accepted exit but local finalization failed."
            )
            raise RuntimeError(
                "Angel One accepted the exit order, but local tracking "
                f"needs attention. Broker order ID: {broker_order_id}"
            ) from exc

        self.logger.info(
            "LIVE %s accepted: trade=%s qty=%s broker_order_id=%s",
            leg_type, trade_id, qty, broker_order_id,
        )

        return {
            "success": True,
            "order_id": order_id,
            "broker_order_id": broker_order_id,
            "trade_id": trade_id,
            "leg_type": leg_type,
            "side": order_side,
            "qty": qty,
            "status": "PENDING",
            "order_mode": "LIVE",
            "reason": reason,
        }

    def _record_audit(
        self,
        trade_id,
        trade,
        qty,
        side,
        leg_type,
        reason,
        broker_order_id,
        status,
        request,
        broker,
        action_type=None,
        error=None,
        response=None,
    ):
        self.order_repo.record_audit({
            "trade_id": trade_id,
            "symbol": trade.get("symbol"),
            "broker": broker,
            "order_mode": "PAPER" if broker == "PAPER" else "LIVE",
            "side": side,
            "qty": qty,
            "resolved_id": broker_order_id,
            "exchange": "NSE",
            "product": "CNC",
            "order_type": "MARKET",
            "request_payload": {
                "leg_type": leg_type,
                "reason": reason,
                "action_type": action_type,
                "request": request,
            },
            "response_payload": response or {
                "broker_order_id": broker_order_id,
                "status": status,
            },
            "status": status,
            "error_message": error,
        })
