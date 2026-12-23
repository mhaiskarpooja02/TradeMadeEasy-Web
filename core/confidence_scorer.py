
from utils.logger import get_logger


logger = get_logger(__name__)


class ConfidenceScorer:
    """
    Single source of truth for trade confidence scoring.

    Original weights:
        Higher timeframe trend : 2
        Price location         : 2
        RSI confirmation       : 1
        Volume confirmation    : 2
        Risk/reward             : 1

    Original maximum: 8
    Normalized maximum: 10
    """

    MAX_RAW_SCORE = 8
    MAX_CONFIDENCE = 10

    WEIGHTS = {
        "htf_trend": 2,
        "location": 2,
        "rsi": 1,
        "volume": 2,
        "risk_reward": 1,
    }

    def calculate_confidence(
        self,
        htf_trend: bool,
        location: bool,
        rsi: bool,
        volume: bool,
        risk_reward: bool,
    ) -> int:

        conditions = {
            "htf_trend": htf_trend,
            "location": location,
            "rsi": rsi,
            "volume": volume,
            "risk_reward": risk_reward,
        }

        logger.info(
            "CONFIDENCE SCORER | Started | Conditions=%s",
            conditions,
        )

        raw_score = sum(
            self.WEIGHTS[name]
            for name, passed in conditions.items()
            if passed
        )

        confidence = (
            raw_score * self.MAX_CONFIDENCE
            + self.MAX_RAW_SCORE // 2
        ) // self.MAX_RAW_SCORE

        confidence = min(
            self.MAX_CONFIDENCE,
            max(0, confidence),
        )

        logger.info(
            "CONFIDENCE SCORER | Completed | "
            "Raw score=%s/%s | Confidence=%s/%s | "
            "Weights=%s",
            raw_score,
            self.MAX_RAW_SCORE,
            confidence,
            self.MAX_CONFIDENCE,
            self.WEIGHTS,
        )

        return confidence
