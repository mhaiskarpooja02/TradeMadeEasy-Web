
import logging
import math
import threading
from datetime import date, datetime
from zoneinfo import ZoneInfo

import config.trading_config as trading_config


logger = logging.getLogger(__name__)


class WatchlistEntryService:

    ENTRY_TOLERANCE = 2.0
    VALIDATION_KEYS = (
        "plan_exists",
        "plan_approved",
        "plan_not_expired",
        "plan_in_valid_approved_set",
        "latest_approved_plan",
        "trade_ready",
        "quote_valid",
        "entry_price_valid",
        "entry_range_match",
        "active_trade_detected",
        "pending_order_detected",
    )
    PENDING_PAPER_ENTRY_STATUSES = {
        "PENDING",
        "OPEN",
        "PARTIALLY_FILLED",
    }
    IST = ZoneInfo("Asia/Kolkata")

    _evaluation_lock = threading.Lock()

    def __init__(
        self,
        watchlist_repo,
        swing_plan_repo,
        trade_repo,
        quote_provider,
        entry_executor,
        order_repo,
        order_reconciler_factory,
    ):
        self.watchlist_repo = watchlist_repo
        self.swing_plan_repo = swing_plan_repo
        self.trade_repo = trade_repo
        self.quote_provider = quote_provider
        self.entry_executor = entry_executor
        self.order_repo = order_repo
        self.order_reconciler_factory = order_reconciler_factory

    @staticmethod
    def _as_dict(row):
        if row is None:
            return None

        if isinstance(row, dict):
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
    def _normalise_symbol(symbol):
        if symbol is None:
            return ""

        return str(symbol).strip().upper()

    @classmethod
    def _normalise_quote_symbol(cls, symbol):
        normalized = cls._normalise_symbol(symbol)
        for suffix in ("-EQ", "_EQ"):
            if normalized.endswith(suffix):
                return normalized[:-len(suffix)].strip()
        return normalized

    @staticmethod
    def _same_id(first, second):
        if first is None or second is None:
            return False

        return str(first).strip() == str(second).strip()

    def _get_active_trade_map(self):
        trades = self.trade_repo.fetch_active_trades()
        trade_map = {}

        for trade in trades:
            trade = self._as_dict(trade)

            if not isinstance(trade, dict):
                continue

            symbol = self._normalise_symbol(trade.get("symbol"))

            if symbol:
                trade_map[symbol] = trade

        return trade_map

    def _get_valid_plan_ids(self):
        today = datetime.now(self.IST).date().isoformat()

        plan_ids = self.swing_plan_repo.get_valid_approved_plan_ids(today)

        if plan_ids is None:
            return set()

        return {str(plan_id) for plan_id in plan_ids}

    def _get_quote(self, symbol):
        quote = self.quote_provider.get_ltp(
            exchange="NSE",
            trading_symbol=symbol,
        )

        if not quote:
            return {
                "valid": False,
                "retrieved": True,
                "requested_symbol": symbol,
                "returned_symbol": None,
                "reason": "No quote returned by market data provider.",
            }

        quote = self._as_dict(quote)

        if not isinstance(quote, dict):
            return {
                "valid": False,
                "retrieved": True,
                "requested_symbol": symbol,
                "returned_symbol": None,
                "reason": "Invalid quote response.",
            }

        returned_symbol = quote.get("response_symbol")
        normalized_returned_symbol = self._normalise_quote_symbol(
            returned_symbol
        )
        normalized_requested_symbol = self._normalise_quote_symbol(symbol)

        if (
            not normalized_returned_symbol
            or normalized_returned_symbol == "UNKNOWN"
            or normalized_returned_symbol != normalized_requested_symbol
        ):
            return {
                "valid": False,
                "retrieved": True,
                "requested_symbol": symbol,
                "returned_symbol": returned_symbol,
                "reason": (
                    "Quote symbol is missing or does not match the requested "
                    "Watchlist symbol."
                ),
            }

        ltp = self._positive_number(quote.get("ltp"))

        if ltp is None:
            return {
                "valid": False,
                "retrieved": True,
                "requested_symbol": symbol,
                "returned_symbol": returned_symbol,
                "reason": "Invalid or non-positive LTP.",
            }

        return {
            "valid": True,
            "retrieved": True,
            "requested_symbol": symbol,
            "returned_symbol": returned_symbol,
            "ltp": ltp,
            "source": quote.get("source"),
            "retrieved_at": quote.get("retrieved_at"),
            "exchange_timestamp": quote.get("exchange_timestamp"),
        }

    @classmethod
    def _new_validations(cls):
        return {
            key: {"status": "NOT_CHECKED", "value": None, "reason": ""}
            for key in cls.VALIDATION_KEYS
        }

    @staticmethod
    def _set_validation(result, key, status, value=None, reason=""):
        result["validations"][key] = {
            "status": status,
            "value": value,
            "reason": reason,
        }

    @staticmethod
    def _log_stock_result(result):
        validations = result.get("validations") or {}

        def check_value(name):
            return (validations.get(name) or {}).get("value")

        logger.info(
            "WATCHLIST_ENTRY stock_evaluation "
            "symbol=%s watchlist_id=%s trade_id=%s trade_status=%s "
            "plan_id=%s plan_status=%s plan_exists=%s plan_approved=%s "
            "plan_not_expired=%s plan_in_valid_approved_set=%s "
            "latest_approved_plan=%s trade_ready=%s "
            "requested_symbol=%s returned_quote_symbol=%s quote_valid=%s "
            "quote_retrieval=%s "
            "planned_entry=%s ltp=%s tolerance=%s range_lower=%s "
            "range_upper=%s entry_range_match=%s "
            "active_trade_detected=%s pending_order_detected=%s "
            "validations=%s final_status=%s reason=%s",
            result.get("symbol"),
            result.get("watchlist_id"),
            result.get("trade_id"),
            result.get("trade_status"),
            result.get("plan_id"),
            result.get("plan_status"),
            check_value("plan_exists"),
            check_value("plan_approved"),
            check_value("plan_not_expired"),
            check_value("plan_in_valid_approved_set"),
            check_value("latest_approved_plan"),
            check_value("trade_ready"),
            result.get("requested_symbol"),
            result.get("returned_quote_symbol"),
            check_value("quote_valid"),
            result.get("quote_retrieval_status"),
            result.get("planned_entry"),
            result.get("ltp"),
            result.get("allowed_tolerance"),
            (result.get("entry_range") or {}).get("minimum"),
            (result.get("entry_range") or {}).get("maximum"),
            check_value("entry_range_match"),
            check_value("active_trade_detected"),
            check_value("pending_order_detected"),
            validations,
            result.get("status"),
            result.get("reason"),
        )

    def _reconcile_entry(
        self,
        trade_id,
        order_id,
        fallback_fill_price=None,
        require_persisted_fill=False,
    ):
        orders = self.order_repo.fetch_by_trade(trade_id)

        matching_order = None

        for order in orders:
            order = self._as_dict(order)

            if not isinstance(order, dict):
                continue

            if not self._same_id(order.get("id"), order_id):
                continue

            if str(order.get("leg_type", "")).upper() != "ENTRY":
                continue

            if str(order.get("broker", "")).upper() != "PAPER":
                continue

            if str(order.get("order_mode", "")).upper() != "PAPER":
                continue

            matching_order = order
            break

        if matching_order is None:
            raise ValueError(
                "The PAPER ENTRY order returned by EntryExecutor "
                "could not be verified."
            )

        persisted_quantity = matching_order.get("paper_fill_qty")

        if require_persisted_fill and persisted_quantity is None:
            raise ValueError(
                "The existing PAPER ENTRY order has no persisted fill quantity."
            )

        quantity = int(
            persisted_quantity
            if persisted_quantity is not None
            else (matching_order.get("qty") or 0)
        )

        if quantity <= 0:
            raise ValueError("PAPER ENTRY order has invalid quantity.")

        fill_price = self._positive_number(
            matching_order.get("paper_fill_price")
        )

        if fill_price is None and not require_persisted_fill:
            fill_price = self._positive_number(fallback_fill_price)

        if fill_price is None:
            raise ValueError(
                "The original PAPER fill price is missing or invalid."
            )

        def status_provider(_order):
            return {
                "status": "complete",
                "filled_qty": quantity,
                "avg_price": fill_price,
            }

        reconciler = self.order_reconciler_factory(status_provider)

        result = reconciler.reconcile_order(matching_order)

        if result != "reconciled":
            raise RuntimeError(
                f"Unexpected entry reconciliation result: {result!r}"
            )

        return {
            "success": True,
            "order_id": order_id,
            "filled_qty": quantity,
            "average_price": fill_price,
            "status": "RECONCILED",
        }

    def _get_pending_paper_entry_orders(self, trade_id):
        orders = self.order_repo.fetch_by_trade(trade_id)
        matching_orders = []

        for order in orders:
            order = self._as_dict(order)

            if not isinstance(order, dict):
                continue

            if str(order.get("leg_type") or "").strip().upper() != "ENTRY":
                continue

            if str(order.get("broker") or "").strip().upper() != "PAPER":
                continue

            if str(order.get("order_mode") or "").strip().upper() != "PAPER":
                continue

            status = str(order.get("status") or "").strip().upper()
            if status not in self.PENDING_PAPER_ENTRY_STATUSES:
                continue

            matching_orders.append(order)

        return matching_orders

    def _recover_pending_paper_entry(self, trade_id, pending_orders=None):
        if pending_orders is None:
            pending_orders = self._get_pending_paper_entry_orders(trade_id)

        if len(pending_orders) != 1:
            raise ValueError(
                "Expected exactly one pending PAPER ENTRY order for the "
                f"trade; found {len(pending_orders)}."
            )

        order = pending_orders[0]
        order_id = order.get("id")

        if order_id is None:
            raise ValueError("The pending PAPER ENTRY order has no order ID.")

        return self._reconcile_entry(
            trade_id=trade_id,
            order_id=order_id,
            require_persisted_fill=True,
        )

    def _evaluate_stock(self, watchlist_item, trade_map, valid_plan_ids):
        item = self._as_dict(watchlist_item)
        if not isinstance(item, dict):
            result = {
                "symbol": "UNKNOWN",
                "watchlist_id": None,
                "status": "SKIPPED",
                "reason": "Invalid Watchlist record.",
                "validations": self._new_validations(),
            }
            self._log_stock_result(result)
            return result

        symbol = self._normalise_symbol(item.get("symbol"))
        result = {
            "symbol": symbol or "UNKNOWN",
            "watchlist_id": item.get("id"),
            "status": "SKIPPED",
            "reason": "",
            "validations": self._new_validations(),
            "allowed_tolerance": self.ENTRY_TOLERANCE,
            "requested_symbol": symbol or None,
        }

        def finish(status, reason):
            result["status"] = status
            result["reason"] = reason
            self._log_stock_result(result)
            return result

        if not symbol:
            return finish("SKIPPED", "Watchlist record has no symbol.")

        trade = trade_map.get(symbol)
        if not trade:
            self._set_validation(
                result,
                "trade_ready",
                "FAILED",
                False,
                "No trade is linked to this Watchlist symbol.",
            )
            self._set_validation(
                result,
                "active_trade_detected",
                "PASSED",
                False,
                "No active trade was found for this symbol.",
            )
            return finish(
                "WAITING",
                "No active trade is available for this symbol.",
            )

        trade_id = trade.get("id")
        trade_status = str(trade.get("status") or "").strip().upper()
        result.update({
            "trade_id": trade_id,
            "trade_status": trade_status,
            "plan_id": trade.get("swing_plan_id"),
        })
        if trade_id is None:
            self._set_validation(
                result, "trade_ready", "FAILED", False,
                "Trade has no trade ID.",
            )
            return finish("SKIPPED", "Trade has no trade ID.")

        active_detected = trade_status in {
            "ENTRY_IN_PROGRESS", "OPEN", "PARTIAL",
        }
        self._set_validation(
            result,
            "active_trade_detected",
            "FAILED" if active_detected else "PASSED",
            active_detected,
            (
                f"Trade is {trade_status} and blocks new submission."
                if active_detected
                else "No blocking active trade status was detected."
            ),
        )
        self._set_validation(
            result,
            "trade_ready",
            "PASSED" if trade_status == "READY" else "FAILED",
            trade_status == "READY",
            f"Trade status is {trade_status or 'UNKNOWN'}.",
        )

        if trade_status in {"ENTRY_IN_PROGRESS", "OPEN", "PARTIAL", "READY"}:
            try:
                pending_orders = self._get_pending_paper_entry_orders(trade_id)
            except Exception as exc:
                self._set_validation(
                    result, "pending_order_detected", "FAILED", None,
                    f"Pending-order lookup failed: {exc}",
                )
                return finish(
                    "PROCESSING_ERROR",
                    f"Could not verify pending PAPER ENTRY orders: {exc}",
                )

            pending_count = len(pending_orders)
            if trade_status == "READY":
                pending_is_safe = pending_count == 0
            elif trade_status == "ENTRY_IN_PROGRESS":
                pending_is_safe = pending_count == 1
            else:
                pending_is_safe = pending_count <= 1
            self._set_validation(
                result,
                "pending_order_detected",
                "PASSED" if pending_is_safe else "FAILED",
                pending_count > 0,
                (
                    f"Found {pending_count} pending PAPER ENTRY order(s)."
                    if pending_count
                    else "No pending PAPER ENTRY order was found."
                ),
            )

            if trade_status in {"OPEN", "PARTIAL"} and not pending_orders:
                return finish(
                    "ALREADY_ACTIVE",
                    f"Trade is already {trade_status}. "
                    "No pending PAPER entry order needs reconciliation.",
                )

            if trade_status in {"ENTRY_IN_PROGRESS", "OPEN", "PARTIAL"}:
                try:
                    recovery = self._recover_pending_paper_entry(
                        trade_id,
                        pending_orders,
                    )
                except Exception as exc:
                    logger.exception(
                        "PAPER entry reconciliation recovery failed for trade %s",
                        trade_id,
                    )
                    return finish(
                        "PENDING_RECONCILIATION",
                        "Pending PAPER entry requires manual review; "
                        f"reconciliation recovery failed: {exc}",
                    )

                result.update({
                    "order_id": recovery["order_id"],
                    "filled_qty": recovery["filled_qty"],
                    "average_price": recovery["average_price"],
                    "recovered": True,
                })
                return finish(
                    "EXECUTED",
                    "Existing PAPER entry order was recovered and reconciled.",
                )

            if trade_status != "READY":
                return finish(
                    "SKIPPED",
                    f"Trade status is {trade_status or 'UNKNOWN'}; "
                    "entry evaluation is not permitted.",
                )

            if pending_orders:
                return finish(
                    "PENDING_RECONCILIATION",
                    "A pending PAPER ENTRY order already exists for this "
                    "READY trade; no new order was submitted.",
                )

        if trade_status != "READY":
            return finish(
                "SKIPPED",
                f"Trade status is {trade_status or 'UNKNOWN'}; "
                "entry evaluation is not permitted.",
            )

        side = str(trade.get("side") or "").strip().upper()
        if side != "BUY":
            return finish(
                "SKIPPED",
                "Only BUY trades are supported by this check.",
            )

        plan_id = trade.get("swing_plan_id")
        result["plan_id"] = plan_id
        if plan_id is None:
            self._set_validation(
                result, "plan_exists", "FAILED", False,
                "Trade has no linked swing plan ID.",
            )
            return finish("SKIPPED", "Trade has no linked swing plan.")

        try:
            plan = self._as_dict(self.swing_plan_repo.fetch_by_id(plan_id))
        except Exception as exc:
            self._set_validation(
                result, "plan_exists", "FAILED", None,
                f"Plan lookup failed: {exc}",
            )
            return finish("PROCESSING_ERROR", f"Swing plan lookup failed: {exc}")

        plan_exists = isinstance(plan, dict)
        self._set_validation(
            result,
            "plan_exists",
            "PASSED" if plan_exists else "FAILED",
            plan_exists,
            "Linked swing plan was found." if plan_exists
            else "Linked swing plan was not found.",
        )
        if not plan_exists:
            return finish("SKIPPED", "Linked swing plan was not found.")

        plan_status = str(plan.get("status") or "").strip().upper()
        result["plan_status"] = plan_status
        plan_approved = plan_status == "APPROVED"
        self._set_validation(
            result,
            "plan_approved",
            "PASSED" if plan_approved else "FAILED",
            plan_approved,
            f"Swing plan status is {plan_status or 'UNKNOWN'}.",
        )

        expiry_value = plan.get("expiry_date")
        try:
            expiry_date = (
                date.fromisoformat(str(expiry_value)[:10])
                if expiry_value
                else None
            )
            plan_not_expired = (
                expiry_date is None
                or expiry_date >= datetime.now(self.IST).date()
            )
            expiry_reason = (
                "Swing plan has no expiry date."
                if expiry_date is None
                else f"Swing plan expiry date is {expiry_date.isoformat()}."
            )
        except (TypeError, ValueError):
            plan_not_expired = False
            expiry_reason = "Swing plan expiry date is invalid."
        self._set_validation(
            result,
            "plan_not_expired",
            "PASSED" if plan_not_expired else "FAILED",
            plan_not_expired,
            expiry_reason,
        )

        plan_id_is_valid = str(plan_id) in valid_plan_ids
        self._set_validation(
            result,
            "plan_in_valid_approved_set",
            "PASSED" if plan_id_is_valid else "FAILED",
            plan_id_is_valid,
            (
                "Plan is in the repository's valid approved plan set."
                if plan_id_is_valid
                else "Plan is absent from the repository's valid approved "
                "plan set."
            ),
        )
        if not plan_approved or not plan_not_expired or not plan_id_is_valid:
            return finish(
                "SKIPPED",
                "Linked swing plan is not currently valid and approved.",
            )

        latest_approved_plan_id = (
            self.swing_plan_repo.get_latest_approved_plan_id_by_symbol(symbol)
        )
        latest_match = self._same_id(latest_approved_plan_id, plan_id)
        self._set_validation(
            result,
            "latest_approved_plan",
            "PASSED" if latest_match else "FAILED",
            latest_match,
            (
                "Trade links to the latest approved plan."
                if latest_match
                else "Trade does not link to the latest approved plan."
            ),
        )
        if not latest_match:
            return finish(
                "SKIPPED",
                "Trade does not match the latest approved swing plan.",
            )

        planned_entry = self._positive_number(
            trade.get("planned_entry") or trade.get("entry")
        )
        price_valid = planned_entry is not None
        self._set_validation(
            result,
            "entry_price_valid",
            "PASSED" if price_valid else "FAILED",
            price_valid,
            (
                "Planned entry is a positive finite number."
                if price_valid
                else "Planned entry is invalid or non-positive."
            ),
        )
        if not price_valid:
            return finish("SKIPPED", "Trade has an invalid planned entry price.")

        upper_limit = planned_entry + self.ENTRY_TOLERANCE
        result.update({
            "planned_entry": planned_entry,
            "entry_range": {
                "minimum": planned_entry,
                "maximum": upper_limit,
            },
            "requested_symbol": symbol,
        })

        try:
            quote = self._get_quote(symbol)
        except Exception as exc:
            quote = {
                "valid": False,
                "retrieved": False,
                "requested_symbol": getattr(
                    exc, "requested_symbol", symbol
                ),
                "returned_symbol": getattr(exc, "response_symbol", None),
                "reason": f"Quote retrieval failed: {exc}",
            }
        result["requested_symbol"] = quote.get("requested_symbol", symbol)
        result["returned_quote_symbol"] = quote.get("returned_symbol")
        result["quote_retrieval_status"] = (
            "SUCCESS" if quote.get("retrieved") else "FAILED"
        )
        quote_valid = bool(quote.get("valid"))
        self._set_validation(
            result,
            "quote_valid",
            "PASSED" if quote_valid else "FAILED",
            quote_valid,
            "Quote identity and LTP are valid."
            if quote_valid else quote.get("reason", "Invalid quote."),
        )
        if not quote_valid:
            return finish(
                "PROCESSING_ERROR",
                quote.get("reason", "Quote retrieval failed."),
            )

        ltp = quote["ltp"]
        result.update({
            "ltp": ltp,
            "quote_source": quote.get("source"),
            "retrieved_at": quote.get("retrieved_at"),
        })
        in_range = planned_entry <= ltp <= upper_limit
        self._set_validation(
            result,
            "entry_range_match",
            "PASSED" if in_range else "FAILED",
            in_range,
            "Entry condition E <= LTP <= E + 2 was evaluated."
            if in_range
            else "LTP is outside the inclusive planned-entry range.",
        )
        if not in_range:
            reason = (
                "LTP is below the planned entry price."
                if ltp < planned_entry
                else "LTP is above the permitted entry range."
            )
            return finish("WAITING", reason)

        try:
            execution = self.entry_executor.execute(
                trade_id,
                paper_fill_price=ltp,
            )
        except Exception as exc:
            logger.exception("PAPER entry execution failed for %s", symbol)
            return finish("PROCESSING_ERROR", f"Entry execution failed: {exc}")

        execution = self._as_dict(execution)
        if not isinstance(execution, dict) or not execution.get("success"):
            reason = (
                execution.get(
                    "message", "EntryExecutor did not confirm success."
                )
                if isinstance(execution, dict)
                else "Invalid EntryExecutor response."
            )
            return finish("EXECUTION_FAILED", reason)

        order_id = execution.get("order_id")
        if order_id is None:
            return finish(
                "PENDING_RECONCILIATION",
                "EntryExecutor succeeded but did not return an order ID. "
                "The trade requires reconciliation.",
            )

        result["order_id"] = order_id
        try:
            reconciliation = self._reconcile_entry(
                trade_id=trade_id,
                order_id=order_id,
                fallback_fill_price=ltp,
            )
        except Exception as exc:
            logger.exception(
                "PAPER entry reconciliation failed for %s, order %s",
                symbol,
                order_id,
            )
            return finish(
                "PENDING_RECONCILIATION",
                f"PAPER entry was submitted, but reconciliation failed. "
                f"Order {order_id}: {exc}",
            )

        result["filled_qty"] = reconciliation["filled_qty"]
        result["average_price"] = reconciliation["average_price"]
        return finish(
            "EXECUTED",
            "PAPER entry filled and reconciled successfully.",
        )

    def evaluate(self):
        if not getattr(trading_config, "PAPER_TRADE", False):
            return {
                "success": False,
                "message": "PAPER trading is disabled. No entries were evaluated.",
                "results": [],
            }

        if not self._evaluation_lock.acquire(blocking=False):
            return {
                "success": False,
                "message": "An entry evaluation is already running.",
                "results": [],
            }

        try:
            watchlist = self.watchlist_repo.fetch_all()

            watchlist = [
                self._as_dict(item)
                for item in watchlist
            ]

            # Evaluate every Watchlist record except archived records.
            watchlist = [
                item
                for item in watchlist
                if (
                    not isinstance(item, dict)
                    or str(item.get("status") or "").strip().upper()
                    != "ARCHIVED"
                )
            ]

            trade_map = self._get_active_trade_map()
            valid_plan_ids = self._get_valid_plan_ids()

            results = []

            for item in watchlist:
                try:
                    result = self._evaluate_stock(
                        watchlist_item=item,
                        trade_map=trade_map,
                        valid_plan_ids=valid_plan_ids,
                    )
                except Exception as exc:
                    logger.exception(
                        "Unexpected Watchlist evaluation error for %s",
                        item.get("symbol") if isinstance(item, dict) else "UNKNOWN",
                    )

                    result = {
                        "symbol": (
                            item.get("symbol")
                            if isinstance(item, dict)
                            else "UNKNOWN"
                        ),
                        "watchlist_id": (
                            item.get("id") if isinstance(item, dict) else None
                        ),
                        "status": "PROCESSING_ERROR",
                        "reason": str(exc),
                        "validations": self._new_validations(),
                    }
                    self._log_stock_result(result)

                results.append(result)

            executed = sum(
                1 for item in results
                if item["status"] == "EXECUTED"
            )

            summary = {
                "total": len(results),
                "fully_evaluated": sum(
                    1 for item in results
                    if (
                        item.get("validations", {})
                        .get("entry_range_match", {})
                        .get("status") != "NOT_CHECKED"
                    )
                ),
                "executed": executed,
                "waiting": sum(
                    1 for item in results
                    if item["status"] == "WAITING"
                ),
                "already_active": sum(
                    1 for item in results
                    if item["status"] == "ALREADY_ACTIVE"
                ),
                "pending_reconciliation": sum(
                    1 for item in results
                    if item["status"] == "PENDING_RECONCILIATION"
                ),
                "skipped": sum(
                    1 for item in results
                    if item["status"] == "SKIPPED"
                ),
                "errors": sum(
                    1 for item in results
                    if item["status"] in {
                        "PROCESSING_ERROR",
                        "EXECUTION_FAILED",
                    }
                ),
            }
            logger.info(
                "WATCHLIST_ENTRY evaluation_summary "
                "total_records=%s fully_evaluated=%s executed=%s "
                "waiting=%s already_active=%s pending_reconciliation=%s "
                "skipped=%s errors=%s",
                summary["total"],
                summary["fully_evaluated"],
                summary["executed"],
                summary["waiting"],
                summary["already_active"],
                summary["pending_reconciliation"],
                summary["skipped"],
                summary["errors"],
            )

            return {
                "success": True,
                "message": "Watchlist entry evaluation completed.",
                "evaluated_at": datetime.now(self.IST).isoformat(),
                "summary": summary,
                "results": results,
            }

        finally:
            self._evaluation_lock.release()
