
from config.trading_config import MIN_SCAN_CONFIDENCE
from core.confidence_scorer import ConfidenceScorer
from core.swing_entry_planner import SwingEntryPlanner


class ScanResultBuilder:

    def __init__(self, confidence_scorer=None, entry_planner=None):
        self.confidence_scorer = (
            confidence_scorer or ConfidenceScorer()
        )
        self.entry_planner = (
            entry_planner or SwingEntryPlanner()
        )

    def build(self, symbol, candles, indicators):
        plan = self.entry_planner.create_plan(
            symbol,
            candles,
            indicators,
        )

        if not plan:
            return None

        confidence = self.confidence_scorer.calculate_confidence(
            htf_trend=indicators["htf_trend"],
            location=indicators["location"],
            rsi=indicators["rsi_confirmation"],
            volume=indicators["volume_confirmation"],
            risk_reward=plan["rr"] >= 1.5,
        )

        if confidence < MIN_SCAN_CONFIDENCE:
            return None

        return {
            **plan,
            "bias": "BULLISH",
            "score": confidence,
            "confidence": confidence,
            "indicators": indicators,
        }
