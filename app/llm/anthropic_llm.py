"""Anthropic adapter: neutral messages <-> Messages API content blocks.

Notes for Claude Sonnet 5.5 (the default model):
- No `temperature`: the model rejects non-default sampling values. Tone comes from the prompt.
- Adaptive thinking at `low` effort, the recommended level for chat.
- Thinking blocks are replayed unchanged. The system prompt is rebuilt every turn (it holds the
  current time), which invalidates earlier turns' thinking, so we ask the API to drop those
  blocks (`block_binding: drop_block`) instead of failing. Thinking within a turn's tool loop,
  where the prompt doesn't change, is kept.
- Server-side fallback (`fallbacks: "default"`) re-runs a declined request on another model.
"""

from __future__ import annotations

from typing import Any

import anthropic

from app.llm.base import LLMError, LLMResponse, Message, TextCallback, ToolCall

MAX_TOKENS = 16000
EFFORT = "low"
BETAS = ["thinking-binding-controls-2026-08-01", "server-side-fallback-2026-07-01"]
MAX_JSON_RETRIES = 2
_STOP = {"end_turn": "end", "tool_use": "tool_use", "max_tokens": "max_tokens", "refusal": "refusal",
         "stop_sequence": "end", "pause_turn": "end"}


def to_anthropic_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Neutral tool schemas -> Anthropic tool definitions."""
    return [{"name": t["name"], "description": t["description"], "input_schema": t["parameters"],
             "eager_input_streaming": True} for t in tools]


def to_anthropic_messages(messages: list[Message]) -> list[dict[str, Any]]:
    """Neutral history -> Anthropic messages. Consecutive tool results share one user message."""
    out: list[dict[str, Any]] = []
    for m in messages:
        if m.role == "tool":
            block = {"type": "tool_result", "tool_use_id": m.tool_call_id, "content": m.content}
            if m.is_error:
                block["is_error"] = True
            if out and out[-1]["role"] == "user" and isinstance(out[-1]["content"], list) \
                    and out[-1]["content"] and out[-1]["content"][-1].get("type") == "tool_result":
                out[-1]["content"].append(block)
            else:
                out.append({"role": "user", "content": [block]})
        elif m.role == "assistant":
            if m.raw_provider == "anthropic" and m.raw:
                blocks = list(m.raw)
            else:
                blocks = [{"type": "text", "text": m.content}] if m.content else []
                blocks += [{"type": "tool_use", "id": c.id, "name": c.name, "input": c.arguments}
                           for c in m.tool_calls]
            out.append({"role": "assistant", "content": blocks or [{"type": "text", "text": "(no reply)"}]})
        else:
            out.append({"role": "user", "content": m.content})
    return out


def from_anthropic_message(final: Any) -> LLMResponse:
    """An Anthropic (beta) Message -> neutral assistant message."""
    texts, calls, raw = [], [], []
    for block in final.content:
        raw.append(block.to_dict())
        if block.type == "text":
            texts.append(block.text)
        elif block.type == "tool_use":
            args = block.input
            error = None if isinstance(args, dict) else "arguments were not a JSON object"
            calls.append(ToolCall(id=block.id, name=block.name, arguments=args if isinstance(args, dict) else {},
                                  parse_error=error))
    stop = _STOP.get(final.stop_reason or "end_turn", "end")
    if stop == "refusal":
        return LLMResponse(Message(role="assistant"), "refusal")  # don't replay a declined turn
    return LLMResponse(
        Message(role="assistant", content="".join(texts).strip(), tool_calls=calls, raw=raw, raw_provider="anthropic"),
        stop,
    )


class AnthropicLLM:
    """Claude through the official SDK, streaming text as it arrives."""

    provider = "anthropic"

    def __init__(self, api_key: str, model: str, *, client: anthropic.AsyncAnthropic | None = None) -> None:
        self.model = model
        self._client = client or anthropic.AsyncAnthropic(api_key=api_key, timeout=60.0, max_retries=0)

    async def complete(
        self,
        system: str,
        messages: list[Message],
        tools: list[dict[str, Any]],
        on_text: TextCallback | None = None,
    ) -> LLMResponse:
        params: dict[str, Any] = {
            "model": self.model,
            "max_tokens": MAX_TOKENS,
            "system": system,
            "messages": to_anthropic_messages(messages),
            "tools": to_anthropic_tools(tools),
            "thinking": {"type": "adaptive", "block_binding": {"prefix_mismatch_behavior": "drop_block"}},
            "output_config": {"effort": EFFORT},
            "fallbacks": "default",
            "cache_control": {"type": "ephemeral"},
            "betas": BETAS,
        }
        for attempt in range(MAX_JSON_RETRIES + 1):
            try:
                async with self._client.beta.messages.stream(**params) as stream:
                    async for event in stream:
                        if event.type == "text" and on_text and event.text:
                            await on_text(event.text)
                    final = await stream.get_final_message()
                return from_anthropic_message(final)
            except ValueError:
                # Tool input JSON the SDK couldn't parse at all (eager input streaming). Re-issue.
                if attempt == MAX_JSON_RETRIES:
                    raise LLMError("The model sent a malformed tool call. Try again.") from None
            except anthropic.AuthenticationError as exc:
                raise LLMError("The Anthropic API key was rejected. Check ANTHROPIC_API_KEY.") from exc
            except anthropic.PermissionDeniedError as exc:
                raise LLMError("This Anthropic key can't use that model.") from exc
            except anthropic.NotFoundError as exc:
                raise LLMError(f"Anthropic doesn't know the model '{self.model}'.") from exc
            except anthropic.RateLimitError as exc:
                raise LLMError("The model is rate-limited right now. Try again in a moment.", retryable=True) from exc
            except anthropic.BadRequestError as exc:
                if "credit balance" in str(exc.message).lower():
                    raise LLMError("The Anthropic account is out of credits. Add some under "
                                   "Settings → Billing in the Claude Console.") from exc
                raise LLMError(f"The model request was rejected: {exc.message}") from exc
            except anthropic.APIStatusError as exc:
                raise LLMError("The model service had a problem. Try again in a moment.",
                               retryable=exc.status_code in (500, 502, 503, 504, 529)) from exc
            except anthropic.APITimeoutError as exc:
                raise LLMError("The model took too long to answer. Try again in a moment.", slow=True) from exc
            except anthropic.APIConnectionError as exc:
                raise LLMError("Couldn't reach the model service. Check your connection.") from exc
        raise AssertionError("unreachable")
