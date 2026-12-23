
from config.trading_config import MIN_SCAN_CONFIDENCE
from core.confidence_scorer import ConfidenceScorer
from core.swing_entry_planner import SwingEntryPlanner
from utils.logger import get_logger


logger = get_logger(__name__)


class ScanResultBuilder:

    def __init__(self, confidence_scorer=None, entry_planner=None):
        self.confidence_scorer = (
            confidence_scorer or ConfidenceScorer()
        )
        self.entry_planner = (
            entry_planner or SwingEntryPlanner()
        )

    def build(self, symbol, candles, indicators):

        logger.info(
            "RESULT BUILDER | Started | Symbol=%s | Candles=%s",
            symbol,
            len(candles) if candles else 0,
        )

        plan = self.entry_planner.create_plan(
            symbol,
            candles,
            indicators,
        )

        if not plan:
            logger.info(
                "RESULT BUILDER | Rejected | Symbol=%s | "
                "Reason=Entry planner returned no plan",
                symbol,
            )
            return None

        confidence = self.confidence_scorer.calculate_confidence(
            htf_trend=indicators["htf_trend"],
            location=indicators["location"],
            rsi=indicators["rsi_confirmation"],
            volume=indicators["volume_confirmation"],
            risk_reward=plan["rr"] >= 1.5,
        )

        logger.info(
            "RESULT BUILDER | Confidence calculated | "
            "Symbol=%s | Confidence=%s | Minimum=%s",
            symbol,
            confidence,
            MIN_SCAN_CONFIDENCE,
        )

        if confidence < MIN_SCAN_CONFIDENCE:
            logger.info(
                "RESULT BUILDER | Rejected | Symbol=%s | "
                "Reason=Confidence below minimum | "
                "Confidence=%s | Minimum=%s",
                symbol,
                confidence,
                MIN_SCAN_CONFIDENCE,
            )
            return None

        result = {
            **plan,
            "bias": "BULLISH",
            "score": confidence,
            "confidence": confidence,
            "indicators": indicators,
        }

        logger.info(
            "RESULT BUILDER | Accepted | Symbol=%s | "
            "Score=%s | Entry=%s | SL=%s | Target=%s",
            symbol,
            confidence,
            result["entry"],
            result["sl"],
            result["target1"],
        )

        return result
