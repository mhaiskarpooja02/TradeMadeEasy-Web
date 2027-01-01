
import logging
import math
from datetime import datetime
from uuid import uuid4
from zoneinfo import ZoneInfo

import config.trading_config as trading_config


logger = logging.getLogger(__name__)


class EntryExecutor:
    BROKER = "PAPER"
    ORDER_MODE = "PAPER"
    LEG_TYPE = "ENTRY"

    ACTIVE_ORDER_STATUSES = {
        "SUBMITTING",
        "SUBMISSION_UNKNOWN",
        "PENDING",
        "OPEN",
        "PARTIALLY_FILLED",
        "FILLED",
    }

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

    def execute(
        self,
        trade_id,
        paper_fill_price=None,
        *,
        paper_only=False,
    ):
        trade = self.trade_repo.fetch_by_id(trade_id)

        if not trade:
            return self._result(False, "Trade not found.")

        if str(trade.get("status", "")).upper() != "READY":
            return self._result(
                False,
                "Only READY trades can be submitted.",
            )

        if paper_only and not trading_config.PAPER_TRADE:
            return self._result(
                False,
                "This entry attempt requires PAPER trading mode.",
            )

        try:
            symbol = str(trade.get("symbol") or "").strip().upper()
            side = str(trade.get("side") or "BUY").strip().upper()
            qty = int(trade.get("qty") or 0)
            entry = float(trade.get("entry") or 0)

            if not symbol:
                raise ValueError("Trade symbol is missing.")

            if side not in ("BUY", "SELL"):
                raise ValueError("Invalid trade side.")

            if qty <= 0:
                raise ValueError("Trade quantity must be positive.")

            if entry <= 0:
                raise ValueError("Entry price must be positive.")

        except (TypeError, ValueError) as exc:
            return self._result(False, str(exc))

        for order in self._fetch_trade_orders(trade_id):
            if (
                str(order.get("leg_type", "")).upper() == self.LEG_TYPE
                and self._is_active_or_filled_terminal(order)
            ):
                return self._result(
                    False,
                    "An entry order already exists for this trade.",
                )

        if trading_config.PAPER_TRADE:
            return self._execute_paper(
                trade_id,
                trade,
                symbol,
                side,
                qty,
                paper_fill_price,
            )

        if not getattr(trading_config, "LIVE_TRADING_ENABLED", False):
            return self._result(
                False,
                "LIVE trading is disabled by configuration.",
            )

        return self._execute_live(
            trade_id, trade, symbol, side, qty
        )

    def _execute_paper(
        self,
        trade_id,
        trade,
        symbol,
        side,
        qty,
        paper_fill_price,
    ):
        try:
            paper_fill_price = float(paper_fill_price)

            if (
                not math.isfinite(paper_fill_price)
                or paper_fill_price <= 0
            ):
                raise ValueError(
                    "A valid PAPER fill price is required."
                )

        except (TypeError, ValueError):
            return self._result(
                False,
                "A valid PAPER fill price is required.",
            )

        broker_order_id = f"PAPER-{uuid4().hex}"

        order = {
            "trade_id": trade_id,
            "broker": "PAPER",
            "broker_order_id": broker_order_id,
            "leg_type": self.LEG_TYPE,
            "order_mode": "PAPER",
            "side": side,
            "qty": qty,

            # Accounting fields remain unchanged until reconciliation.
            "filled_qty": 0,
            "avg_price": 0,
            "status": "PENDING",

            # Persist the original simulated fill for safe recovery.
            "paper_fill_qty": qty,
            "paper_fill_price": paper_fill_price,
            "paper_fill_at": datetime.now(
                ZoneInfo("Asia/Kolkata")
            ).isoformat(),
        }

        try:
            if not self.trade_repo.promote_if_ready(trade_id):
                return self._result(
                    False,
                    "Trade could not be moved to ENTRY_IN_PROGRESS.",
                )

            order_id = self.order_repo.create_order(order)

            self._record_audit(
                trade_id,
                trade,
                qty,
                side,
                broker_order_id,
                "SUBMITTED",
                order,
                "PAPER",
            )

            logger.info(
                "PAPER entry order created: %s qty=%s order_id=%s",
                symbol,
                qty,
                order_id,
            )

            return {
                "success": True,
                "message": "PAPER entry order created.",
                "trade_id": trade_id,
                "order_id": order_id,
                "broker_order_id": broker_order_id,
                "symbol": symbol,
                "side": side,
                "qty": qty,
                "paper_fill_price": paper_fill_price,
                "status": "PENDING",
                "order_mode": "PAPER",
            }

        except Exception as exc:
            logger.exception(
                "PAPER entry execution failed: %s",
                trade_id,
            )
            self._restore_ready_after_unsubmitted_paper_entry(
                trade_id,
                broker_order_id,
            )
            return self._result(False, str(exc))

    @classmethod
    def _is_active_or_filled_terminal(cls, order):
        status = str(order.get("status") or "").strip().upper()
        if status in cls.ACTIVE_ORDER_STATUSES:
            return True
        if status not in {"CANCELLED", "REJECTED"}:
            return True
        try:
            filled_qty = int(order.get("filled_qty") or 0)
        except (TypeError, ValueError, OverflowError):
            return True
        return filled_qty > 0

    def _restore_ready_after_unsubmitted_paper_entry(
        self,
        trade_id,
        broker_order_id,
    ):
        try:
            orders = self._fetch_trade_orders(trade_id)
        except Exception:
            logger.exception(
                "Could not verify PAPER entry persistence for trade %s; "
                "leaving it ENTRY_IN_PROGRESS.",
                trade_id,
            )
            return False

        for order in orders:
            if str(order.get("leg_type") or "").upper() != self.LEG_TYPE:
                continue

            existing_broker_id = str(
                order.get("broker_order_id") or ""
            ).strip()
            if (
                existing_broker_id == broker_order_id
                or self._is_active_or_filled_terminal(order)
            ):
                logger.error(
                    "PAPER entry outcome is ambiguous for trade %s; "
                    "order %s remains under reconciliation.",
                    trade_id,
                    order.get("id"),
                )
                return False

        restore = getattr(
            self.trade_repo,
            "restore_ready_if_entry_in_progress",
            None,
        )
        if not callable(restore):
            logger.error(
                "Cannot safely restore trade %s after PAPER entry failure; "
                "repository does not support a conditional restore.",
                trade_id,
            )
            return False

        try:
            return bool(restore(trade_id))
        except Exception:
            logger.exception(
                "Could not safely restore trade %s after PAPER entry failure.",
                trade_id,
            )
            return False

    def _fetch_trade_orders(self, trade_id):
        orders = self.order_repo.fetch_by_trade(trade_id)
        if not isinstance(orders, (list, tuple)):
            raise RuntimeError(
                "Could not verify existing orders for this trade."
            )

        normalized = []
        for order in orders:
            if isinstance(order, dict):
                normalized.append(order)
                continue
            try:
                normalized.append(dict(order))
            except (TypeError, ValueError) as exc:
                raise RuntimeError(
                    "An existing trade order could not be verified."
                ) from exc
        return normalized

    def _execute_live(self, trade_id, trade, symbol, side, qty):
        if not self.angel_client or not self.angel_client.is_connected():
            return self._result(
                False,
                "Connected Angel One client is required for LIVE execution.",
            )

        if not self.symbol_resolver:
            return self._result(
                False,
                "SymbolResolver is required for LIVE execution.",
            )

        resolved = self.symbol_resolver.resolve(symbol)

        if not resolved:
            return self._result(
                False,
                f"Active NSE symbol not found: {symbol}",
            )

        local_reference = f"LOCAL-{uuid4().hex}"

        order = {
            "trade_id": trade_id,
            "broker": "ANGEL_ONE",
            "broker_order_id": local_reference,
            "leg_type": self.LEG_TYPE,
            "order_mode": "LIVE",
            "side": side,
            "qty": qty,
            "filled_qty": 0,
            "avg_price": 0,
            "status": "SUBMITTING",
        }

        try:
            order_id = self.order_repo.create_order(order)

        except Exception as exc:
            logger.exception("Could not save LIVE entry intent.")
            return self._result(
                False,
                f"Local order save failed: {exc}",
            )

        params = self._build_order_params(resolved, side, qty)

        try:
            response = self.angel_client.place_order(params)
            broker_order_id = str(response["data"]["orderid"])

        except Exception as exc:
            logger.exception("Angel One entry submission failed.")

            # A timeout or connection failure may happen after broker
            # acceptance. Keep this order for manual investigation.
            self.order_repo.update_order_status(
                order_id,
                "SUBMISSION_UNKNOWN",
                rejection_reason=str(exc),
            )

            self._record_audit(
                trade_id,
                trade,
                qty,
                side,
                local_reference,
                "SUBMISSION_UNKNOWN",
                params,
                "ANGEL_ONE",
                str(exc),
            )

            return self._result(
                False,
                "Submission outcome is unknown. Check Angel One orders "
                "before retrying. " + str(exc),
            )

        try:
            if not self.order_repo.update_broker_order_id(
                order_id,
                broker_order_id,
            ):
                raise RuntimeError("Could not save broker order ID.")

            self.order_repo.update_order_status(order_id, "PENDING")

            promoted = self.trade_repo.promote_if_ready(trade_id)

            self._record_audit(
                trade_id,
                trade,
                qty,
                side,
                broker_order_id,
                "SUBMITTED",
                params,
                "ANGEL_ONE",
                response=response,
            )

            if not promoted:
                return {
                    "success": True,
                    "message": (
                        "Angel One accepted the order, but the trade "
                        "status update failed. Reconcile this order "
                        "before taking further action."
                    ),
                    "trade_id": trade_id,
                    "order_id": order_id,
                    "broker_order_id": broker_order_id,
                    "status": "PENDING",
                    "order_mode": "LIVE",
                }

        except Exception as exc:
            logger.exception(
                "Broker accepted entry but local finalization failed."
            )

            return {
                "success": True,
                "message": (
                    "Angel One accepted the order, but local tracking "
                    "needs attention: " + str(exc)
                ),
                "trade_id": trade_id,
                "order_id": order_id,
                "broker_order_id": broker_order_id,
                "status": "SUBMITTING",
                "order_mode": "LIVE",
            }

        return {
            "success": True,
            "message": "LIVE entry order accepted by Angel One.",
            "trade_id": trade_id,
            "order_id": order_id,
            "broker_order_id": broker_order_id,
            "symbol": symbol,
            "side": side,
            "qty": qty,
            "status": "PENDING",
            "order_mode": "LIVE",
        }

    @staticmethod
    def _build_order_params(resolved, side, qty):
        return {
            "variety": "NORMAL",
            "tradingsymbol": resolved["trading_symbol"],
            "symboltoken": str(resolved["symbol_token"]),
            "transactiontype": side,
            "exchange": "NSE",
            "ordertype": "MARKET",
            "producttype": "DELIVERY",
            "duration": "DAY",
            "price": "0",
            "quantity": str(qty),
        }

    def _record_audit(
        self,
        trade_id,
        trade,
        qty,
        side,
        broker_order_id,
        status,
        request,
        broker,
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
            "request_payload": request,
            "response_payload": response or {
                "broker_order_id": broker_order_id,
                "status": status,
            },
            "status": status,
            "error_message": error,
        })

    @staticmethod
    def _result(success, message):
        return {"success": success, "message": message}
