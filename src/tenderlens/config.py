"""Central settings. Every threshold, limit and model name lives here (spec §17)."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="TENDERLENS_", env_file=".env", extra="ignore", frozen=True,
        populate_by_name=True,
    )

    @field_validator(
        "tessdata_dir", "google_api_key", "openai_api_key", "openai_base_url", "ui_passcode",
        mode="before",
    )
    @classmethod
    def _empty_means_unset(cls, value: Any) -> Any:
        """A copied `.env.example` leaves `NAME=` lines behind; an empty value means 'not set'."""
        return None if isinstance(value, str) and not value.strip() else value

    # runtime
    offline: bool = True
    data_dir: Path = Path("var")
    database_url: str = ""
    log_level: str = "INFO"

    # asked for before the UI shows anything; required by the hosted entry point when a key is set
    ui_passcode: SecretStr | None = None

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
    citation_repair_attempts: int = 1  # spec §6.7: one repair for an unverified citation
    retrieval_top_k: int = 4  # pages passed to the model per requirement or criterion
    # one model call per bid for all requirements and one for all criteria (4 calls per bid in
    # total instead of 13), sending the whole bid; for free-tier keys with a daily call quota
    batch_judgments: bool = False
    price_deviation_pct: float = 40.0

    # LLM reliability
    provider_chain: list[str] = ["gemini", "openai"]
    retry_max_attempts: int = 3
    retry_initial_wait_s: float = 1.0
    retry_max_wait_s: float = 20.0
    repair_max_attempts: int = 2
    llm_timeout_s: float = 60.0
    llm_temperature: float = 0.0
    llm_max_output_tokens: int = 8192
    llm_max_calls_per_minute: int = 0  # 0 = no client-side limit (set for free-tier keys)
    breaker_failures: int = 3
    breaker_cooldown_s: float = 60.0
    cache_enabled: bool = True
    # USD per 1M tokens (input, output) by model id, for the cost estimate. Empty = cost unknown.
    model_prices: dict[str, tuple[float, float]] = {}

    # model names
    gemini_model: str = "gemini-2.5-flash"
    openai_model: str = "gpt-4o"
    ollama_model: str = "llama3.1"

    # provider secrets and endpoints (read from the unprefixed names; masked when printed)
    google_api_key: SecretStr | None = Field(default=None, validation_alias="GOOGLE_API_KEY")
    openai_api_key: SecretStr | None = Field(default=None, validation_alias="OPENAI_API_KEY")
    openai_base_url: str | None = Field(default=None, validation_alias="OPENAI_BASE_URL")
    ollama_base_url: str = Field(
        default="http://localhost:11434", validation_alias="OLLAMA_BASE_URL"
    )

    # optional tracing
    langfuse_enabled: bool = False

    @property
    def resolved_tessdata_dir(self) -> Path | None:
        """Explicit setting, else `<data_dir>/tessdata` if it exists, else the system default."""
        if self.tessdata_dir is not None:
            return self.tessdata_dir
        local = self.data_dir / "tessdata"
        return local if local.is_dir() else None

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
