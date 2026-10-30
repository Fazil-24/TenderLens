"""Provider chain (spec §8.2): retry, fallback, per-call timeout and a circuit breaker.

Each provider is wrapped with ``.with_retry()`` (transient errors only) and the providers are
chained with ``.with_fallbacks()`` (provider errors only). Which provider and model actually
served a call is recorded, and every attempt, fallback and breaker skip is written to a trace
that the runner turns into audit events.
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass, field
from typing import Any, TypeVar, cast

import httpx
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.runnables import RunnableLambda
from pydantic import BaseModel

from tenderlens.config import Settings
from tenderlens.core.errors import (
    FatalError,
    ProviderError,
    TenderLensError,
    TransientError,
)
from tenderlens.llm.fake import OfflineChatModel
from tenderlens.obs.logging import get_logger
from tenderlens.obs.tracing import callbacks

log = get_logger("tenderlens.llm")
T = TypeVar("T", bound=BaseModel)

_TRANSIENT_STATUS = {408, 409, 425, 429}
_QUOTA_WORDS = ("insufficient_quota", "exceeded your current quota", "quota exhausted", "limit: 0")
_MAX_AUTO_WAIT_S = 120.0  # a 429 that says "retry in" longer than this is not worth waiting for
_RETRY_IN = re.compile(r"retry in (?:(\d+)h)?(?:(\d+)m)?(?:([\d.]+)s)?", re.IGNORECASE)
_TRANSIENT_NAMES = {
    "APITimeoutError", "APIConnectionError", "RateLimitError", "InternalServerError",
    "ServiceUnavailable", "ServerError", "DeadlineExceeded", "ResourceExhausted",
}


# ----------------------------------------------------------------------------- errors
def _status_code(exc: BaseException) -> int | None:
    for holder in (exc, getattr(exc, "response", None)):
        for attr in ("status_code", "code", "status"):
            value = getattr(holder, attr, None)
            if isinstance(value, int) and 100 <= value < 600:
                return value
    return None


def retry_after_seconds(text: str) -> float | None:
    """The wait a provider asks for ("Please retry in 23.4s", "...in 12h25m27s"), if any."""
    match = _RETRY_IN.search(text)
    if match is None or not any(match.groups()):
        return None
    hours, minutes, seconds = (float(g) if g else 0.0 for g in match.groups())
    return hours * 3600 + minutes * 60 + seconds


def classify_exception(exc: BaseException) -> TenderLensError:
    """Map a provider/SDK exception onto the error taxonomy (spec §8.1).

    Transient (timeouts, rate limits, 5xx, connection resets) is retried. Anything else, such as
    an invalid key, an exhausted quota, a rejected request or an unknown failure, is a provider
    error: stop retrying this provider and fall back to the next one. A 429 that asks for a
    short wait is a rate limit (transient, and the wait is honoured); one that asks for hours, or
    says the limit is 0, is an exhausted quota.
    """
    if isinstance(exc, TenderLensError):
        return exc
    full = str(exc)[:4000]
    message = full[:300]
    if isinstance(exc, TimeoutError | FutureTimeout | httpx.TimeoutException):
        return TransientError(f"timeout: {message}")
    if isinstance(exc, httpx.NetworkError | httpx.RemoteProtocolError | ConnectionError):
        return TransientError(f"connection error: {message}")
    status = _status_code(exc)
    lowered = full.lower()
    hint = retry_after_seconds(full)
    if hint is not None and hint <= _MAX_AUTO_WAIT_S and (
        status == 429 or "resource_exhausted" in lowered
    ):
        return TransientError(f"rate limited, retry in {hint:.0f}s: {message}", retry_after=hint)
    if any(word in lowered for word in _QUOTA_WORDS):
        return ProviderError(f"quota exhausted: {message}")
    if status is not None:
        if status in _TRANSIENT_STATUS or 500 <= status < 600:
            return TransientError(f"HTTP {status}: {message}")
        return ProviderError(f"HTTP {status}: {message}")
    if type(exc).__name__ in _TRANSIENT_NAMES:
        return TransientError(f"{type(exc).__name__}: {message}")
    return ProviderError(f"{type(exc).__name__}: {message}")


# ----------------------------------------------------------------------------- breaker
class CircuitBreaker:
    """Skip a provider for a cool-down after N consecutive failures; then allow one trial."""

    def __init__(
        self, failures: int, cooldown_s: float, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._threshold = failures
        self._cooldown = cooldown_s
        self._clock = clock
        self._lock = threading.Lock()
        self._consecutive = 0
        self._opened_at: float | None = None
        self._trial_out = False

    @property
    def state(self) -> str:
        with self._lock:
            if self._opened_at is None:
                return "closed"
            if self._clock() - self._opened_at >= self._cooldown:
                return "half_open"
            return "open"

    def allow(self) -> bool:
        with self._lock:
            if self._opened_at is None:
                return True
            if self._clock() - self._opened_at < self._cooldown:
                return False
            if self._trial_out:  # one trial call at a time while half open
                return False
            self._trial_out = True
            return True

    def record_success(self) -> None:
        with self._lock:
            self._consecutive = 0
            self._opened_at = None
            self._trial_out = False

    def record_failure(self) -> None:
        with self._lock:
            self._trial_out = False
            self._consecutive += 1
            if self._opened_at is not None or self._consecutive >= self._threshold:
                self._opened_at = self._clock()


# ----------------------------------------------------------------------------- results
@dataclass
class CallTrace:
    """Everything that happened while serving one call (attempts, fallbacks, breaker skips)."""

    events: list[dict[str, Any]] = field(default_factory=list)

    def add(self, kind: str, **data: Any) -> None:
        self.events.append({"event": kind, **data})

    def count(self, kind: str) -> int:
        return sum(1 for e in self.events if e["event"] == kind)


@dataclass(frozen=True)
class ProviderResult:
    parsed: BaseModel | None
    parsing_error: str | None
    raw_text: str
    provider: str
    model_id: str
    input_tokens: int
    output_tokens: int
    latency_s: float


@dataclass
class Provider:
    name: str
    model_id: str
    model: BaseChatModel
    breaker: CircuitBreaker


# ----------------------------------------------------------------------------- building
def _build_model(
    name: str, settings: Settings, model: str | None = None
) -> tuple[BaseChatModel, str] | None:
    """The chat model for one provider name, or ``None`` if it has no credentials.

    ``model`` overrides the configured model of that provider (see ``build_providers``).
    """
    if name == "gemini":
        if settings.google_api_key is None:
            return None
        from langchain_google_genai import ChatGoogleGenerativeAI

        model_id = model or settings.gemini_model
        return (
            ChatGoogleGenerativeAI(
                model=model_id,
                google_api_key=settings.google_api_key,
                temperature=settings.llm_temperature,
                max_output_tokens=settings.llm_max_output_tokens,
                timeout=settings.llm_timeout_s,
                max_retries=0,  # retries are ours, so they are counted and audited
            ),
            model_id,
        )
    if name == "openai":
        if settings.openai_api_key is None:
            return None
        from langchain_openai import ChatOpenAI

        model_id = model or settings.openai_model
        return (
            ChatOpenAI(
                model=model_id,
                api_key=settings.openai_api_key,
                base_url=settings.openai_base_url,
                temperature=settings.llm_temperature,
                max_completion_tokens=settings.llm_max_output_tokens,
                timeout=settings.llm_timeout_s,
                max_retries=0,
            ),
            model_id,
        )
    if name == "ollama":
        from langchain_ollama import ChatOllama

        model_id = model or settings.ollama_model
        return (
            ChatOllama(
                model=model_id,
                base_url=settings.ollama_base_url,
                temperature=settings.llm_temperature,
                num_predict=settings.llm_max_output_tokens,
                client_kwargs={"timeout": settings.llm_timeout_s},
            ),
            model_id,
        )
    raise FatalError(f"unknown provider '{name}' (expected gemini, openai or ollama)")


def build_providers(settings: Settings) -> list[Provider]:
    """Providers in configured order. Offline mode is a single deterministic fake.

    An entry of the chain is ``provider`` or ``provider:model``. The second form puts another
    model of the same provider next in line, which is how a model whose quota is used up falls
    back to a sibling (for example ``["gemini", "gemini:gemini-2.5-flash-lite"]``).
    """

    def breaker() -> CircuitBreaker:
        return CircuitBreaker(settings.breaker_failures, settings.breaker_cooldown_s)

    if settings.offline:
        return [Provider("offline", "offline", OfflineChatModel(), breaker())]
    providers: list[Provider] = []
    for entry in settings.provider_chain:
        name, _, model = entry.partition(":")
        built = _build_model(name, settings, model or None)
        if built is None:
            log.warning("provider_skipped", provider=entry, reason="no credentials configured")
            continue
        providers.append(Provider(name, built[1], built[0], breaker()))
    if not providers:
        raise FatalError(
            "no LLM provider is configured: set GOOGLE_API_KEY / OPENAI_API_KEY, add 'ollama' "
            "to TENDERLENS_PROVIDER_CHAIN, or run with TENDERLENS_OFFLINE=1"
        )
    return providers


# ----------------------------------------------------------------------------- chain
class ProviderChain:
    """Providers in order: retry transient errors, fall back on provider errors."""

    def __init__(self, providers: Sequence[Provider], settings: Settings) -> None:
        if not providers:
            raise FatalError("a provider chain needs at least one provider")
        self.providers = list(providers)
        self._settings = settings
        self._pace = threading.Lock()
        self._next_slot = 0.0  # earliest start of the next call (client-side rate limit)
        self._cooldown_until = 0.0  # a provider asked us to wait (429 "retry in ...")

    @property
    def primary_model_id(self) -> str:
        return self.providers[0].model_id

    def _wait_turn(self) -> None:
        """Space calls out to ``llm_max_calls_per_minute`` and honour a provider's retry-after."""
        per_minute = self._settings.llm_max_calls_per_minute
        with self._pace:
            now = time.monotonic()
            slot = max(now, self._next_slot, self._cooldown_until)
            self._next_slot = slot + (60.0 / per_minute if per_minute > 0 else 0.0)
        if slot > now:
            time.sleep(slot - now)

    def _note_retry_after(self, error: TenderLensError) -> None:
        hint = error.context.get("retry_after")
        if isinstance(hint, int | float):
            with self._pace:
                self._cooldown_until = max(self._cooldown_until, time.monotonic() + float(hint))

    def _call_once(
        self,
        index: int,
        messages: Sequence[BaseMessage],
        schema: type[T],
        trace: CallTrace,
        attempts: dict[str, int],
    ) -> ProviderResult:
        provider = self.providers[index]
        if not provider.breaker.allow():
            trace.add("breaker_skip", provider=provider.name)
            raise ProviderError(f"circuit open for {provider.name}")
        attempts[provider.name] = attempts.get(provider.name, 0) + 1
        attempt = attempts[provider.name]
        if index > 0 and attempt == 1:
            trace.add("fallback", to=provider.name, model_id=provider.model_id)
        self._wait_turn()
        started = time.perf_counter()
        runnable = provider.model.with_structured_output(schema, include_raw=True)
        pool = ThreadPoolExecutor(max_workers=1)
        try:
            future = pool.submit(
                runnable.invoke, list(messages), config={"callbacks": callbacks(self._settings)}
            )
            out = cast(dict[str, Any], future.result(timeout=self._settings.llm_timeout_s))
        except Exception as exc:
            error = classify_exception(exc)
            self._note_retry_after(error)
            provider.breaker.record_failure()
            trace.add(
                "attempt_failed", provider=provider.name, attempt=attempt,
                error=type(error).__name__, detail=error.message[:200],
            )
            raise error from exc
        finally:
            pool.shutdown(wait=False)
        provider.breaker.record_success()  # an answer that fails validation is still an answer
        raw: AIMessage = out["raw"]
        usage: dict[str, Any] = dict(raw.usage_metadata or {})
        parsing_error = out.get("parsing_error")
        return ProviderResult(
            parsed=out.get("parsed"),
            parsing_error=str(parsing_error)[:500] if parsing_error is not None else None,
            raw_text=raw.text if hasattr(raw, "text") else str(raw.content),
            provider=provider.name,
            model_id=provider.model_id,
            input_tokens=int(usage.get("input_tokens", 0)),
            output_tokens=int(usage.get("output_tokens", 0)),
            latency_s=time.perf_counter() - started,
        )

    def invoke(
        self, messages: Sequence[BaseMessage], schema: type[T], trace: CallTrace
    ) -> ProviderResult:
        """Serve one structured call. Raises ``ProviderError`` only if every provider failed."""
        attempts: dict[str, int] = {}
        s = self._settings

        def provider_runnable(index: int) -> RunnableLambda[Any, ProviderResult]:
            attempt_once: RunnableLambda[Any, ProviderResult] = RunnableLambda(
                lambda msgs: self._call_once(index, msgs, schema, trace, attempts)
            )
            retrying = attempt_once.with_retry(
                retry_if_exception_type=(TransientError,),
                wait_exponential_jitter=True,
                stop_after_attempt=max(1, s.retry_max_attempts),
                exponential_jitter_params={
                    "initial": s.retry_initial_wait_s,
                    "max": s.retry_max_wait_s,
                    "jitter": s.retry_initial_wait_s,
                },
            )

            def exhausted(msgs: Any) -> ProviderResult:
                try:
                    result: ProviderResult = retrying.invoke(msgs)
                except TransientError as exc:  # retries used up: this provider is down
                    name = self.providers[index].name
                    raise ProviderError(f"{name} unavailable after retries: {exc.message}") from exc
                return result

            return RunnableLambda(exhausted)

        chain = provider_runnable(0).with_fallbacks(
            [provider_runnable(i) for i in range(1, len(self.providers))],
            exceptions_to_handle=(ProviderError,),
        )
        result: ProviderResult = chain.invoke(list(messages))
        return result


def estimate_cost(
    settings: Settings, model_id: str, input_tokens: int, output_tokens: int
) -> float:
    """USD estimate from the configured price table; 0.0 when the model has no price entry."""
    price = settings.model_prices.get(model_id)
    if price is None:
        return 0.0
    return (input_tokens * price[0] + output_tokens * price[1]) / 1_000_000
