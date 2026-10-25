"""Central settings. Every threshold, limit and model name lives here (spec §17)."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="TENDERLENS_", env_file=".env", extra="ignore", frozen=True
    )

    # runtime
    offline: bool = True
    data_dir: Path = Path("var")
    database_url: str = ""
    log_level: str = "INFO"

    # intake limits
    max_file_mb: int = 50
    max_pages: int = 300
    text_layer_min_chars: int = 40
    ocr_dpi: int = 300
    ocr_low_confidence: float = 60.0
    ocr_languages: str = "ara+eng"
    ocr_psm: int = 4
    ocr_denoise_strength: int = 5
    ocr_binarise: bool = False
    ocr_workers: int = 4
    tesseract_cmd: str = ""
    tessdata_dir: Path | None = None
    pii_min_score: float = 0.5
    pii_spacy_model: str = "en_core_web_sm"
    pii_arabic_ratio: float = 0.3  # a line with this share of Arabic letters is analysed as Arabic
    injection_min_font_pt: float = 3.0  # text smaller than this is treated as hidden
    injection_fuzzy_threshold: float = 85.0  # rapidfuzz score for OCR-tolerant phrase matching
    # weaker partial matches on OCR pages only: MEDIUM, "text too degraded to read, please look"
    injection_review_threshold: float = 72.0
    heading_size_ratio: float = 1.15
    heading_max_chars: int = 100

    # verification and routing
    fuzzy_threshold: float = 88.0
    confidence_threshold: float = 0.7
    price_deviation_pct: float = 40.0

    # LLM reliability
    provider_chain: list[str] = ["gemini", "openai"]
    retry_max_attempts: int = 3
    repair_max_attempts: int = 2
    llm_timeout_s: float = 60.0
    breaker_failures: int = 3
    breaker_cooldown_s: float = 60.0
    cache_enabled: bool = True

    # model names
    gemini_model: str = "gemini-2.5-pro"
    openai_model: str = "gpt-4o"
    ollama_model: str = "llama3.1"

    # optional tracing
    langfuse_enabled: bool = False

    @property
    def db_url(self) -> str:
        """Resolved SQLAlchemy URL; defaults to a SQLite file under ``data_dir``."""
        return self.database_url or f"sqlite:///{(self.data_dir / 'tenderlens.db').as_posix()}"

    @property
    def files_dir(self) -> Path:
        return self.data_dir / "files"

    def snapshot(self) -> dict[str, object]:
        """Config snapshot recorded in every ``RunRecord`` (no secrets live here)."""
        return self.model_dump(mode="json")


@lru_cache
def get_settings() -> Settings:
    return Settings()
