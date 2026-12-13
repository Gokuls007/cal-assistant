"""Settings loaded from the environment and `.env`."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import SecretStr, ValidationInfo, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parent.parent

DEFAULT_MODELS = {
    "anthropic": "claude-sonnet-5-5",
    "openai": "gpt-6.1-terra",  # OpenAI's "fast and efficient" model with function calling (docs, Dec 2026)
}


class Settings(BaseSettings):
    """App configuration. Secrets are `SecretStr` so they never show up in logs or reprs."""

    model_config = SettingsConfigDict(env_file=ROOT / ".env", env_file_encoding="utf-8", extra="ignore")

    cal_api_key: SecretStr
    cal_api_base_url: str = "https://api.cal.com/v2"

    llm_provider: Literal["anthropic", "openai"] | None = None
    anthropic_api_key: SecretStr | None = None
    openai_api_key: SecretStr | None = None
    openai_base_url: str | None = None
    llm_model: str | None = None
    llm_fallback_models: str | None = None  # comma-separated, same provider and key; used when rate-limited

    default_mode: Literal["fun", "focused"] = "fun"
    user_timezone: str | None = None

    @field_validator("*", mode="before")
    @classmethod
    def _blank_is_unset(cls, value: object, info: ValidationInfo) -> object:
        """Treat `KEY=` lines in .env as unset, falling back to the field default."""
        if isinstance(value, str) and not value.strip():
            field = cls.model_fields[info.field_name]  # type: ignore[index]
            return None if field.is_required() else field.default
        return value.strip() if isinstance(value, str) else value

    @field_validator("cal_api_base_url")
    @classmethod
    def _strip_slash(cls, value: str) -> str:
        return value.rstrip("/")

    @field_validator("user_timezone")
    @classmethod
    def _valid_tz(cls, value: str | None) -> str | None:
        if value is not None:
            try:
                ZoneInfo(value)
            except (ZoneInfoNotFoundError, ValueError) as exc:
                raise ValueError(f"USER_TIMEZONE '{value}' is not a valid IANA timezone") from exc
        return value

    def resolved_provider(self) -> Literal["anthropic", "openai"]:
        """The LLM provider to use: LLM_PROVIDER, else whichever key is set (Anthropic first)."""
        if self.llm_provider:
            return self.llm_provider
        if self.anthropic_api_key:
            return "anthropic"
        if self.openai_api_key:
            return "openai"
        raise RuntimeError("Set ANTHROPIC_API_KEY or OPENAI_API_KEY in .env")

    def fallback_models(self) -> list[str]:
        """LLM_FALLBACK_MODELS as a list, without blanks or duplicates."""
        return list(dict.fromkeys(m.strip() for m in (self.llm_fallback_models or "").split(",") if m.strip()))

    def resolved_model(self) -> str:
        """LLM_MODEL if set, else the provider's default."""
        return self.llm_model or DEFAULT_MODELS[self.resolved_provider()]


@lru_cache
def get_settings() -> Settings:
    """Load settings once per process."""
    return Settings()  # type: ignore[call-arg]
