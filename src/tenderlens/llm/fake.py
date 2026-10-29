"""Deterministic chat models for offline mode and tests (spec §8.2, ``TENDERLENS_OFFLINE=1``).

``ScriptedChatModel`` plays back a fixed script (or calls a function): it drives the retry,
fallback and repair tests. ``OfflineChatModel`` answers each output schema with a registered
rule-based responder, so the whole pipeline runs without network or keys.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any, TypeVar

from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import Runnable, RunnableLambda
from pydantic import BaseModel, Field, ValidationError

from tenderlens.core.errors import FatalError

T = TypeVar("T", bound=BaseModel)
Responder = Callable[[Sequence[BaseMessage]], BaseModel]

# schema class -> rule-based answer used in offline mode
OFFLINE_RESPONDERS: dict[type[BaseModel], Responder] = {}


Typed = Callable[[Sequence[BaseMessage]], T]


def register_offline_responder(schema: type[T]) -> Callable[[Typed[T]], Typed[T]]:
    """Decorator: register the deterministic offline answer for one output schema."""

    def decorate(fn: Typed[T]) -> Typed[T]:
        OFFLINE_RESPONDERS[schema] = fn
        return fn

    return decorate


def _structured(
    invoke: Callable[[list[BaseMessage]], AIMessage], schema: type[T], include_raw: bool
) -> Runnable[Any, Any]:
    """Wrap a message->AIMessage function like LangChain's ``with_structured_output``."""

    def run(messages: Any) -> Any:
        raw = invoke(list(messages))
        try:
            parsed: T | None = schema.model_validate_json(str(raw.content))
            error: ValidationError | None = None
        except ValidationError as exc:
            parsed, error = None, exc
        if include_raw:
            return {"raw": raw, "parsed": parsed, "parsing_error": error}
        if error is not None:
            raise error
        return parsed

    return RunnableLambda(run)


def _message(content: str, input_tokens: int, output_tokens: int) -> AIMessage:
    return AIMessage(
        content=content,
        usage_metadata={
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": input_tokens + output_tokens,
        },
    )


def _approx_tokens(messages: Sequence[BaseMessage]) -> int:
    return sum(len(str(m.content)) for m in messages) // 4 + 1


class ScriptedChatModel(BaseChatModel):
    """Plays a script, one item per call.

    An item is a JSON string, a pydantic model (serialised), an ``Exception`` (raised) or a
    callable ``messages -> item``. When the script runs out the last item repeats.
    """

    model_name: str = "scripted"
    script: list[Any] = Field(default_factory=list)
    calls: list[list[BaseMessage]] = Field(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def _next(self, messages: list[BaseMessage]) -> Any:
        self.calls.append(list(messages))
        index = min(len(self.calls) - 1, len(self.script) - 1)
        item = self.script[index]
        return item(messages) if callable(item) else item

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        item = self._next(messages)
        if isinstance(item, BaseException):
            raise item
        text = item.model_dump_json() if isinstance(item, BaseModel) else str(item)
        message = _message(text, _approx_tokens(messages), len(text) // 4 + 1)
        return ChatResult(generations=[ChatGeneration(message=message)])

    def with_structured_output(  # type: ignore[override]
        self, schema: type[T], *, include_raw: bool = False, **kwargs: Any
    ) -> Runnable[Any, Any]:
        return _structured(self.invoke, schema, include_raw)


class OfflineChatModel(BaseChatModel):
    """Answers each schema with its registered rule-based responder; no network, no keys."""

    model_name: str = "offline"

    @property
    def _llm_type(self) -> str:
        return "offline"

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        raise FatalError("the offline model only answers structured output requests")

    def with_structured_output(  # type: ignore[override]
        self, schema: type[T], *, include_raw: bool = False, **kwargs: Any
    ) -> Runnable[Any, Any]:
        responder = OFFLINE_RESPONDERS.get(schema)
        if responder is None:
            raise FatalError(
                f"no offline responder registered for {schema.__name__}; "
                "register one with register_offline_responder"
            )

        def invoke(messages: list[BaseMessage]) -> AIMessage:
            answer = responder(messages)
            text = answer.model_dump_json()
            return _message(text, _approx_tokens(messages), len(text) // 4 + 1)

        return _structured(invoke, schema, include_raw)
