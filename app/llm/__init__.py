"""LLM adapters behind one small interface."""

from __future__ import annotations

from app.config import Settings
from app.llm.base import LLM, LLMError, LLMResponse, Message, ToolCall

__all__ = ["LLM", "LLMError", "LLMResponse", "Message", "ToolCall", "create_llm"]


def create_llm(settings: Settings) -> LLM:
    """The configured model, wrapped to retry rate limits and fall back to LLM_FALLBACK_MODELS."""
    from app.llm.resilient import ResilientLLM

    primary = _adapter(settings, settings.resolved_model())
    fallbacks = [_adapter(settings, m) for m in settings.fallback_models() if m != primary.model]
    return ResilientLLM(primary, fallbacks)


def _adapter(settings: Settings, model: str) -> LLM:
    provider = settings.resolved_provider()
    if provider == "anthropic":
        from app.llm.anthropic_llm import AnthropicLLM

        if not settings.anthropic_api_key:
            raise RuntimeError("LLM_PROVIDER is anthropic but ANTHROPIC_API_KEY is empty")
        return AnthropicLLM(settings.anthropic_api_key.get_secret_value(), model)

    from app.llm.openai_llm import OpenAILLM

    if not settings.openai_api_key:
        raise RuntimeError("LLM_PROVIDER is openai but OPENAI_API_KEY is empty")
    return OpenAILLM(settings.openai_api_key.get_secret_value(), model, settings.openai_base_url)
