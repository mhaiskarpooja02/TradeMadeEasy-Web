import logging
import math
from datetime import date, datetime
from zoneinfo import ZoneInfo
from utils.trading_time import current_market_time, is_market_open

import config.trading_config as trading_config

from core.entry_eligibility import (
    ENTRY_PRICE_TOLERANCE,
    validate_trade_plan,
)
from core.entry_executor import EntryExecutor
from core.order_reconciler import OrderReconciler
from core.trade_finalizer import TradeFinalizer
from core.missed_entry_tracker import MissedEntryTracker


logger = logging.getLogger(__name__)


class ReadyTradeMonitor:
    IST = ZoneInfo("Asia/Kolkata")
    PAPER_RECOVERY_STATUSES = {
        "PENDING",
        "OPEN",
        "PARTIALLY_FILLED",
        "FILLED",
    }

    def __init__(
        self,
        trade_repo,
        swing_plan_repo,
        stock_repo,
        order_repo,
        settings_repo,
        trade_history_repo,
        quote_provider,
        *,
        entry_executor=None,
        order_reconciler_factory=None,
        missed_entry_tracker=None,
    ):
        self.trade_repo = trade_repo
        self.swing_plan_repo = swing_plan_repo
        self.stock_repo = stock_repo
        self.order_repo = order_repo
        self.settings_repo = settings_repo
        self.trade_history_repo = trade_history_repo
        self.quote_provider = quote_provider
        self.entry_executor = entry_executor or EntryExecutor(
            trade_repo=trade_repo,
            order_repo=order_repo,
            angel_client=None,
        )
        self.order_reconciler_factory = (
            order_reconciler_factory or self._build_order_reconciler
        )
        self.missed_entry_tracker = (
            missed_entry_tracker or MissedEntryTracker()
        )

    @staticmethod
    def _as_dict(row):
        if row is None or isinstance(row, dict):
            return row
        try:
            return dict(row)
        except (TypeError, ValueError):
            return row

    @staticmethod
    def _positive_number(value):
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        if not math.isfinite(number) or number <= 0:
            return None
        return number

    @staticmethod
    def _plan_is_expired(plan, today):
        if not isinstance(plan, dict):
            return False
        if str(plan.get("status") or "").strip().upper() == "EXPIRED":
            return True
        expiry_value = plan.get("expiry_date")
        if not expiry_value:
            return False
        try:
            expiry_date = date.fromisoformat(str(expiry_value)[:10])
        except (TypeError, ValueError):
            return False
        return expiry_date < today

    def _invalidate_ready_trade(self, trade_id, reason):
        try:
            invalidated = self.trade_repo.invalidate_trade(
                trade_id,
                reason,
            )
        except Exception as exc:
            logger.exception(
                "Could not invalidate expired or below-SL READY trade %s.",
                trade_id,
            )
            return {
                "status": "INVALIDATION_FAILED",
                "trade_id": trade_id,
                "reason": f"{reason} Invalidation failed: {exc}",
            }

        if invalidated:
            return {
                "status": "INVALIDATED",
                "trade_id": trade_id,
                "reason": reason,
            }

        current = self.trade_repo.fetch_by_id(trade_id)
        if (
            isinstance(current, dict)
            and str(current.get("status") or "").strip().upper()
            == "INVALID"
        ):
            return {
                "status": "ALREADY_INVALIDATED",
                "trade_id": trade_id,
                "reason": reason,
            }
        return {
            "status": "SKIPPED",
            "trade_id": trade_id,
            "reason": (
                "Trade was no longer READY; conditional invalidation "
                "did not change its status."
            ),
        }

    @staticmethod
    def _normalize_symbol(symbol):
        normalized = str(symbol or "").strip().upper()
        for suffix in ("-EQ", "_EQ"):
            if normalized.endswith(suffix):
                return normalized[:-len(suffix)].strip()
        return normalized

    def _build_order_reconciler(self, status_provider):
        finalizer = TradeFinalizer(
            trade_repo=self.trade_repo,
            trade_history_repo=self.trade_history_repo,
        )
        return OrderReconciler(
            order_repo=self.order_repo,
            trade_repo=self.trade_repo,
            status_provider=status_provider,
            settings_repo=self.settings_repo,
            trade_finalizer=finalizer,
        )

    def _entry_orders(self, trade_id):
        orders = self.order_repo.fetch_by_trade(trade_id)
        if not isinstance(orders, (list, tuple)):
            raise RuntimeError(
                "Could not verify existing ENTRY orders for the trade."
            )
        result = []
        for row in orders:
            order = self._as_dict(row)
            if not isinstance(order, dict):
                raise RuntimeError(
                    "An existing trade order could not be verified."
                )
            if str(order.get("leg_type") or "").strip().upper() == "ENTRY":
                result.append(order)
        return result

    @staticmethod
    def _is_active_or_filled_terminal(order):
        return EntryExecutor._is_active_or_filled_terminal(order)

    @staticmethod
    def _is_paper_order(order):
        return (
            str(order.get("broker") or "").strip().upper() == "PAPER"
            and str(order.get("order_mode") or "").strip().upper()
            == "PAPER"
        )

    def _reconcile_paper_entry(self, trade, order):
        if not self._is_paper_order(order):
            raise ValueError("Entry order is not a PAPER order.")

        status = str(order.get("status") or "").strip().upper()
        if status not in self.PAPER_RECOVERY_STATUSES:
            raise ValueError(
                f"PAPER entry order status {status or 'UNKNOWN'} "
                "requires manual review."
            )

        quantity_value = order.get("paper_fill_qty")
        price_value = self._positive_number(order.get("paper_fill_price"))
        if quantity_value is None or price_value is None:
            raise ValueError(
                "PAPER entry order has no complete persisted fill."
            )

        try:
            quantity = int(quantity_value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(
                "PAPER entry order has an invalid persisted fill quantity."
            ) from exc

        if quantity <= 0:
            raise ValueError(
                "PAPER entry order has an invalid persisted fill quantity."
            )

        def status_provider(_order):
            return {
                "status": "complete",
                "filled_qty": quantity,
                "avg_price": price_value,
            }

        reconciler = self.order_reconciler_factory(status_provider)
        result = reconciler.reconcile_order(order)
        if result not in ("reconciled", "unchanged"):
            raise RuntimeError(
                f"Unexpected PAPER entry reconciliation result: {result!r}"
            )

        return {
            "status": "RECONCILED",
            "trade_id": trade.get("id"),
            "order_id": order.get("id"),
            "filled_qty": quantity,
            "average_price": price_value,
        }

    def _recover_existing_entry_order(self, trade, entry_orders):
        trade_id = trade["id"]
        trade_status = str(trade.get("status") or "").strip().upper()
        active_orders = [
            order for order in entry_orders
            if self._is_active_or_filled_terminal(order)
        ]

        if not active_orders:
            if trade_status == "ENTRY_IN_PROGRESS":
                return {
                    "status": "PENDING_RECONCILIATION",
                    "trade_id": trade_id,
                    "reason": (
                        "Trade is ENTRY_IN_PROGRESS without a verifiable "
                        "active entry order; automatic retry is blocked."
                    ),
                }
            return None

        if trade_status == "READY":
            try:
                claimed = self.trade_repo.promote_if_ready(trade_id)
            except Exception:
                logger.exception(
                    "Could not claim READY trade %s for existing-order "
                    "reconciliation.",
                    trade_id,
                )
                return {
                    "status": "PENDING_RECONCILIATION",
                    "trade_id": trade_id,
                    "reason": "Could not claim trade for order recovery.",
                }
            if not claimed:
                return {
                    "status": "SKIPPED",
                    "trade_id": trade_id,
                    "reason": "Trade status changed before order recovery.",
                }
        elif trade_status != "ENTRY_IN_PROGRESS":
            return {
                "status": "SKIPPED",
                "trade_id": trade_id,
                "reason": f"Trade is {trade_status}; no entry retry allowed.",
            }

        if len(active_orders) != 1:
            message = (
                f"Found {len(active_orders)} active ENTRY orders; "
                "automatic recovery is blocked."
            )
            logger.error("Trade %s: %s", trade_id, message)
            return {
                "status": "PENDING_RECONCILIATION",
                "trade_id": trade_id,
                "reason": message,
            }

        order = active_orders[0]
        if not self._is_paper_order(order):
            message = (
                "An active non-PAPER ENTRY order exists; automatic "
                "monitoring cannot reconcile or replace it."
            )
            logger.error("Trade %s: %s", trade_id, message)
            return {
                "status": "PENDING_RECONCILIATION",
                "trade_id": trade_id,
                "order_id": order.get("id"),
                "reason": message,
            }

        try:
            return self._reconcile_paper_entry(trade, order)
        except Exception as exc:
            logger.exception(
                "PAPER ENTRY recovery failed for trade %s, order %s.",
                trade_id,
                order.get("id"),
            )
            return {
                "status": "PENDING_RECONCILIATION",
                "trade_id": trade_id,
                "order_id": order.get("id"),
                "reason": str(exc),
            }

    def _quote(self, trade):
        symbol = str(trade.get("symbol") or "").strip().upper()
        stock = self.stock_repo.get_active_symbol(symbol)
        if not stock:
            return None, "No active NSE stock-master record was found."

        trading_symbol = str(
            stock.get("trading_symbol") or ""
        ).strip().upper()
        if not trading_symbol:
            return None, "Stock-master trading symbol is missing."

        quote = self.quote_provider.get_ltp(
            "NSE",
            trading_symbol,
            stock.get("token"),
        )
        quote = self._as_dict(quote)
        if not isinstance(quote, dict):
            return None, "NSE quote provider returned an invalid response."

        requested_symbol = self._normalize_symbol(trading_symbol)
        response_symbol = self._normalize_symbol(
            quote.get("response_symbol")
        )
        if not response_symbol or response_symbol != requested_symbol:
            return None, (
                "NSE quote symbol did not match the requested symbol."
            )

        ltp = self._positive_number(quote.get("ltp"))
        if ltp is None:
            return None, "NSE quote returned an invalid LTP."
        return ltp, None

    def _track_shadow_observation(
        self,
        trade,
        planned_entry,
        *,
        ltp=None,
        data_quality="VALID",
        data_quality_reason=None,
    ):
        try:
            return self.missed_entry_tracker.observe(
                trade=trade,
                planned_entry=planned_entry,
                ltp=ltp,
                observed_at=current_market_time(),
                data_quality=data_quality,
                data_quality_reason=data_quality_reason,
            )
        except Exception:
            logger.exception(
                "Missed-entry shadow tracking failed for trade %s.",
                trade.get("id"),
            )
            return None

    def _process_ready_trade(
        self,
        trade,
        valid_plan_ids,
        today,
        *,
        allow_new_entry=True,
        market_open=True,
        plan_error=None,
        quote_cache=None,
    ):
        trade_id = trade.get("id")
        symbol = str(trade.get("symbol") or "").strip().upper()
        if trade_id is None or not symbol:
            return {
                "status": "BLOCKED",
                "trade_id": trade_id,
                "reason": "READY trade has no ID or symbol.",
            }
        try:
            trade_id = int(trade_id)
        except (TypeError, ValueError, OverflowError):
            return {
                "status": "BLOCKED",
                "trade_id": trade_id,
                "reason": "READY trade has an invalid ID.",
            }

        try:
            entry_orders = self._entry_orders(trade_id)
        except Exception as exc:
            logger.exception(
                "ENTRY order lookup failed for READY trade %s.",
                trade_id,
            )
            return {
                "status": "PENDING_RECONCILIATION",
                "trade_id": trade_id,
                "reason": f"Could not verify existing ENTRY orders: {exc}",
            }

        recovery = self._recover_existing_entry_order(
            trade,
            entry_orders,
        )
        if recovery is not None:
            return recovery
        if not market_open:
            return {
                "status": "WAITING",
                "trade_id": trade_id,
                "symbol": symbol,
                "reason": (
                    "Market is closed. New PAPER entries are allowed "
                    "only during 09:15–15:30 IST on trading days."
                ),
            }
        if plan_error:
            return {
                "status": "BLOCKED",
                "trade_id": trade_id,
                "reason": (
                    "Could not retrieve currently valid plans: "
                    f"{plan_error}"
                ),
            }

        side = str(trade.get("side") or "").strip().upper()
        if side != "BUY":
            return {
                "status": "BLOCKED",
                "trade_id": trade_id,
                "reason": "Only BUY trades are supported by this check.",
            }

        try:
            plan = validate_trade_plan(
                trade=trade,
                swing_plan_repo=self.swing_plan_repo,
                valid_plan_ids=valid_plan_ids,
                today=today,
            )
        except Exception as exc:
            logger.exception(
                "Swing plan validation failed for READY trade %s.",
                trade_id,
            )
            return {
                "status": "BLOCKED",
                "trade_id": trade_id,
                "reason": f"Swing plan validation failed: {exc}",
            }

        if not plan["eligible"]:
            plan_data = plan.get("plan")
            if self._plan_is_expired(plan_data, today):
                expiry_date = str(
                    plan_data.get("expiry_date") or ""
                )[:10]
                reason = (
                    f"Linked swing plan expired on {expiry_date}."
                    if expiry_date
                    else "Linked swing plan is marked expired."
                )
                return self._invalidate_ready_trade(trade_id, reason)
            return {
                "status": "BLOCKED",
                "trade_id": trade_id,
                "reason": plan["reason"],
            }

        planned_entry = self._positive_number(
            trade.get("planned_entry") or trade.get("entry")
        )
        if planned_entry is None:
            return {
                "status": "BLOCKED",
                "trade_id": trade_id,
                "reason": "Planned entry is invalid or non-positive.",
            }

        try:
            if self.trade_repo.has_open_trade(
                symbol,
                include_ready=False,
            ):
                return {
                    "status": "WAITING",
                    "trade_id": trade_id,
                    "reason": (
                        "Another ENTRY_IN_PROGRESS, OPEN, or PARTIAL trade "
                        "already exists for this symbol."
                    ),
                }
        except Exception as exc:
            logger.exception(
                "Active-trade check failed for READY trade %s.",
                trade_id,
            )
            return {
                "status": "BLOCKED",
                "trade_id": trade_id,
                "reason": f"Could not verify active trades: {exc}",
            }

        try:
            if quote_cache is not None and symbol in quote_cache:
                ltp, quote_error = quote_cache[symbol]
            else:
                ltp, quote_error = self._quote(trade)
                if quote_cache is not None:
                    quote_cache[symbol] = (ltp, quote_error)
        except Exception as exc:
            logger.warning(
                "READY trade quote unavailable; will retry next cycle: "
                "trade=%s symbol=%s error=%s",
                trade_id,
                symbol,
                exc,
            )
            self._track_shadow_observation(
                trade,
                planned_entry,
                data_quality="MISSING",
                data_quality_reason=str(exc),
            )
            return {
                "status": "WAITING",
                "trade_id": trade_id,
                "reason": f"Quote retrieval failed: {exc}",
            }

        if quote_error:
            logger.warning(
                "READY trade quote invalid; will retry next cycle: "
                "trade=%s symbol=%s reason=%s",
                trade_id,
                symbol,
                quote_error,
            )
            self._track_shadow_observation(
                trade,
                planned_entry,
                data_quality="INVALID",
                data_quality_reason=quote_error,
            )
            return {
                "status": "WAITING",
                "trade_id": trade_id,
                "reason": quote_error,
            }

        self._track_shadow_observation(
            trade,
            planned_entry,
            ltp=ltp,
            data_quality="VALID",
        )

        if not allow_new_entry:
            return {
                "status": "WAITING",
                "trade_id": trade_id,
                "reason": (
                    "A newer READY trade exists for this symbol; "
                    "the older record was not submitted."
                ),
            }

        planned_sl = self._positive_number(
            (plan.get("plan") or {}).get("sl")
        )
        if planned_sl is None:
            return {
                "status": "BLOCKED",
                "trade_id": trade_id,
                "reason": "The approved plan has an invalid stop-loss price.",
            }
        if ltp < planned_sl:
            reason = (
                f"Valid NSE LTP {ltp:.4f} is below planned stop loss "
                f"{planned_sl:.4f}."
            )
            return self._invalidate_ready_trade(trade_id, reason)

        upper_limit = planned_entry + ENTRY_PRICE_TOLERANCE
        if not planned_entry <= ltp <= upper_limit:
            reason = (
                "LTP is below the planned entry price."
                if ltp < planned_entry
                else "LTP is above the permitted entry range."
            )
            logger.info(
                "READY trade remains READY: trade=%s symbol=%s "
                "planned_entry=%.4f ltp=%.4f upper_limit=%.4f",
                trade_id,
                symbol,
                planned_entry,
                ltp,
                upper_limit,
            )
            return {
                "status": "WAITING",
                "trade_id": trade_id,
                "symbol": symbol,
                "ltp": ltp,
                "reason": reason,
            }

        try:
            execution = self.entry_executor.execute(
                trade_id,
                paper_fill_price=ltp,
                paper_only=True,
            )
        except Exception as exc:
            logger.exception(
                "PAPER EntryExecutor failed for READY trade %s.",
                trade_id,
            )
            return {
                "status": "EXECUTION_FAILED",
                "trade_id": trade_id,
                "reason": str(exc),
            }

        execution = self._as_dict(execution)
        if not isinstance(execution, dict) or not execution.get("success"):
            reason = (
                execution.get("message", "EntryExecutor did not confirm success.")
                if isinstance(execution, dict)
                else "EntryExecutor returned an invalid response."
            )
            return {
                "status": "EXECUTION_FAILED",
                "trade_id": trade_id,
                "reason": reason,
            }

        order_id = execution.get("order_id")
        if order_id is None:
            return {
                "status": "PENDING_RECONCILIATION",
                "trade_id": trade_id,
                "reason": (
                    "PAPER entry has no verifiable order ID; automatic "
                    "retry is blocked."
                ),
            }

        try:
            order = self.order_repo.fetch_by_id(order_id)
            order = self._as_dict(order)
            if not isinstance(order, dict):
                raise ValueError(
                    "EntryExecutor order could not be reloaded."
                )
            return self._reconcile_paper_entry(trade, order)
        except Exception as exc:
            logger.exception(
                "PAPER entry reconciliation failed for trade %s order %s.",
                trade_id,
                order_id,
            )
            return {
                "status": "PENDING_RECONCILIATION",
                "trade_id": trade_id,
                "order_id": order_id,
                "reason": str(exc),
            }


    def run_cycle(self):
        if not trading_config.PAPER_TRADE:
            return {
                "status": "DISABLED",
                "reason": "PAPER_MODE_NOT_ENABLED",
                "processed": 0,
                "results": [],
            }

        now = current_market_time()
        today = now.date()
        market_open = is_market_open(now)

        try:
            self.missed_entry_tracker.close_eod(today.isoformat(), now=now)
        except Exception:
            logger.exception("Missed-entry EOD closure failed.")

        ready_trades = [
            self._as_dict(trade)
            for trade in self.trade_repo.fetch_ready_trades()
        ]
        active_trades = [
            self._as_dict(trade)
            for trade in self.trade_repo.fetch_active_trades()
        ]

        in_progress = [
            trade for trade in active_trades
            if (
                isinstance(trade, dict)
                and str(trade.get("status") or "").strip().upper()
                == "ENTRY_IN_PROGRESS"
            )
        ]

        results = []
        quote_cache = {}

        # Existing entry-order recovery remains available outside
        # market hours. Do not move the market-hours guard above this.
        for trade in in_progress:
            trade_id = trade.get("id")

            try:
                entry_orders = self._entry_orders(trade_id)
                recovery = self._recover_existing_entry_order(
                    trade,
                    entry_orders,
                )
                results.append(recovery or {
                    "status": "PENDING_RECONCILIATION",
                    "trade_id": trade_id,
                    "reason": "Entry remains in progress.",
                })

            except Exception as exc:
                logger.exception(
                    "ENTRY_IN_PROGRESS recovery failed for trade %s.",
                    trade_id,
                )
                results.append({
                    "status": "PENDING_RECONCILIATION",
                    "trade_id": trade_id,
                    "reason": str(exc),
                })

        try:
            valid_plan_ids = (
                self.swing_plan_repo.get_valid_approved_plan_ids(
                    today.isoformat()
                )
            )
            valid_plan_ids = {
                str(plan_id) for plan_id in (valid_plan_ids or ())
            }
            plan_error = None

        except Exception as exc:
            logger.exception("Could not retrieve currently valid plans.")
            valid_plan_ids = set()
            plan_error = str(exc)

        latest_ready_by_symbol = {}

        for trade in ready_trades:
            if not isinstance(trade, dict):
                continue

            symbol = str(
                trade.get("symbol") or ""
            ).strip().upper()

            if not symbol:
                continue

            try:
                trade_id = int(trade.get("id"))
            except (TypeError, ValueError, OverflowError):
                continue

            previous = latest_ready_by_symbol.get(symbol)

            if (
                previous is None
                or trade_id > int(previous.get("id"))
            ):
                latest_ready_by_symbol[symbol] = trade

        for trade in ready_trades:
            if not isinstance(trade, dict):
                results.append({
                    "status": "BLOCKED",
                    "reason": "Invalid READY trade record.",
                })
                continue

            symbol = str(
                trade.get("symbol") or ""
            ).strip().upper()

            is_latest_ready = (
                latest_ready_by_symbol.get(symbol) is trade
            )

            results.append(
                self._process_ready_trade(
                    trade,
                    valid_plan_ids,
                    today,
                    allow_new_entry=is_latest_ready,
                    market_open=market_open,
                    plan_error=plan_error,
                    quote_cache=quote_cache,
                )
            )

        errors = sum(
            result.get("status") in {
                "BLOCKED",
                "EXECUTION_FAILED",
                "PENDING_RECONCILIATION",
            }
            for result in results
        )

        return {
            "status": "PARTIAL" if errors else "COMPLETED",
            "processed": len(results),
            "eligible": sum(
                result.get("status") == "RECONCILED"
                for result in results
            ),
            "waiting": sum(
                result.get("status") == "WAITING"
                for result in results
            ),
            "errors": errors,
            "results": results,
        }

    def close(self):
        repositories = (
            self.stock_repo,
            self.swing_plan_repo,
            self.trade_repo,
            self.order_repo,
            self.settings_repo,
            self.trade_history_repo,
            self.missed_entry_tracker,
        )
        for repository in repositories:
            try:
                close = getattr(repository, "close", None)
                if callable(close):
                    close()
                    continue
                connection = getattr(repository, "connection", None)
                if connection is not None:
                    connection.close()
            except Exception:
                logger.exception(
                    "Ready monitor repository cleanup failed: %s",
                    type(repository).__name__,
                )
