from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime


def retry_delay(value: str) -> timedelta:
    if value.isascii() and value.isdecimal() and len(value) <= 9:
        return timedelta(seconds=int(value))
    try:
        retry_at = parsedate_to_datetime(value)
    except (TypeError, ValueError, OverflowError):
        return timedelta()
    if retry_at.utcoffset() is None:
        retry_at = retry_at.replace(tzinfo=UTC)
    return max(timedelta(), retry_at - datetime.now(UTC))
