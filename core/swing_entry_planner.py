
from config.trading_config import (
    MIN_ENTRY_PRICE,
    SL_BUFFER_PCT,
)


class SwingEntryPlanner:

    LOOKBACK_CANDLES = 10
    REWARD_RISK_RATIO = 2.0

    def create_plan(self, symbol, candles, indicators):
        if not candles:
            return None

        entry = float(indicators["close"])

        if entry < MIN_ENTRY_PRICE:
            return None

        recent = candles[-self.LOOKBACK_CANDLES:]

        support = min(
            float(candle["low"])
            for candle in recent
        )

        sl = support * (1 - SL_BUFFER_PCT)

        if sl <= 0 or sl >= entry:
            return None

        risk = entry - sl
        target = entry + (
            risk * self.REWARD_RISK_RATIO
        )

        return {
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
