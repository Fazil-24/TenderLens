"""Tesseract OCR (ara+eng) with OpenCV preprocessing: denoise, adaptive threshold, deskew."""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pytesseract
from numpy.typing import NDArray
from pytesseract import Output, TesseractError, TesseractNotFoundError

from tenderlens.config import Settings
from tenderlens.core.errors import DataError, FatalError
from tenderlens.ocr.base import OCRLine, OCRResult

_WINDOWS_DEFAULTS = (
    Path("C:/Program Files/Tesseract-OCR/tesseract.exe"),
    Path("C:/Program Files (x86)/Tesseract-OCR/tesseract.exe"),
)
_DESKEW_MAX_DEG = 5.0
_DESKEW_STEP_DEG = 0.25


def find_tesseract(configured: str = "") -> str:
    if configured:
        return configured
    found = shutil.which("tesseract")
    if found:
        return found
    for candidate in _WINDOWS_DEFAULTS:
        if candidate.exists():
            return str(candidate)
    raise FatalError("Tesseract executable not found; install it or set TENDERLENS_TESSERACT_CMD")


def estimate_skew(binary: NDArray[Any]) -> float:
    """Skew angle in degrees (positive = counter-clockwise) by maximising row-profile variance."""
    scale = 800.0 / binary.shape[1]
    small = cv2.resize(255 - binary, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    h, w = small.shape
    best_angle, best_score = 0.0, -1.0
    for angle in np.arange(-_DESKEW_MAX_DEG, _DESKEW_MAX_DEG + 1e-9, _DESKEW_STEP_DEG):
        matrix = cv2.getRotationMatrix2D((w / 2, h / 2), float(angle), 1.0)
        rotated = cv2.warpAffine(small, matrix, (w, h), flags=cv2.INTER_NEAREST)
        score = float(np.var(rotated.sum(axis=1, dtype=np.float64)))
        if score > best_score:
            best_angle, best_score = float(angle), score
    return best_angle


def _binarise(gray: NDArray[Any]) -> NDArray[Any]:
    result: NDArray[Any] = cv2.adaptiveThreshold(
        gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, 41, 15
    )
    return result


def preprocess(
    gray: NDArray[Any], denoise_strength: int = 5, binarise: bool = False
) -> NDArray[Any]:
    """Grayscale page -> denoised, deskewed page (optionally adaptive-thresholded).

    Binarising is off by default: on the synthetic Arabic scans it cut word recall from about
    0.82 to 0.58, because thresholding breaks thin Arabic strokes and dots (see DECISIONS.md).
    """
    if denoise_strength > 0:
        gray = cv2.fastNlMeansDenoising(gray, None, h=denoise_strength)
    # The skew angle is always estimated on a binary copy; the page itself stays as prepared.
    angle = estimate_skew(_binarise(gray))
    page = _binarise(gray) if binarise else gray
    if abs(angle) >= _DESKEW_STEP_DEG:
        h, w = page.shape
        matrix = cv2.getRotationMatrix2D((w / 2, h / 2), angle, 1.0)
        page = cv2.warpAffine(page, matrix, (w, h), flags=cv2.INTER_LINEAR, borderValue=255)
    return page


class TesseractEngine:
    name = "tesseract"

    def __init__(self, settings: Settings) -> None:
        self._languages = settings.ocr_languages
        self._denoise = settings.ocr_denoise_strength
        self._binarise = settings.ocr_binarise
        self._config = f"--psm {settings.ocr_psm}"
        pytesseract.pytesseract.tesseract_cmd = find_tesseract(settings.tesseract_cmd)
        tessdata = settings.resolved_tessdata_dir
        if tessdata is not None:
            # pytesseract keeps quotes in `--tessdata-dir "..."` literally on Windows, so the
            # data folder is passed the portable way: through the environment.
            os.environ["TESSDATA_PREFIX"] = str(Path(tessdata).resolve())
        self._checked = False

    def _check_languages(self) -> None:
        if self._checked:
            return
        try:
            available = set(pytesseract.get_languages())
        except (TesseractNotFoundError, TesseractError) as exc:
            raise FatalError(f"Tesseract is not usable: {exc}") from exc
        missing = set(self._languages.split("+")) - available
        if missing:
            raise FatalError(
                f"Tesseract language data missing: {sorted(missing)} (have {sorted(available)})"
            )
        self._checked = True

    def recognise(self, image: NDArray[Any]) -> OCRResult:
        self._check_languages()
        prepared = preprocess(image, self._denoise, self._binarise)
        try:
            data = pytesseract.image_to_data(
                prepared, lang=self._languages, config=self._config, output_type=Output.DICT
            )
        except (TesseractNotFoundError, TesseractError) as exc:
            raise DataError(f"OCR failed: {exc}") from exc
        return _to_result(data)


def _to_result(data: dict[str, list[Any]]) -> OCRResult:
    lines: dict[tuple[int, int, int], list[tuple[str, float]]] = {}
    for i, word in enumerate(data["text"]):
        text = str(word).strip()
        conf = float(data["conf"][i])
        if not text or conf < 0:
            continue
        key = (int(data["block_num"][i]), int(data["par_num"][i]), int(data["line_num"][i]))
        lines.setdefault(key, []).append((text, conf))
    out: list[OCRLine] = []
    all_conf: list[float] = []
    for key in sorted(lines):
        words = lines[key]
        out.append(OCRLine(" ".join(w for w, _ in words), sum(c for _, c in words) / len(words)))
        all_conf.extend(c for _, c in words)
    mean = sum(all_conf) / len(all_conf) if all_conf else 0.0
    return OCRResult(lines=out, mean_confidence=mean, word_count=len(all_conf))
