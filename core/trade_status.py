
import logging
from enum import Enum, IntEnum

logger = logging.getLogger(__name__)


class PlanStatus(str, Enum):
    PLANNED = "PLANNED"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    TRIGGERED = "TRIGGERED"
    EXPIRED = "EXPIRED"
    HOLD = "HOLD"


class TradeStatus(str, Enum):
    READY = "READY"
    PARTIAL = "PARTIAL"
    OPEN = "OPEN"
    EXITED = "EXITED"
    INVALID = "INVALID"
    SKIPPED = "SKIPPED"
    ENTRY_IN_PROGRESS = "ENTRY_IN_PROGRESS"


class HoldMode(IntEnum):
    OPEN = 0
    PARTIAL = 1
    RUNNER = 2


class ExitReason(str, Enum):
    INITIAL_SL_HIT = "INITIAL_SL_HIT"
    PARTIAL_EXIT_25 = "PARTIAL_EXIT_25"
    BREAKEVEN_SL_HIT = "BREAKEVEN_SL_HIT"
    PARTIAL_EXIT_50 = "PARTIAL_EXIT_50"
    PROFIT_LOCK_SL_HIT = "PROFIT_LOCK_SL_HIT"
    PARTIAL_EXIT_75 = "PARTIAL_EXIT_75"
    TRAILING_SL_HIT = "TRAILING_SL_HIT"
    TARGET_HIT_FULL = "TARGET_HIT_FULL"
    MANUAL_EXIT = "MANUAL_EXIT"


ACTIVE_TRADE_STATUSES = frozenset({
    TradeStatus.READY.value,
    TradeStatus.ENTRY_IN_PROGRESS.value,
    TradeStatus.OPEN.value,
    TradeStatus.PARTIAL.value,
})

REFRESHABLE_PLAN_STATUSES = frozenset({
    PlanStatus.PLANNED.value,
    PlanStatus.HOLD.value,
})

PROTECTED_PLAN_STATUSES = frozenset({
    PlanStatus.APPROVED.value,
    PlanStatus.TRIGGERED.value,
})

TERMINAL_PLAN_STATUSES = frozenset({
    PlanStatus.REJECTED.value,
    PlanStatus.EXPIRED.value,
})


def can_refresh_plan(status: str) -> bool:
    """Check whether an existing plan can be refreshed."""
    return str(status).upper() in REFRESHABLE_PLAN_STATUSES


def is_active_trade(status: str) -> bool:
    """Check whether a trade blocks another entry for its symbol."""
    return str(status).upper() in ACTIVE_TRADE_STATUSES


logger.info("Trade status definitions loaded")
