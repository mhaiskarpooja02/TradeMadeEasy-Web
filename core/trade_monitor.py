from config import trading_config
from utils.logger import get_logger


logger = get_logger(__name__)


class TradeMonitor:

    def __init__(
        self,
        trade_repo,
        stock_repo,
        market_data_provider,
        trailing_stop_manager=None,
    ):
        self.trade_repo = trade_repo
        self.stock_repo = stock_repo
        self.market_data_provider = market_data_provider
        self.trailing_stop_manager = trailing_stop_manager

    def monitor_open_trades(self):
        trades = self.trade_repo.fetch_open_trades()
        results = []

        for trade in trades:
            try:
                results.append(self.monitor_trade(trade))
            except Exception as exc:
                logger.exception(
                    "Trade monitoring failed for trade ID %s",
                    trade.get("id"),
                )
                results.append({
                    "trade_id": trade.get("id"),
                    "symbol": trade.get("symbol"),
                    "status": "ERROR",
                    "error": str(exc),
                })

        return results

    @staticmethod
    def _target_progress(side, entry, target, ltp):
        distance = abs(target - entry)

        if distance <= 0:
            raise ValueError("Target distance must be positive.")

        movement = (
            ltp - entry if side == "BUY"
            else entry - ltp
        )

        return movement / distance

    @staticmethod
    def _stop_reason(completed_stages):
        return {
            0: "INITIAL_SL_HIT",
            1: "BREAKEVEN_SL_HIT",
            2: "PROFIT_LOCK_SL_HIT",
            3: "TRAILING_SL_HIT",
        }.get(completed_stages, "TRAILING_SL_HIT")

    @staticmethod
    def _stage_reason(stage):
        return {
            1: "PARTIAL_EXIT_25",
            2: "PARTIAL_EXIT_50",
            3: "PARTIAL_EXIT_75",
        }[stage]

    def monitor_trade(self, trade):
        symbol = trade["symbol"]
        side = str(trade["side"]).upper()

        if side not in ("BUY", "SELL"):
            raise ValueError(f"Unsupported trade side: {side}")

        stock = self.stock_repo.get_active_symbol(symbol)

        if not stock:
            raise ValueError(f"Active stock not found: {symbol}")

        market_data = self.market_data_provider.get_ltp(
            "NSE",
            stock["trading_symbol"],
            stock["token"],
        )

        if not isinstance(market_data, dict):
            raise ValueError("Invalid market data response.")

        ltp = float(market_data["ltp"])

        if ltp <= 0:
            raise ValueError("Invalid LTP.")

        entry = float(trade["entry"])
        initial_sl = float(trade["sl"])
        target = float(trade["target"])

        initial_qty = int(
            trade.get("initial_qty") or trade.get("qty") or 0
        )
        remaining_qty = int(
            trade.get("remaining_qty")
            if trade.get("remaining_qty") is not None
            else trade.get("qty") or 0
        )
        booked_qty = int(trade.get("partial_booked_qty") or 0)
        adverse_filled_qty = 0
        fetch_adverse = getattr(self.trade_repo, "fetch_adverse_reduction", None)
        if callable(fetch_adverse):
            adverse_state = fetch_adverse(trade["id"])
            if adverse_state:
                adverse_filled_qty = int(adverse_state.get("filled_qty") or 0)

        if min(entry, initial_sl, target, initial_qty, remaining_qty) <= 0:
            raise ValueError("Invalid trade price or quantity.")

        if booked_qty < 0 or booked_qty > initial_qty:
            raise ValueError("Invalid partial-booked quantity.")

        if (target - entry) * (1 if side == "BUY" else -1) <= 0:
            raise ValueError("Target is on the wrong side of entry.")

        if side == "BUY":
            unrealized_pnl = (ltp - entry) * remaining_qty
            stop_hit = ltp <= float(
                trade.get("trailing_sl") or initial_sl
            )
            target_hit = ltp >= target
        else:
            unrealized_pnl = (entry - ltp) * remaining_qty
            stop_hit = ltp >= float(
                trade.get("trailing_sl") or initial_sl
            )
            target_hit = ltp <= target

        progress = self._target_progress(
            side,
            entry,
            target,
            ltp,
        )

        stop_loss = float(
            trade.get("trailing_sl") or initial_sl
        )

        trailing_result = None

        if self.trailing_stop_manager:
            trailing_result = (
                self.trailing_stop_manager.update_trailing_stop(
                    trade,
                    ltp,
                )
            )

            if trailing_result.get("status") == "UPDATED":
                stop_loss = float(trailing_result["new_sl"])

            elif trailing_result.get("status") == "UNCHANGED":
                stop_loss = float(trailing_result["stop_loss"])

            elif trailing_result.get("stop_loss") is not None:
                stop_loss = float(trailing_result["stop_loss"])

        # Recheck stop against the latest value returned by the
        # trailing manager.
        stop_hit = (
            ltp <= stop_loss if side == "BUY"
            else ltp >= stop_loss
        )

        quarter_plan = (
            initial_qty >= 4 and initial_qty % 4 == 0
        )

        partial_booking = None
        exit_signal = None
        completed_stages = 0

        if quarter_plan:
            quarter_qty = initial_qty // 4

            if booked_qty % quarter_qty != 0:
                raise ValueError(
                    "Partial-booked quantity is inconsistent "
                    "with the four-stage plan."
                )

            completed_stages = booked_qty // quarter_qty

            if remaining_qty != initial_qty - booked_qty - adverse_filled_qty:
                raise ValueError(
                    "Remaining quantity does not match confirmed exits."
                )

        else:
            # Existing positions created before the four-stage plan
            # continue using the previous 1R partial-booking behavior.
            if booked_qty > 0:
                if remaining_qty != initial_qty - booked_qty - adverse_filled_qty:
                    raise ValueError(
                        "Remaining quantity does not match confirmed exits."
                    )

            risk_per_share = abs(entry - initial_sl)
            target_distance = abs(target - entry)

            legacy_partial_progress = (
                risk_per_share / target_distance
                if target_distance > 0
                else 1
            )

        # Full target has priority over partial booking.
        if target_hit:
            exit_signal = (
                "TARGET_HIT_FULL" if quarter_plan else "HARD_EXIT_2R"
            )

        elif stop_hit:
            exit_signal = (
                self._stop_reason(completed_stages)
                if quarter_plan else "STOP_LOSS"
            )

        elif quarter_plan and progress >= 0.50:
            claim_milestone = getattr(
                self.trade_repo, "claim_profit_milestone", None
            )
            claimed = (
                claim_milestone(trade["id"], 50)
                if callable(claim_milestone) else True
            )
            if claimed:
                quantity = remaining_qty // 2
                if quantity > 0:
                    partial_booking = {
                        "action": "PROFIT_BOOKING",
                        "quantity": quantity,
                        "price": ltp,
                        "target_progress": 50.0,
                        "actual_target_progress": round(progress * 100, 2),
                        "stage": 2,
                        "reason": "PROFIT_BOOKING_50",
                    }
                    exit_signal = "PROFIT_BOOKING_50"

        elif (
            not quarter_plan
            and booked_qty == 0
            and progress >= legacy_partial_progress
        ):
            legacy_qty = max(1, remaining_qty // 2)
            legacy_qty = min(legacy_qty, remaining_qty)

            partial_booking = {
                "action": "PARTIAL_BOOK",
                "quantity": legacy_qty,
                "price": ltp,
                "target_progress": round(
                    legacy_partial_progress * 100,
                    2,
                ),
                "actual_target_progress": round(
                    progress * 100,
                    2,
                ),
                "stage": 1,
                "reason": "LEGACY_PARTIAL_BOOK",
            }

            exit_signal = "PARTIAL_BOOK"

        adverse_reduction = None
        if not exit_signal and side == "BUY":
            claim = getattr(self.trade_repo, "claim_adverse_reduction", None)
            if callable(claim):
                adverse_reduction = claim(trade, ltp)
                if adverse_reduction:
                    partial_booking = adverse_reduction
                    exit_signal = "ADVERSE_REDUCTION"

        full_exit_signals = {
            "INITIAL_SL_HIT",
            "BREAKEVEN_SL_HIT",
            "PROFIT_LOCK_SL_HIT",
            "TRAILING_SL_HIT",
            "TARGET_HIT_FULL",
            "HARD_EXIT_2R",
            "STOP_LOSS",
        }

        result = {
            "trade_id": trade["id"],
            "symbol": symbol,
            "side": side,
            "ltp": ltp,
            "entry": entry,
            "target": target,
            "initial_qty": initial_qty,
            "remaining_qty": remaining_qty,
            "partial_booked_qty": booked_qty,
            "unrealized_pnl": round(unrealized_pnl, 2),
            "target_progress": round(progress * 100, 2),
            "stop_loss": stop_loss,
            "completed_profit_stages": completed_stages,
            "partial_booking": partial_booking,
            "adverse_reduction": adverse_reduction,
            "exit_signal": exit_signal,
            "status": (
                "EXIT_REQUIRED"
                if exit_signal in full_exit_signals
                else "ACTION_REQUIRED"
                if partial_booking
                else "MONITORED"
            ),
        }

        if trailing_result:
            result["trailing_stop"] = trailing_result

        logger.info(
            "Trade monitored: %s | LTP: %.2f | Progress: %.2f%% | "
            "Remaining: %s | SL: %.2f | Signal: %s",
            symbol,
            ltp,
            progress * 100,
            remaining_qty,
            stop_loss,
            exit_signal or "NONE",
        )

        return result
