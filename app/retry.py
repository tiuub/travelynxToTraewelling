import logging
import math
from datetime import timezone
from email.utils import parsedate_to_datetime
from typing import Optional


MAX_SYNC_FAILURES = 3
MAX_INLINE_RETRY_DELAY = 10
MIN_RATE_LIMIT_DELAY = 60


def retry_after_timestamp(value: Optional[str], now: float, default_delay: float) -> float:
    if value is None:
        return now + default_delay
    try:
        seconds = float(value)
        if math.isfinite(seconds) and seconds >= 0:
            return now + seconds
    except ValueError:
        try:
            parsed = parsedate_to_datetime(value)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return max(now, parsed.timestamp())
        except (ValueError, TypeError, OverflowError):
            pass
    logging.warning("Invalid Retry-After header %r; using backoff", value)
    return now + default_delay
