
import math

from config.trading_config import (
    MIN_ENTRY_PRICE,
    SL_BUFFER_PCT,
)
from utils.logger import get_logger


logger = get_logger(__name__)


class SwingEntryPlanner:

    LOOKBACK_CANDLES = 10
    REWARD_RISK_RATIO = 2.0

    def create_plan(self, symbol, candles, indicators):
        candle_count = len(candles) if candles else 0

        logger.info(
            "ENTRY PLANNER | Started | Symbol=%s | Candles=%s",
            symbol,
            candle_count,
        )

        if not candles or candle_count < self.LOOKBACK_CANDLES:
            logger.info(
                "ENTRY PLANNER | Rejected | Symbol=%s | "
                "Reason=Insufficient candles | Required=%s | Actual=%s",
                symbol,
                self.LOOKBACK_CANDLES,
                candle_count,
            )
            return None

        entry = float(indicators["close"])

        if not math.isfinite(entry) or entry < MIN_ENTRY_PRICE:
            logger.info(
                "ENTRY PLANNER | Rejected | Symbol=%s | "
                "Reason=Invalid or below minimum entry price | Entry=%s",
                symbol,
                entry,
            )
            return None

        recent = candles[-self.LOOKBACK_CANDLES:]

        try:
            lows = [
                float(candle["low"])
                for candle in recent
            ]
        except (KeyError, TypeError, ValueError):
            logger.exception(
                "ENTRY PLANNER | Failed reading recent lows | Symbol=%s",
                symbol,
            )
            return None

        if not all(
            math.isfinite(low) and low > 0
            for low in lows
        ):
            logger.info(
                "ENTRY PLANNER | Rejected | Symbol=%s | "
                "Reason=Invalid recent low prices",
                symbol,
            )
            return None

        support = min(lows)
        sl = support * (1 - SL_BUFFER_PCT)

        if not math.isfinite(sl) or sl <= 0 or sl >= entry:
            logger.info(
                "ENTRY PLANNER | Rejected | Symbol=%s | "
                "Reason=Invalid stop loss | Support=%s | SL=%s | Entry=%s",
                symbol,
                support,
                sl,
                entry,
            )
            return None

        risk = entry - sl
        target = entry + (
            risk * self.REWARD_RISK_RATIO
        )

        if not math.isfinite(target) or target <= entry:
            logger.info(
                "ENTRY PLANNER | Rejected | Symbol=%s | "
                "Reason=Invalid target | Target=%s | Entry=%s",
                symbol,
                target,
                entry,
            )
            return None

        result = {
            "symbol": symbol,
            "strategy": "EMA_SWING",
            "direction": "BUY",
            "order_type": "MARKET",
            "trade_type": "SWING",
            "carry_forward": 1,
            "product_type": "CNC",
            "entry": round(entry, 2),
            "sl": round(sl, 2),
            "target1": round(target, 2),
            "rr": self.REWARD_RISK_RATIO,
        }

        logger.info(
            "ENTRY PLANNER | Plan generated | Symbol=%s | "
            "Entry=%.2f | SL=%.2f | Target=%.2f | RR=%.2f",
            symbol,
            result["entry"],
            result["sl"],
            result["target1"],
            result["rr"],
        )

        return result
