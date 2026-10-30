"""Structured call + validate + repair loop (spec §8.3).

    render prompt -> PII guard -> cache? -> call provider chain -> parse to schema
        -> step validators -> ok: return (and cache)
        -> invalid: re-prompt with the specific errors and the previous output (max 2 repairs)
        -> still invalid: return a NEEDS_REVIEW result carrying every error message

Every attempt is logged and audited (prompt id and version, provider and model that served it,
input and output hashes, latency, tokens, retries, fallbacks, cache hits, validation failures).
A provider outage never raises out of ``run``: the item comes back NEEDS_REVIEW with the reason,
so one failing call cannot silently drop an item or crash a bid.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Generic, Protocol, TypeVar

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from pydantic import BaseModel, ValidationError
from sqlmodel import Session

from tenderlens.config import Settings
from tenderlens.core.errors import PiiLeakError, ProviderError
from tenderlens.llm.cache import ResponseCache, cache_key, sha256_text
from tenderlens.llm.prompting import PromptTemplate
from tenderlens.llm.providers import CallTrace, ProviderChain, estimate_cost
from tenderlens.obs.logging import get_logger, log_context
from tenderlens.obs.metrics import record_metric
from tenderlens.store import audit

log = get_logger("tenderlens.llm")
T = TypeVar("T", bound=BaseModel)
Validator = Callable[[Any], list[str]]  # parsed output -> error messages (empty = valid)
PiiGuard = Callable[[str], Sequence[str]]  # text -> tokens whose original value still appears


class ResultStatus(StrEnum):
    OK = "OK"
    NEEDS_REVIEW = "NEEDS_REVIEW"


class Recorder(Protocol):
    def audit(self, event_type: str, data: dict[str, Any]) -> None: ...
    def metric(self, name: str, value: float, **labels: object) -> None: ...


class NullRecorder:
    def audit(self, event_type: str, data: dict[str, Any]) -> None:
        return None

    def metric(self, name: str, value: float, **labels: object) -> None:
        return None


class SessionRecorder:
    """Writes audit events (hash-chained) and metrics through the caller's DB session.

    A session is not thread-safe and the audit chain must be written one event at a time, so
    every write takes the lock; pass the same lock to everything else that shares the session.
    """

    def __init__(
        self,
        session: Session,
        tender_id: str,
        run_id: str,
        lock: AbstractContextManager[Any] | None = None,
    ) -> None:
        self._session, self._tender_id, self._run_id = session, tender_id, run_id
        self._lock: AbstractContextManager[Any] = lock or nullcontext()

    @property
    def lock(self) -> AbstractContextManager[Any]:
        """Hold this around any other use of the shared session while threads are running."""
        return self._lock

    def audit(self, event_type: str, data: dict[str, Any]) -> None:
        payload = {"run_id": self._run_id, **data}
        with self._lock:
            audit.append_event(self._session, self._tender_id, event_type, payload)

    def metric(self, name: str, value: float, **labels: object) -> None:
        with self._lock:
            record_metric(self._session, self._run_id, self._tender_id, name, value, **labels)


@dataclass
class LlmResult(Generic[T]):
    status: ResultStatus
    value: T | None  # the valid answer; on NEEDS_REVIEW the last parsed answer, if any
    errors: list[str] = field(default_factory=list)
    prompt_id: str = ""
    prompt_version: int = 0
    provider: str = ""
    model_id: str = ""
    input_hash: str = ""
    output_hash: str = ""
    cache_hit: bool = False
    calls: int = 0  # model calls made (first try + repairs); 0 on a cache hit
    repairs: int = 0
    retries: int = 0
    fallbacks: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    latency_s: float = 0.0
    cost_usd: float = 0.0

    @property
    def ok(self) -> bool:
        return self.status is ResultStatus.OK


def _hash_messages(messages: Sequence[BaseMessage]) -> str:
    payload = json.dumps(
        [[m.type, str(m.content)] for m in messages], ensure_ascii=False, separators=(",", ":")
    )
    return sha256_text(payload)


def _repair_message(errors: list[str]) -> HumanMessage:
    listed = "\n".join(f"- {e}" for e in errors)
    return HumanMessage(
        content=(
            "Your previous answer was not valid:\n"
            f"{listed}\n"
            "Answer again with a corrected result in the same format. Quote the document "
            "exactly, or say the information is not found. Do not explain."
        )
    )


class LlmRunner:
    def __init__(
        self,
        settings: Settings,
        chain: ProviderChain,
        recorder: Recorder | None = None,
        cache: ResponseCache | None = None,
        pii_guard: PiiGuard | None = None,
        tender_id: str = "",
        run_id: str = "",
    ) -> None:
        self._settings = settings
        self._chain = chain
        self._recorder: Recorder = recorder or NullRecorder()
        # Offline answers come from rules that change with the code, so they are never cached.
        self._cache = cache if settings.cache_enabled and not settings.offline else None
        self._pii_guard = pii_guard
        self._tender_id, self._run_id = tender_id, run_id

    # ------------------------------------------------------------------ guards
    def _check_pii(self, messages: Sequence[BaseMessage], step: str) -> None:
        if self._pii_guard is None:
            return
        leaked = list(self._pii_guard("\n".join(str(m.content) for m in messages)))
        if leaked:
            self._recorder.audit("pii_leak_blocked", {"step": step, "tokens": sorted(leaked)})
            raise PiiLeakError(
                f"{len(leaked)} PII value(s) still present in a prompt for step '{step}'; "
                "nothing was sent",
                tokens=sorted(leaked),
            )

    # ------------------------------------------------------------------ main entry
    def run(
        self,
        prompt: PromptTemplate,
        schema: type[T],
        *,
        step: str,
        trusted: Mapping[str, str] | None = None,
        untrusted: Mapping[str, str] | None = None,
        validators: Sequence[Validator] = (),
        bid_id: str | None = None,
        max_repairs: int | None = None,
    ) -> LlmResult[T]:
        messages = prompt.render(trusted, untrusted)
        input_hash = _hash_messages(messages)
        result: LlmResult[T] = LlmResult(
            ResultStatus.NEEDS_REVIEW, None, prompt_id=prompt.id,
            prompt_version=prompt.version, input_hash=input_hash,
        )
        context = {"run_id": self._run_id, "tender_id": self._tender_id, "step": step}
        if bid_id:
            context["bid_id"] = bid_id
        with log_context(**context):
            self._check_pii(messages, step)
            key = cache_key(prompt.id, prompt.version, self._chain.primary_model_id, input_hash)
            repairs = self._settings.repair_max_attempts if max_repairs is None else max_repairs
            outcome = self._from_cache(key, schema, result, step, bid_id) or self._loop(
                prompt, schema, messages, validators, result, key, step, bid_id, repairs
            )
            self._finish(outcome, step)
            return outcome

    def _finish(self, result: LlmResult[T], step: str) -> None:
        """Per-call counters for the run-health panel (spec §10)."""
        labels = {"step": step, "provider": result.provider}
        self._recorder.metric("llm_retries", result.retries, **labels)
        self._recorder.metric("llm_fallbacks", result.fallbacks, **labels)
        self._recorder.metric("llm_repairs", result.repairs, **labels)
        self._recorder.metric("llm_cost_usd", result.cost_usd, **labels)
        self._recorder.metric(
            "llm_needs_review", 0.0 if result.status is ResultStatus.OK else 1.0, **labels
        )

    # ------------------------------------------------------------------ cache
    def _from_cache(
        self, key: str, schema: type[T], result: LlmResult[T], step: str, bid_id: str | None
    ) -> LlmResult[T] | None:
        if self._cache is None:
            return None
        hit = self._cache.get(key)
        if hit is None:
            return None
        try:
            value = schema.model_validate_json(hit.output)
        except ValidationError:
            return None  # the schema changed since it was stored: treat as a miss
        result.status, result.value = ResultStatus.OK, value
        result.cache_hit, result.provider, result.model_id = True, hit.provider, hit.model_id
        result.output_hash = sha256_text(hit.output)
        result.input_tokens, result.output_tokens = hit.input_tokens, hit.output_tokens
        self._record_call(result, step, bid_id, attempt=0)
        log.info("llm_cache_hit", prompt_id=result.prompt_id, model_id=hit.model_id)
        return result

    # ------------------------------------------------------------------ validate / repair
    def _loop(
        self,
        prompt: PromptTemplate,
        schema: type[T],
        base: list[BaseMessage],
        validators: Sequence[Validator],
        result: LlmResult[T],
        key: str,
        step: str,
        bid_id: str | None,
        max_repairs: int,
    ) -> LlmResult[T]:
        messages = list(base)
        all_errors: list[str] = []
        for attempt in range(max_repairs + 1):
            with log_context(attempt=attempt + 1):
                trace = CallTrace()
                try:
                    served = self._chain.invoke(messages, schema, trace)
                except ProviderError as exc:
                    self._record_trace(trace, result, step, bid_id)
                    result.errors = [*all_errors, f"no provider could answer: {exc.message}"]
                    self._recorder.audit(
                        "llm_failed",
                        {"step": step, "bid_id": bid_id, "prompt_id": prompt.id,
                         "prompt_version": prompt.version, "reason": exc.message[:300]},
                    )
                    log.error("llm_failed", prompt_id=prompt.id, reason=exc.message[:200])
                    return result
                self._record_trace(trace, result, step, bid_id)
                result.calls += 1
                result.provider, result.model_id = served.provider, served.model_id
                result.input_tokens += served.input_tokens
                result.output_tokens += served.output_tokens
                result.latency_s += served.latency_s
                result.cost_usd += estimate_cost(
                    self._settings, served.model_id, served.input_tokens, served.output_tokens
                )
                result.output_hash = sha256_text(served.raw_text)
                errors = self._validate(served.parsed, served.parsing_error, schema, validators)
                self._record_call(result, step, bid_id, attempt=attempt + 1, served=served)
                if served.parsed is not None:
                    result.value = served.parsed  # type: ignore[assignment]
                if not errors:
                    result.status, result.errors = ResultStatus.OK, []
                    if self._cache is not None and result.value is not None:
                        self._cache.put(
                            key, prompt_id=prompt.id, prompt_version=prompt.version,
                            model_id=self._chain.primary_model_id, input_hash=result.input_hash,
                            output=result.value.model_dump_json(), provider=served.provider,
                            input_tokens=result.input_tokens, output_tokens=result.output_tokens,
                        )
                    return result
                all_errors.extend(f"attempt {attempt + 1}: {e}" for e in errors)
                self._recorder.audit(
                    "validation_failure",
                    {"step": step, "bid_id": bid_id, "prompt_id": prompt.id,
                     "prompt_version": prompt.version, "attempt": attempt + 1, "errors": errors},
                )
                log.warning("validation_failure", prompt_id=prompt.id, errors=errors)
                if attempt < max_repairs:
                    result.repairs += 1
                    messages = [*base, AIMessage(content=served.raw_text), _repair_message(errors)]
                    self._check_pii(messages, step)
        result.status, result.errors = ResultStatus.NEEDS_REVIEW, all_errors
        self._recorder.audit(
            "repair_exhausted",
            {"step": step, "bid_id": bid_id, "prompt_id": prompt.id, "attempts": max_repairs + 1},
        )
        return result

    @staticmethod
    def _validate(
        parsed: BaseModel | None,
        parsing_error: str | None,
        schema: type[T],
        validators: Sequence[Validator],
    ) -> list[str]:
        if parsed is None:
            return [f"the answer does not match the {schema.__name__} format: {parsing_error}"]
        errors: list[str] = []
        for validator in validators:
            errors.extend(validator(parsed))
        return errors

    # ------------------------------------------------------------------ audit and metrics
    def _record_trace(
        self, trace: CallTrace, result: LlmResult[T], step: str, bid_id: str | None
    ) -> None:
        for event in trace.events:
            kind = event["event"]
            data = {k: v for k, v in event.items() if k != "event"}
            if kind == "attempt_failed":
                result.retries += 1
                self._recorder.audit("llm_retry", {"step": step, "bid_id": bid_id, **data})
            elif kind == "fallback":
                result.fallbacks += 1
                self._recorder.audit("llm_fallback", {"step": step, "bid_id": bid_id, **data})
            else:
                self._recorder.audit(f"llm_{kind}", {"step": step, "bid_id": bid_id, **data})

    def _record_call(
        self,
        result: LlmResult[T],
        step: str,
        bid_id: str | None,
        attempt: int,
        served: Any = None,
    ) -> None:
        self._recorder.audit(
            "llm_call",
            {
                "step": step, "bid_id": bid_id, "prompt_id": result.prompt_id,
                "prompt_version": result.prompt_version, "provider": result.provider,
                "model_id": result.model_id, "input_hash": result.input_hash,
                "output_hash": result.output_hash, "attempt": attempt,
                "cache_hit": result.cache_hit,
                "latency_s": round(served.latency_s, 3) if served else 0.0,
                "input_tokens": served.input_tokens if served else result.input_tokens,
                "output_tokens": served.output_tokens if served else result.output_tokens,
            },
        )
        labels = {"step": step, "provider": result.provider}
        if served is not None:
            self._recorder.metric("llm_latency_s", served.latency_s, **labels)
            self._recorder.metric("llm_input_tokens", served.input_tokens, **labels)
            self._recorder.metric("llm_output_tokens", served.output_tokens, **labels)
        self._recorder.metric("llm_cache_hit", 1.0 if result.cache_hit else 0.0, **labels)
