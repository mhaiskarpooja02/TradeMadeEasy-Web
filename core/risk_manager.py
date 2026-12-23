
import math

from config.trading_config import (
    SWING_CAPITAL,
    RISK_PERCENT,
    MAX_CAPITAL_UTILIZATION,
)


class RiskManager:
    """Apply per-trade risk, capital and open-position limits."""

    def __init__(self, settings_repo):
        self.settings_repo = settings_repo

    def can_take_trade(
        self,
        trade_repo,
        position_value,
        entry_price,
        candidate_qty=None,
        stop_loss=None,
        exclude_trade_id=None,
        ):
        settings = self.settings_repo.fetch()

        if not settings:
            return False, "Trading settings unavailable", 0

        try:
            entry = float(entry_price)
            capital_value = float(position_value)
            available = float(
                settings.get("available_swing_capital") or 0
            )
            max_swing = float(
                settings.get("max_swing_capital") or 0
            )
            max_per_trade = float(
                settings.get("max_per_trade_capital") or 0
            )
            max_open = int(
                settings.get("max_open_trades") or 0
            )
            utilization = float(MAX_CAPITAL_UTILIZATION)

            values = (
                entry,
                capital_value,
                available,
                max_swing,
                max_per_trade,
                utilization,
            )

            if not all(math.isfinite(value) for value in values):
                return False, "Non-finite financial value", 0

            if entry <= 0 or capital_value <= 0:
                return False, "Invalid entry or position value", 0

            if not 0 < utilization <= 1:
                return False, "Invalid capital utilization setting", 0

            if stop_loss is None:
                return False, "Stop-loss is required for risk validation", 0

            stop = float(stop_loss)

            if not math.isfinite(stop) or stop <= 0 or stop == entry:
                return False, "Invalid stop-loss", 0

            if available <= 0:
                return False, "No available swing capital", 0

            if max_swing <= 0 or max_per_trade <= 0:
                return False, "Invalid capital configuration", 0

            if max_open <= 0:
                return False, "Invalid maximum open trades setting", 0

            # Exclude only the READY trade being replaced.
            open_trades = trade_repo.count_open_trades(
                exclude_trade_id=exclude_trade_id
            )
            used_capital = float(
                trade_repo.sum_open_position_value(
                    exclude_trade_id=exclude_trade_id
                )
            )

            if open_trades >= max_open:
                return False, "Maximum open trades reached", 0

            if not math.isfinite(used_capital) or used_capital < 0:
                return False, "Invalid utilized capital", 0

            utilization_limit = max_swing * utilization
            remaining_swing = utilization_limit - used_capital

            if remaining_swing <= 0:
                return False, "Maximum swing capital utilized", 0

            if candidate_qty is None:
                candidate_qty = int(capital_value / entry)

            candidate_qty = int(candidate_qty)

            if candidate_qty <= 0:
                return False, "Invalid candidate quantity", 0

            risk_percent = float(RISK_PERCENT)
            swing_capital = float(SWING_CAPITAL)

            if (
                not math.isfinite(risk_percent)
                or not math.isfinite(swing_capital)
                or risk_percent <= 0
                or swing_capital <= 0
            ):
                return False, "Invalid risk configuration", 0

            risk_budget = swing_capital * risk_percent / 100
            risk_per_share = abs(entry - stop)

            risk_qty = math.floor(risk_budget / risk_per_share)

            permitted_capital = min(
                available,
                remaining_swing,
                max_per_trade,
            )

            capital_qty = math.floor(permitted_capital / entry)

            allowed_qty = min(
                candidate_qty,
                capital_qty,
                risk_qty,
            )

            # Planned quantities must support four-way exits.
            allowed_qty = (allowed_qty // 4) * 4

            if allowed_qty < 4:
                return (
                    False,
                    "Insufficient quantity after risk and capital limits",
                    0,
                )

            actual_risk = risk_per_share * allowed_qty

            if actual_risk > risk_budget + 0.000001:
                return False, "Per-trade risk budget exceeded", 0

            return True, "OK", allowed_qty

        except (TypeError, ValueError, OverflowError):
            return False, "Invalid risk or capital input", 0
