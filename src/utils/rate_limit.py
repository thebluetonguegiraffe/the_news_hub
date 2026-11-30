"""Retry and pacing helpers for the model APIs this project calls.

Both providers are used on their free tier, and each throttles differently.

The chat provider allows a low number of requests per minute and a hard cap per
day. The per-minute limit clears with a short wait; the per-day quota clears at
midnight Pacific and nothing else clears it. Both arrive as a 429 and have to
be told apart, because retrying a spent daily quota costs six backoffs per call
and still fails, on every remaining call of the run.

The embeddings provider throttles on tokens per minute as well as on requests,
and on an account with no payment method both ceilings are low enough that an
unpaced bulk run fails outright. Its pacer therefore budgets tokens, not just
calls: a request that spends a fifth of the minute's token allowance is
followed by a fifth of a minute of silence, whatever the request limit says.

The two providers get separate limiters. Sharing one, as this module used to
when a single plan served both, meant every embedding call queued behind the
chat pacing, which stretched a bulk re-embed by hours for no reason.
"""

import logging
import random
import re
import time
from typing import Callable, Optional, TypeVar

from config import chat_configuration, embeddings_configuration


logger = logging.getLogger("rate_limit")
logger.setLevel(logging.INFO)

T = TypeVar("T")

# Markers the chat provider puts in a 429 when it is the *daily* quota that is
# spent rather than the per-minute one. Matched against the message with spaces
# and underscores removed, so "requests per day", "RequestsPerDay" and
# "requests_per_day" all land on the same marker.
DAILY_QUOTA_MARKERS = ("perday", "dailylimit", "dailyquota")


class DailyQuotaExceeded(RuntimeError):
    """The provider's per-day quota is spent; nothing clears it before tomorrow."""


def _normalise(error: Exception) -> str:
    return str(error).lower().replace(" ", "").replace("_", "").replace("-", "")


def _is_rate_limit(error: Exception) -> bool:
    """Detect a 429 without importing a specific SDK's exception type."""
    status = getattr(error, "status_code", None) or getattr(error, "http_status", None)
    if status == 429:
        return True
    response = getattr(error, "response", None)
    if response is not None and getattr(response, "status_code", None) == 429:
        return True
    text = str(error).lower()
    return "429" in text or "rate limit" in text or "rate_limited" in text


def _is_daily_quota(error: Exception) -> bool:
    """Tell a spent daily quota apart from a per-minute throttle."""
    normalised = _normalise(error)
    return any(marker in normalised for marker in DAILY_QUOTA_MARKERS)


def _retry_after_seconds(error: Exception) -> Optional[float]:
    """The delay the provider asked for, from the header or the message body."""
    response = getattr(error, "response", None)
    headers = getattr(response, "headers", None) or {}
    try:
        header = headers.get("retry-after")
    except AttributeError:
        header = None
    if header:
        try:
            return float(header)
        except (TypeError, ValueError):
            pass

    # Gemini states it in the error body instead: "retryDelay": "31s".
    match = re.search(r"retrydelay[\"':\s]*(\d+(?:\.\d+)?)s", _normalise(error))
    return float(match.group(1)) if match else None


class RateLimiter:
    """Pace calls within one provider's limits and retry a 429."""

    MAX_ATTEMPTS = 6
    BACKOFF_BASE_SECONDS = 5
    BACKOFF_CAP_SECONDS = 120

    def __init__(
        self,
        name: str,
        requests_per_minute: Optional[int] = None,
        tokens_per_minute: Optional[int] = None,
    ):
        self.name = name
        self.min_interval = 60.0 / requests_per_minute if requests_per_minute else 0.0
        self.tokens_per_minute = tokens_per_minute
        self._last_call_at = 0.0
        self._interval = 0.0

    def _charge(self, tokens: int) -> None:
        """Set how long the call after this one has to wait for its cost."""
        self._interval = self.min_interval
        if self.tokens_per_minute and tokens:
            self._interval = max(self._interval, 60.0 * tokens / self.tokens_per_minute)

    def _wait_for_slot(self) -> None:
        elapsed = time.monotonic() - self._last_call_at
        if elapsed < self._interval:
            time.sleep(self._interval - elapsed)
        self._last_call_at = time.monotonic()

    def call(self, operation: Callable[[], T], description: str = "API call", tokens: int = 0) -> T:
        """
        Run `operation`, pacing it and retrying a rate-limit error.

        `tokens` is the request's estimated token cost, used by a provider that
        meters tokens per minute. Raises `DailyQuotaExceeded` the moment a daily
        quota is the thing that failed, the last error once the attempts are
        exhausted, and anything that is not a rate limit immediately, so genuine
        failures still surface.
        """
        last_error: Exception = RuntimeError(f"{description} never ran")

        for attempt in range(self.MAX_ATTEMPTS):
            try:
                self._wait_for_slot()
                self._charge(tokens)
                return operation()
            except Exception as error:  # noqa: BLE001 - re-raised below
                last_error = error
                if not _is_rate_limit(error):
                    raise
                if _is_daily_quota(error):
                    raise DailyQuotaExceeded(
                        f"{self.name} daily quota spent on {description}: {error}"
                    ) from error
                if attempt == self.MAX_ATTEMPTS - 1:
                    break

                delay = min(self.BACKOFF_BASE_SECONDS * (2**attempt), self.BACKOFF_CAP_SECONDS)
                delay *= random.uniform(0.8, 1.2)
                # A provider that says how long to wait knows better than the
                # backoff curve does.
                asked = _retry_after_seconds(error)
                if asked:
                    delay = min(max(delay, asked), self.BACKOFF_CAP_SECONDS)
                logger.warning(
                    f"{description} rate limited by {self.name} "
                    f"(attempt {attempt + 1}/{self.MAX_ATTEMPTS}); retrying in {delay:.1f}s"
                )
                time.sleep(delay)

        logger.error(f"{description} failed after {self.MAX_ATTEMPTS} attempts: {last_error}")
        raise last_error


chat_limiter = RateLimiter(
    name=chat_configuration["model"],
    requests_per_minute=chat_configuration["requests_per_minute"],
)

embeddings_limiter = RateLimiter(
    name=embeddings_configuration["model"],
    requests_per_minute=embeddings_configuration["requests_per_minute"],
    tokens_per_minute=embeddings_configuration["tokens_per_minute"],
)


def call_with_retry(operation: Callable[[], T], description: str = "LLM call") -> T:
    """Run a chat call through the chat limiter. The embeddings path uses its own."""
    return chat_limiter.call(operation, description=description)
