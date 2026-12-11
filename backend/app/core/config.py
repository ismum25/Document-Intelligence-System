"""Typed settings read from the environment (see `.env.example`)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, NonNegativeInt, PositiveInt, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url

Env = Literal["development", "test", "production"]
LLMProviderName = Literal["gemini", "openrouter", "fake"]

_PLACEHOLDERS = frozenset({"change-me", "changeme", "change_me", "placeholder", "secret"})


def is_placeholder(value: str) -> bool:
    """True when a secret is empty or a known placeholder (whole-value match, so random secrets
    that happen to contain e.g. "xxx" are fine)."""
    lowered = value.strip().lower()
    return not lowered or lowered in _PLACEHOLDERS or lowered.startswith(("your-", "<"))


class PriceEntry(BaseModel):
    """One dated LLM price (USD per million tokens), effective from `effective_from`."""

    model: str = Field(min_length=1)
    effective_from: date
    input_per_m: Decimal = Field(ge=0)
    output_per_m: Decimal = Field(ge=0)


class Settings(BaseSettings):
    """Every setting the system reads. Secrets are `SecretStr` so they never show in repr/logs."""

    model_config = SettingsConfigDict(env_file=None, extra="ignore", case_sensitive=False)

    # Unset means production: every production-only check stays on unless ENV opts out.
    env: Env = "production"
    public_origin: str = "https://localhost"

    database_url: SecretStr
    migrator_database_url: SecretStr | None = None
    redis_url: SecretStr
    session_secret: SecretStr

    gemini_api_key: SecretStr | None = None
    gemini_model: str = "gemini-3.8-flash"
    gemini_small_model: str = "gemini-3.5-flash-lite"
    # Optional second Gemini model on the same key, tried right after GEMINI_MODEL (provider
    # "gemini-fallback"): quotas and overloads are per model, so it survives either.
    gemini_fallback_model: str | None = None
    openrouter_api_key: SecretStr | None = None
    openrouter_model: str = "openai/gpt-4o-mini"
    llm_providers: list[LLMProviderName] = ["gemini", "openrouter"]
    review_fallback_results: bool = True
    llm_daily_budget_usd: Decimal = Field(default=Decimal("5"), gt=0)
    llm_price_table: list[PriceEntry] = []
    llm_timeout_s: PositiveInt = 45
    # Requests per minute per provider (e.g. {"gemini": 8} for a free-tier key); none = no pacing.
    llm_rpm: dict[str, NonNegativeInt] = {}
    # Per document: at most 3 x segments + 10 calls and this many tokens (in + out).
    llm_max_tokens_per_document: PositiveInt = 400_000
    # Gemini 3 "thinking_level"; empty sends none (for models that reject the setting).
    gemini_thinking_level: Literal["", "minimal", "low", "medium", "high"] = "low"

    # Local embedding model (fastembed), baked into the image under MODELS_DIR; never downloaded.
    embedding_model: str = "BAAI/bge-small-en-v1.5"
    models_dir: Path = Path("/opt/models")

    max_upload_mb: PositiveInt = 500
    max_files_per_batch: PositiveInt = 50
    max_pages: PositiveInt = 2000
    max_queue_depth: PositiveInt = 500
    # Per-user quotas: documents waiting or in progress, and bytes uploaded per rolling day.
    max_active_documents_per_user: PositiveInt = 200
    max_upload_mb_per_user_per_day: PositiveInt = 20_480
    retention_days: PositiveInt = 90

    ocr_engine: Literal["paddle", "tesseract"] = "tesseract"
    storage_root: Path = Path("/data/files")
    # host:port of clamd (compose profile `scan`); unset means uploads aren't virus-scanned.
    clamav_address: str | None = None

    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    log_format: Literal["console", "json"] | None = None
    log_file: Path | None = None

    session_idle_minutes: PositiveInt = 30
    session_absolute_hours: PositiveInt = 12
    login_lockout_threshold: PositiveInt = 10
    login_lockout_minutes: NonNegativeInt = 15

    @model_validator(mode="after")
    def _check(self) -> Settings:
        if self.log_format is None:
            self.log_format = "json" if self.env == "production" else "console"
        if self.env == "test" and "llm_providers" not in self.model_fields_set:
            self.llm_providers = ["fake"]  # tests never reach a paid API unless they ask to
        origin = urlsplit(self.public_origin)
        if origin.scheme not in ("http", "https") or not origin.hostname or origin.path.strip("/"):
            raise ValueError("PUBLIC_ORIGIN must look like https://host[:port]")
        # Browsers omit default ports in the Origin header, so the stored origin must too.
        default_port = {"http": 80, "https": 443}[origin.scheme]
        port = "" if origin.port in (None, default_port) else f":{origin.port}"
        self.public_origin = f"{origin.scheme}://{origin.hostname}{port}"
        for name in ("database_url", "redis_url"):
            scheme = urlsplit(getattr(self, name).get_secret_value()).scheme
            expected = "postgresql" if name == "database_url" else "redis"
            if not scheme.startswith(expected):
                raise ValueError(f"{name.upper()} must be a {expected}:// URL")
        if self.env == "production":
            self._check_production()
        return self

    def _check_production(self) -> None:
        if urlsplit(self.public_origin).scheme != "https":
            raise ValueError("PUBLIC_ORIGIN must be https in production")
        secret = self.session_secret.get_secret_value()
        if len(secret) < 43 or is_placeholder(secret):
            raise ValueError("SESSION_SECRET must be at least 32 random bytes (43+ chars, base64)")
        if "fake" in self.llm_providers:
            raise ValueError("LLM_PROVIDERS=fake is only allowed in development or test")
        for name in ("gemini_api_key", "openrouter_api_key"):
            value: SecretStr | None = getattr(self, name)
            if value is not None and is_placeholder(value.get_secret_value()):
                raise ValueError(f"{name.upper()} is still a placeholder")
        for name in ("database_url", "migrator_database_url", "redis_url"):
            url: SecretStr | None = getattr(self, name)
            password = urlsplit(url.get_secret_value()).password if url else None
            if url is not None and (password is None or is_placeholder(password)):
                raise ValueError(f"{name.upper()} needs a real password in production")

    @property
    def public_host(self) -> str:
        """Host name of PUBLIC_ORIGIN, used by the trusted-host check."""
        host = urlsplit(self.public_origin).hostname
        if host is None:  # unreachable: _check validated it
            raise ValueError("PUBLIC_ORIGIN has no host")
        return host

    def async_database_url(self) -> str:
        """DATABASE_URL with the asyncpg driver (API)."""
        url = make_url(self.database_url.get_secret_value())
        return url.set(drivername="postgresql+asyncpg").render_as_string(hide_password=False)

    def sync_database_url(self, *, migrator: bool = False) -> str:
        """DATABASE_URL (or MIGRATOR_DATABASE_URL) with the psycopg driver (workers, Alembic)."""
        source = self.migrator_database_url if migrator else self.database_url
        if source is None:
            raise ValueError("MIGRATOR_DATABASE_URL is not set")
        url = make_url(source.get_secret_value())
        return url.set(drivername="postgresql+psycopg").render_as_string(hide_password=False)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Settings loaded once per process."""
    return Settings()  # required fields come from the environment
