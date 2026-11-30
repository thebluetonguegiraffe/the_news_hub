"""
Tests for the parts of the rate limiting that the providers cannot be asked for.

A per-minute throttle can be provoked by calling too fast, but a spent per-day
quota cannot be reproduced on demand without burning the day's quota, and
telling the two apart is the whole point of the module: mistaking a daily quota
for a throttle costs six backoffs per call and still fails every remaining call
of the run. So the classification is pinned here against the error text the
providers actually send.
"""

import pytest

from src.core.chroma_database import batch_by_tokens, estimate_tokens
from src.utils.rate_limit import (
    DailyQuotaExceeded,
    RateLimiter,
    _is_daily_quota,
    _is_rate_limit,
    _retry_after_seconds,
)


# Abridged from a real Gemini free-tier refusal.
GEMINI_DAILY = (
    "Error code: 429 - {'error': {'code': 429, 'message': 'You exceeded your current "
    "quota. * Quota exceeded for metric: generativelanguage.googleapis.com/"
    "generate_content_free_tier_requests, limit: GenerateRequestsPerDayPerProjectPerModel', "
    "'status': 'RESOURCE_EXHAUSTED', 'details': [{'retryDelay': '34s'}]}}"
)
GEMINI_PER_MINUTE = (
    "Error code: 429 - {'error': {'code': 429, 'message': 'Quota exceeded for metric: "
    "generativelanguage.googleapis.com/generate_requests_per_model_per_minute', "
    "'status': 'RESOURCE_EXHAUSTED'}}"
)
VOYAGE_NO_PAYMENT = (
    "You have not yet added your payment method in the billing page and will have "
    "reduced rate limits of 3 RPM and 10K TPM."
)


class TestClassification:
    def test_daily_quota_is_a_rate_limit(self):
        assert _is_rate_limit(Exception(GEMINI_DAILY))

    def test_daily_quota_is_recognised(self):
        assert _is_daily_quota(Exception(GEMINI_DAILY))

    def test_per_minute_throttle_is_not_a_daily_quota(self):
        """The one that must not be misread: a short wait clears this."""
        assert _is_rate_limit(Exception(GEMINI_PER_MINUTE))
        assert not _is_daily_quota(Exception(GEMINI_PER_MINUTE))

    def test_embedding_throttle_is_not_a_daily_quota(self):
        assert _is_rate_limit(Exception(VOYAGE_NO_PAYMENT))
        assert not _is_daily_quota(Exception(VOYAGE_NO_PAYMENT))

    def test_other_failures_are_not_rate_limits(self):
        assert not _is_rate_limit(Exception("401 invalid api key"))
        assert not _is_rate_limit(Exception("contents is not specified"))

    def test_retry_delay_is_read_from_the_body(self):
        assert _retry_after_seconds(Exception(GEMINI_DAILY)) == 34.0

    def test_no_retry_delay_reported(self):
        assert _retry_after_seconds(Exception(GEMINI_PER_MINUTE)) is None


class TestRateLimiterBehaviour:
    def test_daily_quota_raises_at_once_without_retrying(self):
        attempts = []

        def operation():
            attempts.append(1)
            raise RuntimeError(GEMINI_DAILY)

        limiter = RateLimiter(name="test", requests_per_minute=None)
        with pytest.raises(DailyQuotaExceeded):
            limiter.call(operation, description="label")
        assert len(attempts) == 1, "a spent daily quota must not be retried"

    def test_a_failure_that_is_not_a_rate_limit_surfaces_immediately(self):
        attempts = []

        def operation():
            attempts.append(1)
            raise RuntimeError("401 invalid api key")

        limiter = RateLimiter(name="test", requests_per_minute=None)
        with pytest.raises(RuntimeError, match="invalid api key"):
            limiter.call(operation, description="label")
        assert len(attempts) == 1

    def test_a_successful_call_returns_its_value(self):
        limiter = RateLimiter(name="test", requests_per_minute=None)
        assert limiter.call(lambda: "label", description="label") == "label"

    def test_token_cost_sets_the_wait_for_the_next_call(self):
        """Spending a tenth of the minute's tokens buys a tenth of a minute's wait."""
        limiter = RateLimiter(name="test", requests_per_minute=None, tokens_per_minute=10_000)
        limiter.call(lambda: None, tokens=1_000)
        assert limiter._interval == pytest.approx(6.0)

    def test_request_pacing_applies_when_tokens_are_cheap(self):
        limiter = RateLimiter(name="test", requests_per_minute=3, tokens_per_minute=10_000)
        limiter.call(lambda: None, tokens=10)
        assert limiter._interval == pytest.approx(20.0)


class TestTokenBatching:
    def test_a_batch_stays_under_the_allowance(self):
        texts = ["x" * 350] * 10  # ~100 estimated tokens each
        batches = batch_by_tokens(texts, max_tokens=250)
        assert all(
            sum(estimate_tokens(text) for text in batch) <= 250 for batch in batches
        )

    def test_every_text_is_kept_exactly_once(self):
        texts = [f"article {index}" for index in range(25)]
        batches = batch_by_tokens(texts, max_tokens=5)
        assert [text for batch in batches for text in batch] == texts

    def test_a_text_over_the_allowance_still_goes_out(self):
        """Truncation by the provider beats dropping the document."""
        batches = batch_by_tokens(["x" * 100_000], max_tokens=100)
        assert batches == [["x" * 100_000]]

    def test_no_batches_for_no_texts(self):
        assert batch_by_tokens([], max_tokens=100) == []
