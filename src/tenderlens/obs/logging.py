"""Structured JSON logging (spec §10). Context vars carry run/tender/bid/step/attempt."""

from __future__ import annotations

import contextlib
import logging
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import structlog
from structlog.contextvars import bound_contextvars

CONTEXT_KEYS = ("run_id", "tender_id", "bid_id", "step", "attempt")


class _StderrLogger(structlog.PrintLogger):
    """Writes to whatever ``sys.stderr`` is *now* and never raises if it is closed.

    ``PrintLogger`` binds the stream it is created with. A CLI runner (or any redirect) that later
    closes that stream would make every later log call raise, and a logging failure must never
    stop an evaluation.
    """

    def __init__(self, *_: Any) -> None:  # structlog passes the logger name; it is not needed
        super().__init__(file=None)

    def msg(self, message: str) -> None:
        with contextlib.suppress(ValueError, OSError):
            print(message, file=sys.stderr, flush=True)

    log = debug = info = warn = warning = failure = err = error = fatal = critical = msg
    exception = msg


def configure_logging(level: str = "INFO") -> None:
    logging.basicConfig(format="%(message)s", stream=sys.stderr, level=level.upper(), force=True)
    for noisy in ("httpx", "httpcore", "google_genai", "openai"):
        logging.getLogger(noisy).setLevel(logging.WARNING)  # chatty at INFO, nothing we audit
    # Presidio warns once per spaCy label it does not map (CARDINAL, PERCENT, ...), per call.
    logging.getLogger("presidio-analyzer").setLevel(logging.ERROR)
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(logging.getLevelName(level.upper())),
        logger_factory=_StderrLogger,
        cache_logger_on_first_use=False,
    )


def get_logger(name: str = "tenderlens") -> Any:
    return structlog.get_logger(name)


@contextmanager
def log_context(**kwargs: object) -> Iterator[None]:
    """Bind correlation keys for every log line emitted inside the block."""
    unknown = set(kwargs) - set(CONTEXT_KEYS)
    if unknown:
        raise ValueError(f"unknown log context keys: {sorted(unknown)}")
    with bound_contextvars(**kwargs):
        yield
