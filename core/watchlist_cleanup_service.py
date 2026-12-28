import logging
import math
from datetime import date


logger = logging.getLogger(__name__)


class WatchlistCleanupService:
    TERMINAL_ORDER_STATUSES = {
        "CANCELLED",
        "CANCELED",
        "REJECTED",
        "FAILED",
    }
    FILLED_ORDER_STATUSES = {"FILLED", "COMPLETE", "COMPLETED"}
    ACTIVE_TRADE_STATUSES = {
        "ENTRY_IN_PROGRESS",
        "OPEN",
        "PARTIAL",
    }

    def __init__(
        self,
        watchlist_repo,
        swing_plan_repo,
        trade_repo,
        order_repo,
        stock_repo,
        quote_provider,
        *,
        today=None,
    ):
        self.watchlist_repo = watchlist_repo
        self.swing_plan_repo = swing_plan_repo
        self.trade_repo = trade_repo
        self.order_repo = order_repo
        self.stock_repo = stock_repo
        self.quote_provider = quote_provider
        self.today = today or date.today()

    @staticmethod
    def _parse_date(value):
        if not value:
            return None
        try:
            return date.fromisoformat(str(value)[:10])
        except (TypeError, ValueError):
            return None

    @classmethod
    def _age(cls, value, today):
        parsed = cls._parse_date(value)
        return (today - parsed).days if parsed else None

    @staticmethod
    def _normalize_symbol(value):
        symbol = str(value or "").strip().upper()
        for suffix in ("-EQ", "_EQ"):
            if symbol.endswith(suffix):
                return symbol[:-len(suffix)]
        return symbol

    def _quote(self, symbol):
        stock = self.stock_repo.get_active_symbol(symbol)
        if not isinstance(stock, dict):
            return None
        trading_symbol = str(
            stock.get("trading_symbol") or ""
        ).strip().upper()
        if not trading_symbol:
            return None

        quote = self.quote_provider.get_ltp(
            "NSE",
            trading_symbol,
            stock.get("token"),
        )
        if not isinstance(quote, dict):
            return None

        requested = self._normalize_symbol(trading_symbol)
        returned = self._normalize_symbol(
            quote.get("response_symbol") or quote.get("symbol")
        )
        if not requested or returned != requested:
            return None

        try:
            ltp = float(quote.get("ltp"))
        except (TypeError, ValueError, OverflowError):
            return None
        if not math.isfinite(ltp) or ltp <= 0:
            return None
        return ltp

    def _unresolved_orders(self, trades):
        for trade in trades:
            orders = self.order_repo.fetch_by_trade(trade["id"])
            if not isinstance(orders, (list, tuple)):
                return True
            trade_status = str(trade.get("status") or "").strip().upper()
            for order in orders:
                status = str(order.get("status") or "").strip().upper()
                if order.get("recon_error"):
                    return True
                if status in self.TERMINAL_ORDER_STATUSES:
                    leg_type = str(
                        order.get("leg_type") or ""
                    ).strip().upper()
                    if (
                        leg_type == "ENTRY"
                        and trade_status in {"READY", "INVALID"}
                    ):
                        try:
                            filled_qty = int(order.get("filled_qty") or 0)
                        except (TypeError, ValueError, OverflowError):
                            return True
                        if filled_qty > 0:
                            return True
                    continue
                if status in self.FILLED_ORDER_STATUSES:
                    if trade_status in {"READY", "INVALID"}:
                        return True
                    continue
                return True
        return False

    def _candidate(self, watchlist, *, quote=True):
        symbol = str(watchlist.get("symbol") or "").strip().upper()
        status = str(watchlist.get("status") or "").strip().upper()
        if not symbol or status not in {"WATCH", "APPROVED"}:
            return None, "Watchlist record is not eligible for cleanup."

        trades = self.trade_repo.fetch_by_symbol(symbol)
        if not isinstance(trades, (list, tuple)):
            raise RuntimeError(f"Could not verify trades for {symbol}.")
        if any(not isinstance(trade, dict) for trade in trades):
            return None, "Trade lookup returned an unverifiable record."
        normalized_trades = [dict(trade) for trade in trades]
        if any(
            str(trade.get("status") or "").strip().upper()
            in self.ACTIVE_TRADE_STATUSES
            for trade in normalized_trades
        ):
            return None, "An ENTRY_IN_PROGRESS, OPEN, or PARTIAL trade exists."
        if self._unresolved_orders(normalized_trades):
            return None, "A pending or unresolved order exists."

        plan = self.swing_plan_repo.fetch_latest_for_symbol(symbol)
        plan_id = plan.get("id") if isinstance(plan, dict) else None
        ready_trades = [
            trade for trade in normalized_trades
            if str(trade.get("status") or "").strip().upper() == "READY"
        ]
        if status != "APPROVED" and ready_trades:
            return None, "A READY trade is linked to a non-APPROVED record."
        if any(
            str(trade.get("swing_plan_id")) != str(plan_id)
            for trade in ready_trades
        ):
            return None, "A READY trade is not linked to the current plan."

        scan_date = watchlist.get("scanned_on")
        decision_date = watchlist.get("decision_at")
        scan_age = self._age(scan_date, self.today)
        decision_age = self._age(decision_date, self.today)
        reasons = []
        age_values = []
        ltp = None
        plan_status = (
            str(plan.get("status") or "").strip().upper()
            if isinstance(plan, dict) else ""
        )
        approved_plan = plan_status in {"APPROVED", "TRIGGERED"}
        planned_sl = None
        if isinstance(plan, dict):
            try:
                planned_sl = float(plan.get("sl"))
            except (TypeError, ValueError, OverflowError):
                planned_sl = None
            if (
                planned_sl is not None
                and (not math.isfinite(planned_sl) or planned_sl <= 0)
            ):
                planned_sl = None

        if status == "WATCH":
            if scan_age is not None and scan_age > 3:
                reasons.append("WATCH older than 3 days from scan date.")
                age_values.append((scan_age, scan_date))
            if quote and reasons:
                try:
                    ltp = self._quote(symbol)
                except Exception:
                    logger.exception(
                        "Watchlist cleanup quote retrieval failed for %s.",
                        symbol,
                    )
        else:
            if decision_age is not None and decision_age > 10:
                reasons.append(
                    "APPROVED older than 10 days from decision date."
                )
                age_values.append((decision_age, decision_date))

            for trade in ready_trades:
                trade_age = self._age(trade.get("created_on"), self.today)
                if trade_age is not None and trade_age > 10:
                    reasons.append(
                        "READY trade older than 10 days from creation date."
                    )
                    age_values.append((trade_age, trade.get("created_on")))

            if quote:
                try:
                    ltp = self._quote(symbol)
                except Exception:
                    logger.exception(
                        "Watchlist cleanup quote retrieval failed for %s.",
                        symbol,
                    )

            if (
                approved_plan
                and ltp is not None
                and planned_sl is not None
                and ltp < planned_sl
            ):
                reasons.append("Valid NSE LTP is below planned stop loss.")

        if not reasons:
            return None, "Current Watchlist record does not meet cleanup rules."

        age_days, relevant_date = (
            max(age_values, key=lambda value: value[0])
            if age_values else (None, None)
        )
        candidate = {
            "symbol": symbol,
            "status": status,
            "age_days": age_days,
            "scan_date": scan_date,
            "decision_date": decision_date,
            "ready_created_on": (
                max(
                    ready_trades,
                    key=lambda trade: (
                        self._age(trade.get("created_on"), self.today)
                        if self._age(trade.get("created_on"), self.today)
                        is not None else -1
                    ),
                ).get("created_on")
                if ready_trades else None
            ),
            "relevant_date": relevant_date,
            "ltp": ltp,
            "planned_sl": planned_sl,
            "cleanup_reason": " ".join(dict.fromkeys(reasons)),
            "_invalidate_trade_ids": [
                trade["id"] for trade in ready_trades
            ],
            "_snapshot": {
                "status": status,
                "scanned_on": scan_date,
                "decision_at": decision_date,
                "decision_reason": watchlist.get("decision_reason"),
            },
        }
        return candidate, None

    def preview(self):
        candidates = []
        skipped = []
        for watchlist in self.watchlist_repo.fetch_all():
            candidate, reason = self._candidate(watchlist)
            if candidate is not None:
                public_candidate = {
                    key: value
                    for key, value in candidate.items()
                    if not key.startswith("_")
                }
                public_candidate["snapshot"] = candidate["_snapshot"]
                candidates.append(public_candidate)
            elif str(watchlist.get("status") or "").strip().upper() in {
                "WATCH",
                "APPROVED",
            }:
                skipped.append({
                    "symbol": watchlist.get("symbol"),
                    "reason": reason,
                })
        return {
            "success": True,
            "previewed": len(candidates),
            "candidates": candidates,
            "skipped": skipped,
        }

    def confirm(self, preview_candidates):
        if not isinstance(preview_candidates, list):
            raise ValueError("Cleanup candidates must be a list.")

        deleted = 0
        skipped = 0
        errors = 0
        results = []
        seen_symbols = set()

        for submitted in preview_candidates:
            if not isinstance(submitted, dict):
                skipped += 1
                results.append({
                    "status": "SKIPPED",
                    "reason": "Malformed preview candidate.",
                })
                continue
            symbol = str(submitted.get("symbol") or "").strip().upper()
            if not symbol or symbol in seen_symbols:
                skipped += 1
                results.append({
                    "symbol": symbol or None,
                    "status": "SKIPPED",
                    "reason": "Missing or duplicate symbol.",
                })
                continue
            seen_symbols.add(symbol)

            try:
                current = self.watchlist_repo.fetch_by_symbol(symbol)
                if current is None:
                    skipped += 1
                    results.append({
                        "symbol": symbol,
                        "status": "SKIPPED",
                        "reason": "Watchlist record no longer exists.",
                    })
                    continue

                expected = submitted.get("snapshot")
                if not isinstance(expected, dict):
                    skipped += 1
                    results.append({
                        "symbol": symbol,
                        "status": "SKIPPED",
                        "reason": "A valid cleanup preview snapshot is required.",
                    })
                    continue
                current_snapshot = {
                    "status": str(
                        current.get("status") or ""
                    ).strip().upper(),
                    "scanned_on": current.get("scanned_on"),
                    "decision_at": current.get("decision_at"),
                    "decision_reason": current.get("decision_reason"),
                }
                if any(
                    expected.get(key) != current_snapshot.get(key)
                    for key in current_snapshot
                ):
                    skipped += 1
                    results.append({
                        "symbol": symbol,
                        "status": "SKIPPED",
                        "reason": "Watchlist record changed after preview.",
                    })
                    continue

                candidate, reason = self._candidate(current)
                if candidate is None:
                    skipped += 1
                    results.append({
                        "symbol": symbol,
                        "status": "SKIPPED",
                        "reason": reason,
                    })
                    continue

                invalidation_failed = False
                for trade_id in candidate["_invalidate_trade_ids"]:
                    if self.trade_repo.invalidate_trade(
                        trade_id,
                        candidate["cleanup_reason"],
                    ):
                        continue
                    trade = self.trade_repo.fetch_by_id(trade_id)
                    if (
                        isinstance(trade, dict)
                        and str(trade.get("status") or "").strip().upper()
                        == "INVALID"
                    ):
                        continue
                    invalidation_failed = True
                    break

                if invalidation_failed:
                    skipped += 1
                    results.append({
                        "symbol": symbol,
                        "status": "SKIPPED",
                        "reason": (
                            "READY trade changed state and was not "
                            "conditionally invalidated."
                        ),
                    })
                    continue

                latest_trades = self.trade_repo.fetch_by_symbol(symbol)
                if (
                    not isinstance(latest_trades, (list, tuple))
                    or any(
                        not isinstance(trade, dict)
                        for trade in latest_trades
                    )
                    or any(
                        str(trade.get("status") or "").strip().upper()
                        in self.ACTIVE_TRADE_STATUSES | {"READY"}
                        for trade in latest_trades
                    )
                    or self._unresolved_orders(latest_trades)
                ):
                    skipped += 1
                    results.append({
                        "symbol": symbol,
                        "status": "SKIPPED",
                        "reason": (
                            "A trade or order entered an active or "
                            "unresolved state before deletion."
                        ),
                    })
                    continue

                removed = self.watchlist_repo.delete_if_unchanged(
                    symbol=symbol,
                    status=current_snapshot["status"],
                    scanned_on=current_snapshot["scanned_on"],
                    decision_at=current_snapshot["decision_at"],
                    decision_reason=current_snapshot["decision_reason"],
                )
                if not removed:
                    skipped += 1
                    results.append({
                        "symbol": symbol,
                        "status": "SKIPPED",
                        "reason": (
                            "Watchlist record changed before deletion."
                        ),
                    })
                    continue

                deleted += 1
                results.append({
                    "symbol": symbol,
                    "status": "DELETED",
                    "reason": candidate["cleanup_reason"],
                })
            except Exception as exc:
                errors += 1
                logger.exception(
                    "Watchlist cleanup confirmation failed for %s.",
                    symbol,
                )
                results.append({
                    "symbol": symbol,
                    "status": "ERROR",
                    "reason": str(exc),
                })

        return {
            "success": errors == 0,
            "deleted": deleted,
            "skipped": skipped,
            "errors": errors,
            "results": results,
        }
