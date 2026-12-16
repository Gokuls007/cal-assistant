"""Provider-neutral chat types and the LLM protocol the agent talks to.

Messages have role user, assistant or tool. Assistant tool calls are `{id, name, arguments}`;
tool results are `{tool_call_id, content}`. Each adapter converts to its own API shape.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Literal, Protocol

Role = Literal["user", "assistant", "tool"]
StopReason = Literal["end", "tool_use", "max_tokens", "refusal"]
TextCallback = Callable[[str], Awaitable[None]]

TEMPERATURE = 0.3  # used where the provider accepts it


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]
    parse_error: str | None = None  # set when the provider sent arguments that aren't a JSON object
    # Provider-specific fields on the call that must be sent back unchanged, such as
    # Gemini's `extra_content.google.thought_signature` on the OpenAI-compatible API.
    extra: dict[str, Any] | None = None


@dataclass
class Message:
    role: Role
    content: str = ""  # user/assistant text, or a tool result as JSON
    tool_calls: list[ToolCall] = field(default_factory=list)  # assistant only
    tool_call_id: str | None = None  # tool only
    is_error: bool = False  # tool only
    # Provider-native assistant content, replayed verbatim to the same provider
    # (Anthropic thinking blocks must be sent back unchanged).
    raw: Any = None
    raw_provider: str | None = None


@dataclass
class LLMResponse:
    message: Message  # role "assistant"
    stop_reason: StopReason


class LLMError(Exception):
    """The model provider failed. `message` is safe to show the user.

    `retryable` marks failures that pass on their own (rate limits, an overloaded service),
    so a caller may wait and try again or switch to a fallback model. `slow` marks a timeout:
    worth trying another model, but not worth waiting on the same one again. `retry_after` is
    how long the provider said to wait, in seconds, when it said (a used-up daily quota says hours).
    """

    def __init__(self, message: str, *, retryable: bool = False, slow: bool = False,
                 retry_after: float | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.retry_after = retry_after
        self.retryable = retryable or slow
        self.slow = slow


class LLM(Protocol):
    """What the agent needs from a model provider."""

    provider: str
    model: str

    async def complete(
        self,
        system: str,
        messages: list[Message],
        tools: list[dict[str, Any]],
        on_text: TextCallback | None = None,
    ) -> LLMResponse:
        """One model call. Streams text through `on_text` when given; returns the whole reply."""
        ...
