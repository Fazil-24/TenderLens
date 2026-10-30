"""Provider layer: error classification, circuit breaker, retry, fallback, timeout, building."""

from __future__ import annotations

import time
from typing import Any

import httpx
import openai
import pytest
from google.genai import errors as google_errors
from pydantic import BaseModel
from tests.unit.llm_support import EXPIRY_DATES, make_settings, provider, scripted
from tests.unit.llm_support import LICENCE_NUMBERS as N

from tenderlens.config import Settings
from tenderlens.core.errors import FatalError, ProviderError, TransientError
from tenderlens.llm.fake import ScriptedChatModel
from tenderlens.llm.healthcheck import LicenceCheck
from tenderlens.llm.providers import (
    CallTrace,
    CircuitBreaker,
    ProviderChain,
    build_providers,
    classify_exception,
    estimate_cost,
    retry_after_seconds,
)
from tenderlens.obs.tracing import callbacks

_REQUEST = httpx.Request("POST", "https://provider.invalid/v1/chat")


def _response(status: int) -> httpx.Response:
    return httpx.Response(status, request=_REQUEST)


def _answer(licence_no: str = N[0]) -> str:
    answer = LicenceCheck(
        licence_number=licence_no, expiry_date=EXPIRY_DATES[0], quote=licence_no, page=1
    )
    return answer.model_dump_json()


def _invoke(chain: ProviderChain) -> tuple[Any, CallTrace]:
    trace = CallTrace()
    return chain.invoke([], LicenceCheck, trace), trace


# ------------------------------------------------------------------ classification
@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (httpx.ReadTimeout("slow", request=_REQUEST), TransientError),
        (httpx.ConnectError("down", request=_REQUEST), TransientError),
        (ConnectionResetError("reset"), TransientError),
        (TimeoutError("late"), TransientError),
        (openai.APITimeoutError(request=_REQUEST), TransientError),
        (openai.APIConnectionError(request=_REQUEST), TransientError),
        (openai.RateLimitError("slow down", response=_response(429), body=None), TransientError),
        (openai.InternalServerError("oops", response=_response(502), body=None), TransientError),
        (google_errors.ServerError(503, {"error": {"message": "overloaded"}}), TransientError),
        (
            google_errors.ClientError(429, {"error": {"message": "too many requests"}}),
            TransientError,
        ),
        (openai.AuthenticationError("bad key", response=_response(401), body=None), ProviderError),
        (openai.BadRequestError("bad", response=_response(400), body=None), ProviderError),
        (
            google_errors.ClientError(403, {"error": {"message": "permission denied"}}),
            ProviderError,
        ),
        (
            openai.RateLimitError(
                "You exceeded your current quota", response=_response(429), body=None
            ),
            ProviderError,
        ),
        (
            google_errors.ClientError(
                429, {"error": {"message": "You exceeded your current quota, check billing"}}
            ),
            ProviderError,
        ),
        (RuntimeError("something odd"), ProviderError),
    ],
)
def test_exceptions_are_classified_into_the_taxonomy(exc: Exception, expected: type) -> None:
    assert type(classify_exception(exc)) is expected


def test_taxonomy_errors_pass_through_unchanged() -> None:
    error = TransientError("already classified")
    assert classify_exception(error) is error


# ------------------------------------------------------------------ circuit breaker
class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_breaker_opens_after_n_consecutive_failures_and_recovers_after_cooldown() -> None:
    clock = Clock()
    breaker = CircuitBreaker(failures=3, cooldown_s=60.0, clock=clock)
    assert breaker.state == "closed" and breaker.allow()
    breaker.record_failure()
    breaker.record_failure()
    assert breaker.state == "closed"
    breaker.record_failure()
    assert breaker.state == "open" and not breaker.allow()
    clock.now += 59
    assert not breaker.allow()
    clock.now += 2
    assert breaker.state == "half_open"
    assert breaker.allow()  # one trial call
    assert not breaker.allow()  # others wait for it
    breaker.record_success()
    assert breaker.state == "closed" and breaker.allow()


def test_a_failed_trial_reopens_the_breaker_for_a_full_cooldown() -> None:
    clock = Clock()
    breaker = CircuitBreaker(failures=1, cooldown_s=10.0, clock=clock)
    breaker.record_failure()
    clock.now += 11
    assert breaker.allow()
    breaker.record_failure()
    assert breaker.state == "open"
    clock.now += 5
    assert not breaker.allow()


def test_a_success_resets_the_consecutive_failure_count() -> None:
    breaker = CircuitBreaker(failures=3, cooldown_s=60.0, clock=Clock())
    for _ in range(2):
        breaker.record_failure()
    breaker.record_success()
    breaker.record_failure()
    breaker.record_failure()
    assert breaker.state == "closed"


# ------------------------------------------------------------------ chain: retry
def test_transient_errors_are_retried_with_the_same_provider() -> None:
    timeout = httpx.ReadTimeout("slow", request=_REQUEST)
    primary = provider("gemini", [timeout, timeout, _answer(N[1])])
    result, trace = _invoke(ProviderChain([primary], make_settings()))
    assert result.provider == "gemini" and result.parsed.licence_number == N[1]
    assert len(scripted(primary).calls) == 3
    assert trace.count("attempt_failed") == 2 and trace.count("fallback") == 0
    assert [e["attempt"] for e in trace.events if e["event"] == "attempt_failed"] == [1, 2]


def test_retries_stop_at_the_configured_maximum_then_fall_back() -> None:
    timeout = httpx.ReadTimeout("slow", request=_REQUEST)
    settings = make_settings(retry_max_attempts=2)
    primary = provider("gemini", [timeout], settings=settings)
    backup = provider("openai", [_answer(N[2])], settings=settings)
    result, trace = _invoke(ProviderChain([primary, backup], settings))
    assert len(scripted(primary).calls) == 2  # exactly retry_max_attempts
    assert result.provider == "openai" and result.model_id == "openai-model"
    assert trace.count("fallback") == 1


def test_a_provider_error_is_not_retried_and_falls_back_at_once() -> None:
    key_error = openai.AuthenticationError("bad key", response=_response(401), body=None)
    primary = provider("gemini", [key_error])
    backup = provider("openai", [_answer(N[3])])
    result, trace = _invoke(ProviderChain([primary, backup], make_settings()))
    assert len(scripted(primary).calls) == 1  # no retry for a provider error
    assert result.provider == "openai"
    fallback = next(e for e in trace.events if e["event"] == "fallback")
    assert fallback["to"] == "openai" and fallback["model_id"] == "openai-model"


def test_the_third_provider_serves_when_the_first_two_fail() -> None:
    boom = RuntimeError("down")
    chain = ProviderChain(
        [provider("a", [boom]), provider("b", [boom]), provider("c", [_answer(N[4])])],
        make_settings(),
    )
    result, trace = _invoke(chain)
    assert result.provider == "c" and trace.count("fallback") == 2


def test_when_every_provider_fails_a_provider_error_is_raised() -> None:
    boom = RuntimeError("down")
    chain = ProviderChain([provider("a", [boom]), provider("b", [boom])], make_settings())
    with pytest.raises(ProviderError):
        _invoke(chain)


def test_the_serving_provider_and_token_usage_are_recorded() -> None:
    primary = provider("gemini", [_answer()], model_id="gemini-test-1")
    chain = ProviderChain([primary], make_settings())
    result, _ = _invoke(chain)
    assert (result.provider, result.model_id) == ("gemini", "gemini-test-1")
    assert result.input_tokens >= 1 and result.output_tokens >= 1 and result.latency_s >= 0


def test_an_unparseable_answer_is_returned_not_raised_and_does_not_trip_the_breaker() -> None:
    primary = provider("gemini", ["this is not json"])
    chain = ProviderChain([primary], make_settings(breaker_failures=1))
    for _ in range(3):
        result, _ = _invoke(chain)
        assert result.parsed is None and result.parsing_error
        assert result.raw_text == "this is not json"
    assert primary.breaker.state == "closed"  # the provider answered; the answer was just bad


def test_a_slow_call_times_out_and_counts_as_transient() -> None:
    def slow(messages: Any) -> str:
        time.sleep(0.6)
        return _answer()

    settings = make_settings(llm_timeout_s=0.1, retry_max_attempts=2)
    primary = provider("gemini", [slow], settings=settings)
    backup = provider("openai", [_answer(N[0])], settings=settings)
    started = time.perf_counter()
    result, trace = _invoke(ProviderChain([primary, backup], settings))
    assert result.provider == "openai"
    assert trace.count("attempt_failed") == 2  # both tries timed out
    assert time.perf_counter() - started < 3


# ------------------------------------------------------------------ chain: breaker
def test_an_open_breaker_skips_the_provider_until_the_cooldown_has_passed() -> None:
    clock = Clock()
    settings = make_settings(breaker_failures=2, retry_max_attempts=1)
    boom = RuntimeError("down")
    primary = provider("gemini", [boom, boom, boom, _answer(N[0])], settings=settings, clock=clock)
    backup = provider("openai", [_answer(N[5])], settings=settings, clock=clock)
    chain = ProviderChain([primary, backup], settings)

    for _ in range(2):  # two failures open the breaker; the backup serves both
        result, _ = _invoke(chain)
        assert result.provider == "openai"
    assert primary.breaker.state == "open"

    calls_before = len(scripted(primary).calls)
    result, trace = _invoke(chain)  # skipped without calling the primary at all
    assert result.provider == "openai" and trace.count("breaker_skip") == 1
    assert len(scripted(primary).calls) == calls_before

    clock.now += 61  # half open: one trial call, which fails and re-opens it
    result, _ = _invoke(chain)
    assert len(scripted(primary).calls) == calls_before + 1 and result.provider == "openai"
    assert primary.breaker.state == "open"

    clock.now += 61  # next trial succeeds and closes the breaker
    result, _ = _invoke(chain)
    assert result.provider == "gemini" and primary.breaker.state == "closed"


# ------------------------------------------------------------------ building and misc
def test_offline_mode_uses_a_single_deterministic_provider() -> None:
    providers = build_providers(Settings(offline=True))
    assert [(p.name, p.model_id) for p in providers] == [("offline", "offline")]


def test_online_mode_skips_providers_without_credentials() -> None:
    settings = Settings(offline=False, provider_chain=["gemini", "openai"], google_api_key="k",
                        openai_api_key=None)
    assert [p.name for p in build_providers(settings)] == ["gemini"]
    both = Settings(offline=False, provider_chain=["gemini", "openai"], google_api_key="k",
                    openai_api_key="k")
    assert [(p.name, p.model_id) for p in build_providers(both)] == [
        ("gemini", both.gemini_model),
        ("openai", both.openai_model),
    ]


def test_ollama_needs_no_key_and_unknown_providers_are_rejected() -> None:
    local = Settings(offline=False, provider_chain=["ollama"])
    assert [p.name for p in build_providers(local)] == [
        "ollama"
    ]
    with pytest.raises(FatalError, match="unknown provider"):
        build_providers(Settings(offline=False, provider_chain=["mystery"]))


def test_no_configured_provider_is_a_fatal_misconfiguration() -> None:
    settings = Settings(offline=False, provider_chain=["gemini", "openai"], google_api_key=None,
                        openai_api_key=None)
    with pytest.raises(FatalError, match="no LLM provider"):
        build_providers(settings)


def test_secrets_are_masked_in_settings_output() -> None:
    settings = Settings(google_api_key="very-secret-value")
    assert "very-secret-value" not in repr(settings)
    assert "very-secret-value" not in str(settings.snapshot())


def test_cost_estimate_uses_the_configured_price_table() -> None:
    settings = Settings(model_prices={"m1": (2.0, 10.0)})
    assert estimate_cost(settings, "m1", 1_000_000, 500_000) == pytest.approx(7.0)
    assert estimate_cost(settings, "unknown-model", 1000, 1000) == 0.0


def test_langfuse_is_off_by_default_and_needs_its_package_when_enabled() -> None:
    assert callbacks(Settings(langfuse_enabled=False)) == []
    with pytest.raises(FatalError, match="langfuse"):
        callbacks(Settings(langfuse_enabled=True))


def test_scripted_model_plays_items_and_repeats_the_last(truth: dict[str, Any]) -> None:
    class Echo(BaseModel):
        word: str

    model = ScriptedChatModel(script=['{"word": "a"}', Echo(word="b")])
    runnable = model.with_structured_output(Echo, include_raw=True)
    words = [runnable.invoke([])["parsed"].word for _ in range(3)]
    assert words == ["a", "b", "b"]
    assert len(model.calls) == 3






# ------------------------------------------------------------------ rate limits and pacing
_GEMINI_429 = (
    "You exceeded your current quota, please check your plan and billing details.\n"
    "* Quota exceeded for metric: generate_content_free_tier_requests, limit: {limit}, "
    "model: gemini-2.5-pro, description: Generate content requests per {period} limit exceeded "
    "on Free Tier.\nPlease retry in {wait}."
)


def _gemini_429(limit: int, period: str, wait: str) -> google_errors.ClientError:
    text = _GEMINI_429.format(limit=limit, period=period, wait=wait)
    body = {"error": {"message": text, "status": "RESOURCE_EXHAUSTED"}}
    return google_errors.ClientError(429, body)


def test_an_empty_daily_quota_is_a_provider_error_but_a_per_minute_limit_is_a_wait() -> None:
    empty = classify_exception(_gemini_429(0, "day", "12h25m27.4s"))
    assert type(empty) is ProviderError
    limited = classify_exception(_gemini_429(10, "minute", "23.4s"))
    assert type(limited) is TransientError and limited.context["retry_after"] == pytest.approx(23.4)


@pytest.mark.parametrize(
    ("text", "seconds"),
    [("Please retry in 23.4s.", 23.4), ("retry in 1m30s", 90.0), ("Retry in 12h25m27.4s", 44727.4),
     ("no hint here", None)],
)
def test_retry_after_is_parsed_from_the_provider_message(text: str, seconds: float | None) -> None:
    result = retry_after_seconds(text)
    assert result == pytest.approx(seconds) if seconds is not None else result is None


def test_calls_are_spaced_to_the_configured_rate() -> None:
    settings = make_settings(llm_max_calls_per_minute=600)  # one call every 0.1 s
    chain = ProviderChain([provider("gemini", [_answer()], settings=settings)], settings)
    started = time.perf_counter()
    for _ in range(4):
        _invoke(chain)
    assert time.perf_counter() - started >= 0.3 - 0.02  # three gaps of 0.1 s


def test_a_retry_after_hint_delays_the_next_attempt_for_every_caller() -> None:
    limited = _gemini_429(10, "minute", "0.4s")
    primary = provider("gemini", [limited, _answer()])
    chain = ProviderChain([primary], make_settings())
    started = time.perf_counter()
    result, trace = _invoke(chain)
    assert result.parsed is not None and trace.count("attempt_failed") == 1
    assert time.perf_counter() - started >= 0.38
