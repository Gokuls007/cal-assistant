"""Settings: blank values, provider choice and timezone validation."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.config import Settings

KEYS = ["LLM_PROVIDER", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "LLM_MODEL", "DEFAULT_MODE", "USER_TIMEZONE"]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("CAL_API_KEY", "cal_test_key")


def make(**env: str) -> Settings:
    return Settings(_env_file=None, **env)  # type: ignore[call-arg]


def test_blank_values_fall_back_to_defaults() -> None:
    s = make(llm_provider="", default_mode="", user_timezone="  ")
    assert s.llm_provider is None and s.default_mode == "fun" and s.user_timezone is None


def test_provider_defaults_to_whichever_key_is_set() -> None:
    assert make(openai_api_key="sk-x").resolved_provider() == "openai"
    assert make(anthropic_api_key="sk-ant-x", openai_api_key="sk-x").resolved_provider() == "anthropic"
    assert make(llm_provider="openai", anthropic_api_key="sk-ant-x").resolved_provider() == "openai"
    with pytest.raises(RuntimeError):
        make().resolved_provider()


def test_model_override() -> None:
    assert make(anthropic_api_key="k").resolved_model() == "claude-sonnet-5-5"
    assert make(anthropic_api_key="k", llm_model="claude-haiku-5-5").resolved_model() == "claude-haiku-5-5"


def test_bad_timezone_rejected() -> None:
    with pytest.raises(ValidationError):
        make(user_timezone="Mars/Olympus")


def test_secrets_hidden_in_repr() -> None:
    s = make(anthropic_api_key="sk-ant-secret")
    assert "sk-ant-secret" not in repr(s) and "cal_test_key" not in repr(s)
