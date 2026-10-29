"""Error taxonomy (spec §8.1). Each class maps to exactly one handling strategy."""

from __future__ import annotations


class TenderLensError(Exception):
    """Base class; carries optional structured context for logs and the audit trail."""

    def __init__(self, message: str, **context: object) -> None:
        super().__init__(message)
        self.message = message
        self.context: dict[str, object] = dict(context)


class TransientError(TenderLensError):
    """Timeouts, rate limits, 5xx, connection resets. Handling: retry with backoff + jitter."""


class ProviderError(TenderLensError):
    """Provider down after retries or quota exhausted. Handling: fall back to the next provider."""


class ValidationFailure(TenderLensError):
    """Invalid schema, weights != 100, unverified citation, award language.

    Handling: repair loop. ``errors`` are the specific messages fed back to the model.
    """

    def __init__(self, message: str, errors: list[str] | None = None, **context: object) -> None:
        super().__init__(message, **context)
        self.errors: list[str] = errors if errors is not None else [message]


class DataError(TenderLensError):
    """Corrupt PDF, unreadable page, unsupported file. Handling: fail that document, continue."""


class FatalError(TenderLensError):
    """Misconfiguration, database unavailable. Handling: stop the run, log, surface to the user."""


class PiiLeakError(FatalError):
    """A prompt still contained a value from the PII vault. Nothing was sent; the run stops.

    Failing closed is deliberate: a leak means tokenisation has a bug, and sending would make it
    irreversible.
    """
