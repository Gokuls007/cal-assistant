"""OpenAI adapter on Chat Completions with tools, which Gemini, Groq and Ollama also speak.

Point `OPENAI_BASE_URL` at any OpenAI-compatible endpoint. Some models (reasoning models in
particular) reject a custom `temperature`; we then retry once without it and stop sending it.
"""

from __future__ import annotations

import json
import re
from typing import Any

import openai

from app.llm.base import TEMPERATURE, LLMError, LLMResponse, Message, TextCallback, ToolCall

CALL_TIMEOUT = 45.0  # seconds without progress before a call gives up (the SDK's own retries are off)

_STOP = {"stop": "end", "tool_calls": "tool_use", "function_call": "tool_use", "length": "max_tokens",
         "content_filter": "refusal"}


def to_openai_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Neutral tool schemas -> Chat Completions function tools."""
    return [{"type": "function", "function": {"name": t["name"], "description": t["description"],
                                              "parameters": t["parameters"]}} for t in tools]


# Gemini 3 wants a thought signature on every earlier tool call. Calls written by another model
# (a fallback, or an older Gemini) have none; Google documents this placeholder for that case.
SKIP_SIGNATURE = "skip_thought_signature_validator"


def with_signature(extra: dict[str, Any] | None) -> dict[str, Any]:
    """Copy of a tool call's extra fields with a Gemini thought signature, adding the placeholder if missing."""
    out = dict(extra or {})
    content = dict(out.get("extra_content") or {})
    google = dict(content.get("google") or {})
    google.setdefault("thought_signature", SKIP_SIGNATURE)
    content["google"] = google
    out["extra_content"] = content
    return out


def to_openai_messages(system: str, messages: list[Message], *, gemini: bool = False) -> list[dict[str, Any]]:
    """Neutral history -> Chat Completions messages, system first."""
    out: list[dict[str, Any]] = [{"role": "system", "content": system}]
    for m in messages:
        if m.role == "tool":
            out.append({"role": "tool", "tool_call_id": m.tool_call_id, "content": m.content})
        elif m.role == "assistant":
            msg: dict[str, Any] = {"role": "assistant", "content": m.content or None}
            if m.tool_calls:
                msg["tool_calls"] = [{**(with_signature(c.extra) if gemini else (c.extra or {})), "id": c.id, "type": "function",
                                      "function": {"name": c.name, "arguments": json.dumps(c.arguments)}}
                                     for c in m.tool_calls]
            elif not m.content:
                msg["content"] = "(no reply)"
            out.append(msg)
        else:
            out.append({"role": "user", "content": m.content})
    return out


def error_text(exc: openai.APIStatusError) -> str:
    """The provider's own error message. Gemini wraps it in a list, which the SDK doesn't unpack."""
    body = exc.body
    if isinstance(body, list) and body:
        body = body[0]
    if isinstance(body, dict):
        err = body.get("error", body)
        if isinstance(err, dict) and err.get("message"):
            return str(err["message"])[:300]
    return exc.message


def retry_after(exc: openai.APIStatusError) -> float | None:
    """Seconds the provider asked us to wait: Gemini writes "Please retry in 5h14m41.5s"."""
    text = str(exc.body) if exc.body else ""
    match = re.search(r"retry in ((?:\d+h)?(?:\d+m)?(?:[\d.]+s)?)", text)
    if match and match.group(1):
        parts = {unit: number for number, unit in re.findall(r"([\d.]+)([hms])", match.group(1))}
        return float(parts.get("h", 0)) * 3600 + float(parts.get("m", 0)) * 60 + float(parts.get("s", 0))
    header = exc.response.headers.get("retry-after") if exc.response is not None else None
    try:
        return float(header) if header else None
    except ValueError:
        return None


def parse_arguments(raw: str) -> tuple[dict[str, Any], str | None]:
    """Tool-call arguments string -> (dict, error)."""
    try:
        value = json.loads(raw or "{}")
    except json.JSONDecodeError:
        return {}, "arguments were not valid JSON"
    if not isinstance(value, dict):
        return {}, "arguments were not a JSON object"
    return value, None


class OpenAILLM:
    """OpenAI or any OpenAI-compatible API, streaming text and accumulating tool calls."""

    provider = "openai"

    def __init__(self, api_key: str, model: str, base_url: str | None = None, *,
                 client: openai.AsyncOpenAI | None = None) -> None:
        self.model = model
        self._client = client or openai.AsyncOpenAI(api_key=api_key, base_url=base_url, timeout=CALL_TIMEOUT, max_retries=0)
        self._send_temperature = True
        self.gemini = model.lower().startswith("gemini") or "generativelanguage" in str(self._client.base_url)

    async def complete(
        self,
        system: str,
        messages: list[Message],
        tools: list[dict[str, Any]],
        on_text: TextCallback | None = None,
    ) -> LLMResponse:
        params: dict[str, Any] = {"model": self.model, "messages": to_openai_messages(system, messages, gemini=self.gemini),
                                  "tools": to_openai_tools(tools), "stream": True}
        try:
            try:
                return await self._stream(params, on_text)
            except openai.BadRequestError as exc:
                if not (self._send_temperature and "temperature" in str(exc.message).lower()):
                    raise
                self._send_temperature = False  # this model only allows the default
                return await self._stream(params, on_text)
        except openai.AuthenticationError as exc:
            raise LLMError("The OpenAI API key was rejected. Check OPENAI_API_KEY.") from exc
        except openai.NotFoundError as exc:
            raise LLMError(f"The API doesn't know the model '{self.model}'.") from exc
        except openai.RateLimitError as exc:
            raise LLMError("The model is rate-limited right now. Try again in a moment.", retryable=True,
                           retry_after=retry_after(exc)) from exc
        except openai.BadRequestError as exc:
            text = error_text(exc)
            # This model can't read tool calls another model wrote: let the next model answer instead.
            raise LLMError(f"The model request was rejected: {text}", slow="thought_signature" in text) from exc
        except openai.APIStatusError as exc:
            raise LLMError("The model service had a problem. Try again in a moment.",
                           retryable=exc.status_code in (500, 502, 503, 504, 529)) from exc
        except openai.APITimeoutError as exc:
            raise LLMError("The model took too long to answer. Try again in a moment.", slow=True) from exc
        except openai.APIConnectionError as exc:
            raise LLMError("Couldn't reach the model service. Check OPENAI_BASE_URL and your connection.") from exc

    async def _stream(self, params: dict[str, Any], on_text: TextCallback | None) -> LLMResponse:
        if self._send_temperature:
            params = {**params, "temperature": TEMPERATURE}
        text: list[str] = []
        calls: dict[int, dict[str, str]] = {}
        finish = "stop"
        stream = await self._client.chat.completions.create(**params)
        async for chunk in stream:
            if not chunk.choices:
                continue
            choice = chunk.choices[0]
            delta = choice.delta
            if delta.content:
                text.append(delta.content)
                if on_text:
                    await on_text(delta.content)
            for tc in delta.tool_calls or []:
                slot = calls.setdefault(tc.index, {"id": "", "name": "", "arguments": "", "extra": {}})
                for key, value in (tc.model_extra or {}).items():  # e.g. Gemini's thought signature
                    if value is not None:
                        slot["extra"][key] = value
                if tc.id:
                    slot["id"] = tc.id
                if tc.function and tc.function.name:
                    slot["name"] += tc.function.name
                if tc.function and tc.function.arguments:
                    slot["arguments"] += tc.function.arguments
            if choice.finish_reason:
                finish = choice.finish_reason
        tool_calls = []
        for i in sorted(calls):
            args, error = parse_arguments(calls[i]["arguments"])
            tool_calls.append(ToolCall(id=calls[i]["id"] or f"call_{i}", name=calls[i]["name"], arguments=args,
                                       parse_error=error, extra=calls[i]["extra"] or None))
        stop = _STOP.get(finish, "end")
        if tool_calls and stop == "end":
            stop = "tool_use"
        if stop == "refusal":
            return LLMResponse(Message(role="assistant"), "refusal")
        return LLMResponse(Message(role="assistant", content="".join(text).strip(), tool_calls=tool_calls), stop)
