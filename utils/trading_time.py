
from datetime import date, datetime, time
from zoneinfo import ZoneInfo


MARKET_TIMEZONE = ZoneInfo("Asia/Kolkata")

MARKET_OPEN = time(9, 15)
MARKET_CLOSE = time(15, 30)


def current_market_time() -> datetime:
    """Return the current date and time in Indian market timezone."""
    return datetime.now(MARKET_TIMEZONE)


def _normalize_datetime(value=None) -> datetime:
    """Convert a supplied datetime to Indian market timezone."""
    if value is None:
        return current_market_time()

    if not isinstance(value, datetime):
        raise TypeError("Expected a datetime value.")

    if value.tzinfo is None:
        return value.replace(tzinfo=MARKET_TIMEZONE)

    return value.astimezone(MARKET_TIMEZONE)


def is_trading_day(value=None) -> bool:
    """
    Check whether the date is a weekday.

    Exchange holidays are not included here and must be handled
    separately using the exchange holiday calendar.
    """
    if value is None:
        check_date = current_market_time().date()
    elif isinstance(value, datetime):
        check_date = _normalize_datetime(value).date()
    elif isinstance(value, date):
        check_date = value
    else:
        raise TypeError("Expected a date or datetime value.")

    return check_date.weekday() < 5


def is_market_open(value=None) -> bool:
    """Check whether the Indian equity market is currently open."""
    market_datetime = _normalize_datetime(value)

    if not is_trading_day(market_datetime):
        return False

    return MARKET_OPEN <= market_datetime.time() <= MARKET_CLOSE


def is_within_market_window(
    start: time,
    end: time,
    value=None,
) -> bool:
    """Check whether the current market time falls in a time window."""
    if not isinstance(start, time) or not isinstance(end, time):
        raise TypeError("start and end must be datetime.time values.")

    if start > end:
        raise ValueError("start time cannot be later than end time.")

    market_datetime = _normalize_datetime(value)

    if not is_trading_day(market_datetime):
        return False

    current_time = market_datetime.time()
    return start <= current_time <= end
