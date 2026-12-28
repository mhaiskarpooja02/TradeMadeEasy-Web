
import logging
import math
import threading
import time
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

import config.trading_config as trading_config
from core.entry_eligibility import (
    ENTRY_PRICE_TOLERANCE,
    PlanLookupError,
    validate_trade_plan,
)


logger = logging.getLogger(__name__)


class WatchlistEntryService:

    ENTRY_TOLERANCE = ENTRY_PRICE_TOLERANCE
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

        logger.info(
            "WATCHLIST_ENTRY TRADE_LOOKUP_BATCH "
            "lookup_method=trade_repo.fetch_active_trades returned_records=%s "
            "matching_symbols=%s",
            len(trades),
            len(trade_map),
        )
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
        response_type = type(quote).__name__

        if not quote:
            return {
                "valid": False,
                "retrieved": False,
                "requested_symbol": symbol,
                "returned_symbol": None,
                "response_type": response_type,
                "provider_status": "EMPTY",
                "reason": "No quote returned by market data provider.",
            }

        quote = self._as_dict(quote)

        if not isinstance(quote, dict):
            return {
                "valid": False,
                "retrieved": True,
                "requested_symbol": symbol,
                "returned_symbol": None,
                "response_type": response_type,
                "provider_status": "INVALID_RESPONSE",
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
                "ltp": quote.get("ltp"),
                "response_type": response_type,
                "provider_status": (
                    quote.get("status")
                    or quote.get("status_code")
                    or "RETURNED"
                ),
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
                "ltp": quote.get("ltp"),
                "response_type": response_type,
                "provider_status": (
                    quote.get("status")
                    or quote.get("status_code")
                    or "RETURNED"
                ),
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
            "response_type": response_type,
            "provider_status": (
                quote.get("status")
                or quote.get("status_code")
                or "RETURNED"
            ),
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

    def _evaluate_stock(
        self,
        watchlist_item,
        trade_map,
        valid_plan_ids,
        evaluation_id=None,
    ):
        pipeline_stages = (
            "INITIALIZATION",
            "WATCHLIST_TRADE_LOOKUP",
            "PENDING_ORDER_CHECK",
            "PLAN_VALIDATION",
            "ENTRY_PRICE_VALIDATION",
            "QUOTE_RETRIEVAL",
            "ENTRY_RANGE_VALIDATION",
            "EXECUTION",
            "RECONCILIATION",
        )
        stage = "INITIALIZATION"
        execution_attempted = False

        item = self._as_dict(watchlist_item)
        if not isinstance(item, dict):
            result = {
                "symbol": "UNKNOWN",
                "watchlist_id": None,
                "status": "SKIPPED",
                "reason": "Invalid Watchlist record.",
                "validations": self._new_validations(),
                "trade_lookup_attempted": False,
                "trade_linked": False,
                "quote_request_attempted": False,
                "quote_retrieval_status": "NOT_ATTEMPTED",
                "execution_attempted": False,
                "early_exit": True,
                "early_exit_stage": "INITIALIZATION",
            }
            for validation in result["validations"].values():
                validation["reason"] = (
                    "Not checked because the Watchlist record is invalid."
                )
            logger.warning(
                "WATCHLIST_ENTRY PROCESS_START evaluation_id=%s "
                "requested_symbol=UNKNOWN watchlist_id=None trade_id=None "
                "plan_id=None plan_status=None",
                evaluation_id,
            )
            logger.warning(
                "WATCHLIST_ENTRY FINAL_DECISION evaluation_id=%s "
                "symbol=UNKNOWN plan_id=None watchlist_id=None trade_id=None "
                "validations=%s final_status=SKIPPED reason=%s "
                "execution_attempted=False quote_request_attempted=False",
                evaluation_id,
                result["validations"],
                result["reason"],
            )
            logger.warning(
                "WATCHLIST_ENTRY PIPELINE_STOP evaluation_id=%s "
                "symbol=UNKNOWN stopped_at=INITIALIZATION condition=%s "
                "subsequent_stages_not_run=%s final_status=SKIPPED",
                evaluation_id,
                result["reason"],
                list(pipeline_stages[1:]),
            )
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
            "trade_lookup_attempted": bool(symbol),
            "trade_linked": False,
            "quote_request_attempted": False,
            "quote_retrieval_status": "NOT_ATTEMPTED",
            "execution_attempted": False,
            "unexpected_exception": False,
        }

        def finish(status, reason):
            result["status"] = status
            result["reason"] = reason
            result["execution_attempted"] = execution_attempted

            try:
                stage_index = pipeline_stages.index(stage)
            except ValueError:
                stage_index = 0
            skipped_stages = (
                []
                if status == "EXECUTED"
                else list(pipeline_stages[stage_index + 1:])
            )
            if status != "EXECUTED" and stage != "FINAL":
                result["early_exit_stage"] = stage
                result["early_exit"] = True
            else:
                result["early_exit_stage"] = None
                result["early_exit"] = False

            for key, validation in result["validations"].items():
                if (
                    validation["status"] == "NOT_CHECKED"
                    and not validation["reason"]
                ):
                    validation["reason"] = (
                        f"Not checked; processing stopped at {stage}: "
                        f"{reason}"
                    )

            for key in self.VALIDATION_KEYS:
                validation = result["validations"].get(key) or {}
                status_text = validation.get("status", "NOT_CHECKED")
                log_method = (
                    logger.warning if status_text == "FAILED" else logger.info
                )
                log_method(
                    "WATCHLIST_ENTRY VALIDATION evaluation_id=%s symbol=%s "
                    "plan_id=%s trade_id=%s validation=%s status=%s "
                    "reason=%s",
                    evaluation_id,
                    result.get("symbol"),
                    result.get("plan_id"),
                    result.get("trade_id"),
                    key,
                    status_text,
                    validation.get("reason"),
                )

            log_method = (
                logger.error
                if result.get("unexpected_exception")
                or status == "EXECUTION_FAILED"
                else logger.warning
                if status in {
                    "WAITING",
                    "SKIPPED",
                    "ALREADY_ACTIVE",
                    "PENDING_RECONCILIATION",
                    "PROCESSING_ERROR",
                }
                else logger.info
            )
            log_method(
                "WATCHLIST_ENTRY FINAL_DECISION evaluation_id=%s symbol=%s "
                "plan_id=%s watchlist_id=%s trade_id=%s validations=%s "
                "final_status=%s reason=%s execution_attempted=%s "
                "quote_request_attempted=%s",
                evaluation_id,
                result.get("symbol"),
                result.get("plan_id"),
                result.get("watchlist_id"),
                result.get("trade_id"),
                result.get("validations"),
                status,
                reason,
                execution_attempted,
                result.get("quote_request_attempted"),
            )
            logger.info(
                "WATCHLIST_ENTRY PIPELINE_STOP evaluation_id=%s symbol=%s "
                "stopped_at=%s condition=%s subsequent_stages_not_run=%s "
                "final_status=%s",
                evaluation_id,
                result.get("symbol"),
                "FINAL" if status == "EXECUTED" else stage,
                reason,
                skipped_stages,
                status,
            )
            self._log_stock_result(result)
            return result

        if not symbol:
            logger.warning(
                "WATCHLIST_ENTRY PROCESS_START evaluation_id=%s "
                "requested_symbol=%s watchlist_id=%s trade_id=None "
                "plan_id=None plan_status=None",
                evaluation_id,
                symbol or None,
                item.get("id"),
            )
            return finish("SKIPPED", "Watchlist record has no symbol.")

        stage = "WATCHLIST_TRADE_LOOKUP"
        trade = trade_map.get(symbol)
        result["trade_linked"] = isinstance(trade, dict)
        logger.info(
            "WATCHLIST_ENTRY PROCESS_START evaluation_id=%s "
            "requested_symbol=%s watchlist_id=%s trade_id=%s plan_id=%s "
            "plan_status=%s",
            evaluation_id,
            symbol,
            item.get("id"),
            trade.get("id") if isinstance(trade, dict) else None,
            trade.get("swing_plan_id") if isinstance(trade, dict) else None,
            trade.get("plan_status") if isinstance(trade, dict) else None,
        )
        logger.info(
            "WATCHLIST_ENTRY TRADE_LOOKUP evaluation_id=%s "
            "lookup_method=trade_repo.fetch_active_trades+symbol_map "
            "lookup_symbol=%s matching_watchlist_record=%s "
            "watchlist_status=%s matching_trade_records=%s trade_id=%s "
            "trade_status=%s linked=%s",
            evaluation_id,
            symbol,
            True,
            item.get("status"),
            1 if isinstance(trade, dict) else 0,
            trade.get("id") if isinstance(trade, dict) else None,
            trade.get("status") if isinstance(trade, dict) else None,
            isinstance(trade, dict),
        )
        if not trade:
            logger.warning(
                "WATCHLIST_ENTRY TRADE_NOT_LINKED evaluation_id=%s "
                "symbol=%s watchlist_id=%s lookup_result=no matching active "
                "trade returned by fetch_active_trades "
                "reason=No trade is linked to this Watchlist symbol.",
                evaluation_id,
                symbol,
                item.get("id"),
            )
            plan = self.swing_plan_repo.fetch_latest_entry_plan_by_symbol(
                symbol
            )
            plan = self._as_dict(plan)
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
            if isinstance(plan, dict):
                plan_entry = self._positive_number(plan.get("entry"))
                result["plan_id"] = plan.get("id")
                result["plan_status"] = str(
                    plan.get("status") or ""
                ).strip().upper()
                if plan_entry is not None:
                    result.update({
                        "plan_entry": plan_entry,
                        "planned_entry": plan_entry,
                        "entry_range": {
                            "minimum": plan_entry,
                            "maximum": (
                                plan_entry + self.ENTRY_TOLERANCE
                            ),
                        },
                        "allowed_tolerance": self.ENTRY_TOLERANCE,
                    })
            logger.info(
                "WATCHLIST_ENTRY DISPLAY_PLAN_LOOKUP evaluation_id=%s "
                "method=swing_plan_repo.fetch_latest_entry_plan_by_symbol "
                "symbol=%s matches=%s plan_id=%s plan_status=%s",
                evaluation_id,
                symbol,
                1 if isinstance(plan, dict) else 0,
                result.get("plan_id"),
                result.get("plan_status"),
            )
            logger.info(
                "WATCHLIST_ENTRY PROCESS_CONTEXT evaluation_id=%s "
                "symbol=%s watchlist_id=%s trade_id=None plan_id=%s "
                "plan_status=%s",
                evaluation_id,
                symbol,
                item.get("id"),
                result.get("plan_id"),
                result.get("plan_status"),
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

        stage = "PENDING_ORDER_CHECK"
        if trade_status in {"ENTRY_IN_PROGRESS", "OPEN", "PARTIAL", "READY"}:
            try:
                pending_orders = self._get_pending_paper_entry_orders(trade_id)
            except Exception as exc:
                result["unexpected_exception"] = True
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
                stage = "RECONCILIATION"
                try:
                    recovery = self._recover_pending_paper_entry(
                        trade_id,
                        pending_orders,
                    )
                except Exception as exc:
                    result["unexpected_exception"] = True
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

        stage = "PLAN_VALIDATION"
        result["plan_id"] = trade.get("swing_plan_id")
        try:
            plan_validation = validate_trade_plan(
                trade=trade,
                swing_plan_repo=self.swing_plan_repo,
                valid_plan_ids=valid_plan_ids,
                today=datetime.now(self.IST).date(),
            )
        except PlanLookupError as exc:
            result["unexpected_exception"] = True
            self._set_validation(
                result, "plan_exists", "FAILED", None,
                f"Plan lookup failed: {exc}",
            )
            return finish(
                "PROCESSING_ERROR",
                f"Swing plan lookup failed: {exc}",
            )

        result["plan_id"] = plan_validation["plan_id"]
        plan = plan_validation["plan"]
        if isinstance(plan, dict):
            result["plan_status"] = str(
                plan.get("status") or ""
            ).strip().upper()
            plan_entry = self._positive_number(plan.get("entry"))
            if plan_entry is not None:
                result["plan_entry"] = plan_entry
        logger.info(
            "WATCHLIST_ENTRY PROCESS_CONTEXT evaluation_id=%s "
            "symbol=%s watchlist_id=%s trade_id=%s plan_id=%s "
            "plan_status=%s",
            evaluation_id,
            symbol,
            item.get("id"),
            trade_id,
            result.get("plan_id"),
            result.get("plan_status"),
        )

        for key, (status, value, reason) in (
            plan_validation["checks"].items()
        ):
            self._set_validation(result, key, status, value, reason)

        if not plan_validation["eligible"]:
            return finish(
                "SKIPPED",
                plan_validation["reason"],
            )

        stage = "ENTRY_PRICE_VALIDATION"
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

        stage = "QUOTE_RETRIEVAL"
        normalized_quote_symbol = self._normalise_quote_symbol(symbol)
        provider_name = type(self.quote_provider).__name__
        quote_started_at = datetime.now(self.IST).isoformat()
        quote_started = time.perf_counter()
        result["quote_request_attempted"] = True
        logger.info(
            "WATCHLIST_ENTRY SYMBOL_NORMALIZATION evaluation_id=%s "
            "requested_symbol=%s provider_symbol=%s provider=%s",
            evaluation_id,
            symbol,
            normalized_quote_symbol,
            provider_name,
        )
        logger.info(
            "WATCHLIST_ENTRY QUOTE_REQUEST_START evaluation_id=%s "
            "requested_symbol=%s provider=%s request_timestamp=%s "
            "plan_id=%s trade_id=%s method=get_ltp(exchange=NSE,"
            "trading_symbol=requested_symbol)",
            evaluation_id,
            symbol,
            provider_name,
            quote_started_at,
            result.get("plan_id"),
            trade_id,
        )
        try:
            quote = self._get_quote(symbol)
        except Exception as exc:
            result["unexpected_exception"] = True
            logger.exception(
                "WATCHLIST_ENTRY QUOTE_ERROR evaluation_id=%s "
                "requested_symbol=%s plan_id=%s trade_id=%s "
                "exception_type=%s exception_message=%s",
                evaluation_id,
                symbol,
                result.get("plan_id"),
                trade_id,
                type(exc).__name__,
                str(exc),
            )
            quote = {
                "valid": False,
                "retrieved": False,
                "requested_symbol": getattr(
                    exc, "requested_symbol", symbol
                ),
                "returned_symbol": getattr(exc, "response_symbol", None),
                "response_type": None,
                "provider_status": "EXCEPTION",
                "reason": f"Quote retrieval failed: {exc}",
            }
        duration_ms = (time.perf_counter() - quote_started) * 1000
        result["quote_retrieval_status"] = (
            "SUCCESS" if quote.get("retrieved") else "FAILED"
        )
        logger.info(
            "WATCHLIST_ENTRY QUOTE_RESPONSE evaluation_id=%s "
            "requested_symbol=%s returned_symbol=%s response_type=%s "
            "ltp=%s provider_response_status=%s retrieval_duration_ms=%.2f "
            "empty_or_invalid=%s retrieved=%s",
            evaluation_id,
            quote.get("requested_symbol", symbol),
            quote.get("returned_symbol"),
            quote.get("response_type"),
            quote.get("ltp"),
            quote.get("provider_status"),
            duration_ms,
            not quote.get("valid"),
            quote.get("retrieved"),
        )
        result["requested_symbol"] = quote.get("requested_symbol", symbol)
        result["returned_quote_symbol"] = quote.get("returned_symbol")
        result["quote_response_type"] = quote.get("response_type")
        result["quote_provider_status"] = quote.get("provider_status")
        result["quote_retrieval_duration_ms"] = duration_ms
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
        stage = "ENTRY_RANGE_VALIDATION"
        in_range = planned_entry <= ltp <= upper_limit
        entry_reason = (
            "LTP is inside the inclusive planned-entry range."
            if in_range
            else (
                "LTP is below the planned entry price."
                if ltp < planned_entry
                else "LTP is above the permitted entry range."
            )
        )
        logger.info(
            "WATCHLIST_ENTRY ENTRY_PRICE_VALIDATION evaluation_id=%s "
            "symbol=%s plan_id=%s trade_id=%s planned_entry=%s ltp=%s "
            "tolerance=%s lower_boundary=%s upper_boundary=%s "
            "inside_entry_range=%s reason=%s",
            evaluation_id,
            symbol,
            result.get("plan_id"),
            trade_id,
            planned_entry,
            ltp,
            self.ENTRY_TOLERANCE,
            planned_entry,
            upper_limit,
            in_range,
            entry_reason,
        )
        self._set_validation(
            result,
            "entry_range_match",
            "PASSED" if in_range else "FAILED",
            in_range,
            entry_reason,
        )
        if not in_range:
            return finish("WAITING", entry_reason)

        stage = "EXECUTION"
        execution_attempted = True
        try:
            execution = self.entry_executor.execute(
                trade_id,
                paper_fill_price=ltp,
                paper_only=True,
            )
        except Exception as exc:
            result["unexpected_exception"] = True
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
        stage = "RECONCILIATION"
        try:
            reconciliation = self._reconcile_entry(
                trade_id=trade_id,
                order_id=order_id,
                fallback_fill_price=ltp,
            )
        except Exception as exc:
            result["unexpected_exception"] = True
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
            evaluation_id = uuid.uuid4().hex
            logger.info(
                "WATCHLIST_ENTRY EVALUATION_START evaluation_id=%s "
                "watchlist_lookup_method=watchlist_repo.fetch_all",
                evaluation_id,
            )
            watchlist = self.watchlist_repo.fetch_all()
            logger.info(
                "WATCHLIST_ENTRY WATCHLIST_LOOKUP evaluation_id=%s "
                "method=watchlist_repo.fetch_all returned_records=%s",
                evaluation_id,
                len(watchlist),
            )

            watchlist = [
                self._as_dict(item)
                for item in watchlist
            ]

            terminal_statuses = {"ARCHIVED", "REJECTED", "EXPIRED"}
            archived_count = sum(
                1 for item in watchlist
                if (
                    isinstance(item, dict)
                    and str(item.get("status") or "").strip().upper()
                    == "ARCHIVED"
                )
            )
            inactive_decision_count = sum(
                1 for item in watchlist
                if (
                    isinstance(item, dict)
                    and str(item.get("status") or "").strip().upper()
                    in {"REJECTED", "EXPIRED"}
                )
            )
            watchlist = [
                item
                for item in watchlist
                if (
                    not isinstance(item, dict)
                    or str(item.get("status") or "").strip().upper()
                    not in terminal_statuses
                )
            ]

            trade_map = self._get_active_trade_map()
            valid_plan_ids = self._get_valid_plan_ids()
            logger.info(
                "WATCHLIST_ENTRY PLAN_LOOKUP evaluation_id=%s "
                "method=swing_plan_repo.get_valid_approved_plan_ids "
                "returned_plan_ids=%s",
                evaluation_id,
                len(valid_plan_ids),
            )

            results = []

            for item in watchlist:
                try:
                    result = self._evaluate_stock(
                        watchlist_item=item,
                        trade_map=trade_map,
                        valid_plan_ids=valid_plan_ids,
                        evaluation_id=evaluation_id,
                    )
                except Exception as exc:
                    logger.exception(
                        "WATCHLIST_ENTRY unexpected evaluation error "
                        "evaluation_id=%s symbol=%s exception_type=%s "
                        "exception_message=%s",
                        evaluation_id,
                        item.get("symbol") if isinstance(item, dict) else "UNKNOWN",
                        type(exc).__name__,
                        str(exc),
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
                        "trade_lookup_attempted": bool(
                            isinstance(item, dict)
                            and self._normalise_symbol(item.get("symbol"))
                        ),
                        "trade_linked": False,
                        "quote_request_attempted": False,
                        "quote_retrieval_status": "NOT_ATTEMPTED",
                        "execution_attempted": False,
                        "unexpected_exception": True,
                        "early_exit": True,
                        "early_exit_stage": "UNEXPECTED_EXCEPTION",
                    }
                    for validation in result["validations"].values():
                        validation["reason"] = (
                            "Not checked because an unexpected exception "
                            f"stopped processing: {exc}"
                        )
                    logger.error(
                        "WATCHLIST_ENTRY PIPELINE_STOP evaluation_id=%s "
                        "symbol=%s stopped_at=UNEXPECTED_EXCEPTION "
                        "condition=%s subsequent_stages_not_run=%s "
                        "final_status=PROCESSING_ERROR",
                        evaluation_id,
                        result["symbol"],
                        str(exc),
                        [
                            "remaining validations",
                            "quote retrieval",
                            "entry-range validation",
                            "execution",
                            "reconciliation",
                        ],
                    )
                    self._log_stock_result(result)

                results.append(result)

            executed = sum(
                1 for item in results
                if item["status"] == "EXECUTED"
            )

            summary = {
                "total": len(results),
                "total_records": len(results),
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
                "trade_lookup_attempted": sum(
                    1 for item in results
                    if item.get("trade_lookup_attempted")
                ),
                "trade_linked": sum(
                    1 for item in results
                    if item.get("trade_linked")
                ),
                "trade_not_linked": sum(
                    1 for item in results
                    if (
                        item.get("trade_lookup_attempted")
                        and not item.get("trade_linked")
                    )
                ),
                "quote_requests_attempted": sum(
                    1 for item in results
                    if item.get("quote_request_attempted")
                ),
                "quote_retrieval_successful": sum(
                    1 for item in results
                    if (
                        item.get("quote_request_attempted")
                        and item.get("quote_retrieval_status") == "SUCCESS"
                    )
                ),
                "quote_retrieval_failed": sum(
                    1 for item in results
                    if (
                        item.get("quote_request_attempted")
                        and item.get("quote_retrieval_status") == "FAILED"
                    )
                ),
                "quote_validation_passed": sum(
                    1 for item in results
                    if (
                        (item.get("validations") or {})
                        .get("quote_valid", {})
                        .get("status") == "PASSED"
                    )
                ),
                "quote_validation_failed": sum(
                    1 for item in results
                    if (
                        (item.get("validations") or {})
                        .get("quote_valid", {})
                        .get("status") == "FAILED"
                    )
                ),
                "entry_range_matched": sum(
                    1 for item in results
                    if (
                        (item.get("validations") or {})
                        .get("entry_range_match", {})
                        .get("status") == "PASSED"
                    )
                ),
                "entry_range_mismatched": sum(
                    1 for item in results
                    if (
                        (item.get("validations") or {})
                        .get("entry_range_match", {})
                        .get("status") == "FAILED"
                    )
                ),
                "early_exits": sum(
                    1 for item in results
                    if (
                        not item.get("quote_request_attempted")
                        and item.get("status") != "EXECUTED"
                    )
                ),
                "archived_records_excluded": archived_count,
                "inactive_decision_records_excluded": (
                    inactive_decision_count
                ),
            }
            logger.info(
                "WATCHLIST_ENTRY evaluation_summary "
                "total_records=%s fully_evaluated=%s executed=%s "
                "waiting=%s already_active=%s pending_reconciliation=%s "
                "skipped=%s errors=%s trade_lookup_attempted=%s "
                "trade_linked=%s trade_not_linked=%s "
                "quote_requests_attempted=%s quote_retrieval_successful=%s "
                "quote_retrieval_failed=%s quote_validation_passed=%s "
                "quote_validation_failed=%s entry_range_matched=%s "
                "entry_range_mismatched=%s early_exits=%s "
                "archived_records_excluded=%s "
                "inactive_decision_records_excluded=%s",
                summary["total"],
                summary["fully_evaluated"],
                summary["executed"],
                summary["waiting"],
                summary["already_active"],
                summary["pending_reconciliation"],
                summary["skipped"],
                summary["errors"],
                summary["trade_lookup_attempted"],
                summary["trade_linked"],
                summary["trade_not_linked"],
                summary["quote_requests_attempted"],
                summary["quote_retrieval_successful"],
                summary["quote_retrieval_failed"],
                summary["quote_validation_passed"],
                summary["quote_validation_failed"],
                summary["entry_range_matched"],
                summary["entry_range_mismatched"],
                summary["early_exits"],
                summary["archived_records_excluded"],
                summary["inactive_decision_records_excluded"],
            )

            internal_result_fields = (
                "trade_lookup_attempted",
                "trade_linked",
                "quote_request_attempted",
                "execution_attempted",
                "unexpected_exception",
                "early_exit",
                "early_exit_stage",
                "quote_response_type",
                "quote_provider_status",
                "quote_retrieval_duration_ms",
            )
            for item in results:
                for field in internal_result_fields:
                    item.pop(field, None)

            success = (
                summary["errors"] == 0
                and summary["pending_reconciliation"] == 0
            )
            message = (
                "Watchlist entry evaluation completed."
                if success
                else (
                    "Watchlist entry evaluation completed with errors "
                    "or pending reconciliation."
                )
            )
            return {
                "success": success,
                "message": message,
                "evaluated_at": datetime.now(self.IST).isoformat(),
                "summary": summary,
                "results": results,
            }

        finally:
            self._evaluation_lock.release()
