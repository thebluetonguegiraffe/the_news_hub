"""
Tests for what AskHub does when the translation endpoint refuses.

The endpoint is a free one with a per-IP quota that an ingestion run can
exhaust, so a 429 during a query is a normal event rather than an exceptional
one — and it cannot be provoked on demand without burning the quota. These pin
the two behaviours that a real 429 exposed: that detection is subject to the
same retry path as translation, and that a refusal costs the round trip through
English rather than the answer.
"""

from types import SimpleNamespace

import pytest
import requests

from src.vector_rag import VectorRAG
from src.core.translator import GoogleTranslator, RateLimitError, TranslationError


class TestDetectionSharesTheRetryPath:
    """
    `detect_language` used to issue its own bare request, so a 429 surfaced as
    `TranslationError("Network error: 429 ...")` with no retry and no cooldown,
    and failed the caller outright.
    """

    def test_detection_refuses_fast_while_blocked(self, monkeypatch):
        translator = GoogleTranslator()
        translator._blocked_until = float("inf")
        with pytest.raises(RateLimitError):
            translator.detect_language("que ha pasado en españa?")

    def test_detection_does_not_reach_the_network_while_blocked(self):
        """The cooldown exists so a blocked IP is not asked again on every query."""
        translator = GoogleTranslator()
        translator._blocked_until = float("inf")
        calls = []
        translator.session = SimpleNamespace(get=lambda *a, **k: calls.append(1))
        with pytest.raises(RateLimitError):
            translator.detect_language("hola")
        assert calls == []

    def test_a_429_is_classified_as_a_rate_limit_not_a_network_error(self):
        translator = GoogleTranslator()
        translator.MAX_RETRIES = 1  # don't sit through the backoff in a test

        def refuse(*args, **kwargs):
            response = requests.Response()
            response.status_code = 429
            return response

        translator.session = SimpleNamespace(get=refuse)
        with pytest.raises(RateLimitError):
            translator.detect_language("que ha pasado en españa?")

    def test_empty_text_is_still_rejected_without_a_request(self):
        translator = GoogleTranslator()
        with pytest.raises(TranslationError):
            translator.detect_language("   ")


class FakeTranslator:
    """A translator that fails exactly where a test wants it to."""

    def __init__(self, detect=None, translate=None):
        self._detect = detect
        self._translate = translate
        self.source_lang = None

    def detect_language(self, text):
        if isinstance(self._detect, Exception):
            raise self._detect
        return self._detect

    def translate(self, text, target_lang):
        if isinstance(self._translate, Exception):
            raise self._translate
        return f"{self._translate}:{text}"


class TestAskHubDegrades:
    """
    A throttled endpoint should cost language fidelity, never the answer. These
    call the methods against a stand-in translator: building a real VectorRAG
    would need the vector DB and a model, neither of which this behaviour depends on.
    """

    def test_question_is_queried_as_asked_when_detection_fails(self):
        rag = SimpleNamespace(
            translator=FakeTranslator(detect=RateLimitError("HTTP 429"))
        )
        lang, question = VectorRAG._to_english(rag, "que ha pasado en españa?")
        assert question == "que ha pasado en españa?"
        assert lang == "en", "with no detection there is nothing to translate back to"

    def test_question_is_queried_as_asked_when_translation_fails(self):
        rag = SimpleNamespace(
            translator=FakeTranslator(detect="ca", translate=RateLimitError("HTTP 429"))
        )
        lang, question = VectorRAG._to_english(rag, "que ha passat avui?")
        assert question == "que ha passat avui?"
        assert lang == "ca", "the answer can still be translated back if that recovers"

    def test_an_english_question_costs_no_request_at_all(self):
        rag = SimpleNamespace(
            translator=FakeTranslator(detect="en", translate=AssertionError("not called"))
        )
        assert VectorRAG._to_english(rag, "what happened today?") == (
            "en",
            "what happened today?",
        )

    def test_the_translated_question_is_used_when_everything_works(self):
        rag = SimpleNamespace(translator=FakeTranslator(detect="ca", translate="en"))
        assert VectorRAG._to_english(rag, "hola") == ("ca", "en:hola")

    def test_answer_comes_back_in_english_when_translation_fails(self):
        rag = SimpleNamespace(
            translator=FakeTranslator(translate=RateLimitError("HTTP 429"))
        )
        assert VectorRAG._to_source_language(rag, "Prices rose.", "ca") == "Prices rose."

    def test_answer_is_translated_when_it_can_be(self):
        rag = SimpleNamespace(translator=FakeTranslator(translate="ca"))
        assert VectorRAG._to_source_language(rag, "Prices rose.", "ca") == "ca:Prices rose."

    def test_an_english_answer_is_left_alone(self):
        rag = SimpleNamespace(
            translator=FakeTranslator(translate=AssertionError("not called"))
        )
        assert VectorRAG._to_source_language(rag, "Prices rose.", "en") == "Prices rose."
