"""OCR engine interface. Surya or PaddleOCR can be swapped in by implementing this protocol."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from numpy.typing import NDArray


@dataclass(frozen=True)
class OCRLine:
    text: str
    confidence: float  # mean word confidence of the line, 0-100


@dataclass(frozen=True)
class OCRResult:
    lines: list[OCRLine] = field(default_factory=list)
    mean_confidence: float = 0.0  # mean word confidence of the page, 0-100
    word_count: int = 0

    @property
    def text(self) -> str:
        return "\n".join(line.text for line in self.lines)


class OCREngine(Protocol):
    name: str

    def recognise(self, image: NDArray[Any]) -> OCRResult:
        """Recognise a page image (grayscale uint8, rendered at the configured DPI)."""
        ...
