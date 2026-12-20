from config.trading_config import (
    EMA_FAST_PERIOD,
    EMA_MID_PERIOD,
    EMA_LONG_PERIOD,
    MIN_DAILY_CANDLES,
)


class IndicatorCalculator:

    RSI_PERIOD = 14
    ATR_PERIOD = 14
    VOLUME_PERIOD = 20

    @staticmethod
    def _ema(values, period):
        if len(values) < period:
            return None

        multiplier = 2 / (period + 1)
        ema = sum(values[:period]) / period

        for value in values[period:]:
            ema = (
                value * multiplier
                + ema * (1 - multiplier)
            )

        return ema

    def _rsi(self, closes):
        period = self.RSI_PERIOD

        if len(closes) <= period:
            return None

        gains = []
        losses = []

        for index in range(1, len(closes)):
            change = closes[index] - closes[index - 1]
            gains.append(max(change, 0))
            losses.append(max(-change, 0))

        avg_gain = sum(gains[:period]) / period
        avg_loss = sum(losses[:period]) / period

        for index in range(period, len(gains)):
            avg_gain = (
                avg_gain * (period - 1) + gains[index]
            ) / period

            avg_loss = (
                avg_loss * (period - 1) + losses[index]
            ) / period

        if avg_loss == 0:
            return 100.0

        rs = avg_gain / avg_loss
        return 100 - (100 / (1 + rs))

    def _atr(self, candles):
        period = self.ATR_PERIOD

        if len(candles) <= period:
            return None

        true_ranges = []

        for index in range(1, len(candles)):
            high = float(candles[index]["high"])
            low = float(candles[index]["low"])
            previous_close = float(
                candles[index - 1]["close"]
            )

            true_range = max(
                high - low,
                abs(high - previous_close),
                abs(low - previous_close),
            )

            true_ranges.append(true_range)

        if len(true_ranges) < period:
            return None

        atr = sum(true_ranges[:period]) / period

        for true_range in true_ranges[period:]:
            atr = (
                atr * (period - 1) + true_range
            ) / period

        return atr

    def calculate(self, candles):
        if len(candles) < MIN_DAILY_CANDLES:
            raise ValueError(
                f"At least {MIN_DAILY_CANDLES} valid candles required."
            )

        closes = [float(candle["close"]) for candle in candles]
        volumes = [float(candle["volume"]) for candle in candles]

        if any(value <= 0 for value in closes):
            raise ValueError("Invalid closing price.")

        ema20 = self._ema(closes, EMA_FAST_PERIOD)
        ema50 = self._ema(closes, EMA_MID_PERIOD)
        ema200 = self._ema(closes, EMA_LONG_PERIOD)
        rsi = self._rsi(closes)
        atr = self._atr(candles)

        if None in (ema20, ema50, ema200, rsi, atr):
            raise ValueError("Unable to calculate indicators.")

        recent_volumes = volumes[
            -self.VOLUME_PERIOD - 1:-1
        ]

        average_volume = (
            sum(recent_volumes) / len(recent_volumes)
            if recent_volumes else 0
        )

        current_volume = volumes[-1]

        volume_ratio = (
            current_volume / average_volume
            if average_volume > 0 else 0
        )

        close = closes[-1]

        return {
            "close": close,
            "ema20": round(ema20, 2),
            "ema50": round(ema50, 2),
            "ema200": round(ema200, 2),
            "rsi": round(rsi, 2),
            "atr": round(atr, 2),
            "volume_ratio": round(volume_ratio, 2),
            "htf_trend": close > ema200 and ema50 > ema200,
            "location": close >= ema20,
            "rsi_confirmation": 45 <= rsi <= 65,
            "volume_confirmation": volume_ratio >= 1.3,
        }