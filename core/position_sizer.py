import logging
import math

from config.trading_config import MAX_CAPITAL_UTILIZATION

logger = logging.getLogger(__name__)


class PositionSizer:
    """Calculate trade quantity from price slabs and capital limits."""

    QUANTITY_DIVISOR = 4

    PRICE_SLABS = (
        (2000, "qty_gt_2000"),
        (1500, "qty_gt_1500"),
        (1000, "qty_gt_1000"),
        (700, "qty_gt_700"),
        (500, "qty_gt_500"),
        (200, "qty_gt_200"),
        (100, "qty_gt_100"),
    )

    def __init__(self, settings_repo):
        self.settings_repo = settings_repo

    @staticmethod
    def _to_number(value, field_name):
        try:
            number = float(value)
        except (TypeError, ValueError):
            raise ValueError(f"Invalid numeric setting: {field_name}")

        if not math.isfinite(number) or number < 0:
            raise ValueError(f"Invalid setting: {field_name}")

        return number

    @staticmethod
    def _empty_result(entry_price):
        return {
            "qty": 0,
            "initial_qty": 0,
            "entry": entry_price,
            "position_value": 0.0,
        }

    def _fetch_settings(self):
        if hasattr(self.settings_repo, "fetch"):
            return self.settings_repo.fetch()

        if hasattr(self.settings_repo, "get_settings"):
            return self.settings_repo.get_settings()

        raise AttributeError(
            "Settings repository must provide fetch() or get_settings()"
        )

    def calculate(self, entry_price: float) -> dict:
        try:
            entry = float(entry_price)

            if not math.isfinite(entry) or entry <= 0:
                return self._empty_result(entry_price)

            settings = self._fetch_settings()

            if not settings:
                return self._empty_result(entry)

            available = self._to_number(
                settings["available_swing_capital"],
                "available_swing_capital",
            )
            max_swing = self._to_number(
                settings["max_swing_capital"],
                "max_swing_capital",
            )
            max_trade = self._to_number(
                settings["max_per_trade_capital"],
                "max_per_trade_capital",
            )

            if min(available, max_swing, max_trade) <= 0:
                return self._empty_result(entry)

            base_qty = 0

            for minimum_price, setting_name in self.PRICE_SLABS:
                if entry >= minimum_price:
                    base_qty = int(
                        self._to_number(
                            settings[setting_name],
                            setting_name,
                        )
                    )
                    break

            if base_qty <= 0:
                return self._empty_result(entry)

            utilization = float(MAX_CAPITAL_UTILIZATION)

            if not math.isfinite(utilization) or not 0 < utilization <= 1:
                raise ValueError("Invalid MAX_CAPITAL_UTILIZATION")

            capital_limit = min(
                available,
                max_swing * utilization,
                max_trade,
            )

            affordable_qty = min(
                base_qty,
                math.floor(capital_limit / entry),
            )

            # Four equal exit quantities are required.
            final_qty = (
                affordable_qty // self.QUANTITY_DIVISOR
            ) * self.QUANTITY_DIVISOR

            if final_qty < self.QUANTITY_DIVISOR:
                logger.info(
                    "Trade rejected: quantity below four shares at %.2f",
                    entry,
                )
                return self._empty_result(entry)

            position_value = round(final_qty * entry, 2)

            return {
                "qty": final_qty,
                "initial_qty": final_qty,
                "entry": entry,
                "position_value": position_value,
            }

        except Exception:
            logger.exception(
                "Position sizing failed for entry price %s",
                entry_price,
            )
            raise