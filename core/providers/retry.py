"""Transport-level retry hints for evidence JSON calls."""
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
import math
from time import time


@dataclass(frozen=True)
class RetryHint:
    status_code: int | None
    delay: float | None
    retryable: bool


def _seconds(value, now):
    if value is None:
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        try:
            result = parsedate_to_datetime(str(value)).timestamp() - now
        except (TypeError, ValueError, OverflowError):
            return None
    return max(0.0, result) if math.isfinite(result) else None


def retry_hint(exc, now=None):
    now = time() if now is None else now
    status = getattr(exc, "status_code", None)
    status = status if isinstance(status, int) else None
    headers = getattr(getattr(exc, "response", None), "headers", {}) or {}
    try:
        headers = {str(k).lower(): v for k, v in headers.items()}
    except (AttributeError, TypeError, ValueError):
        headers = {}
    retryable = status in (429, 502, 503, 504)
    if str(headers.get("x-should-retry", "")).lower() == "false":
        retryable = False
    delay = _seconds(headers.get("retry-after"), now)
    if delay is None and status == 429:
        try:
            reset = float(headers.get("x-ratelimit-reset", ""))
            if math.isfinite(reset) and reset > 1e12:
                delay = max(0.0, reset / 1000 - now)
        except (TypeError, ValueError):
            pass
    return RetryHint(status, delay, retryable)
