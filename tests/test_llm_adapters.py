"""LLM adapters: the real SDKs against mocked HTTP, checking conversion both ways.

Both SDKs run on `httpx2`, which respx can't patch, so these tests plug an
`httpx2.MockTransport` into each SDK's own HTTP client instead.
"""

from __future__ import annotations

import json
from typing import Any, Callable

import anthropic
import httpx2
import openai
import pytest

from app.llm.anthropic_llm import AnthropicLLM, to_anthropic_messages
from app.llm.base import LLMError, Message, ToolCall
from app.llm.openai_llm import OpenAILLM, to_openai_messages

TOOLS = [{"name": "list_bookings", "description": "List bookings.",
          "parameters": {"type": "object", "properties": {"start_date": {"type": "string"}}, "required": ["start_date"]}}]

HISTORY = [
    Message(role="user", content="What's on tomorrow?"),
    Message(role="assistant", content="Checking.", tool_calls=[
        ToolCall(id="t1", name="list_bookings", arguments={"start_date": "2026-12-15"}),
        ToolCall(id="t2", name="get_event_types", arguments={}),
    ]),
    Message(role="tool", content='{"count":1}', tool_call_id="t1"),
    Message(role="tool", content='{"error":"boom"}', tool_call_id="t2", is_error=True),
]


class Recorder:
    """A mock transport handler that records requests and replays canned responses."""

    def __init__(self, *responses: httpx2.Response) -> None:
        self.responses = list(responses)
        self.requests: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        return self.responses.pop(0)

    def body(self, i: int = -1) -> dict[str, Any]:
        return json.loads(self.requests[i].content)


def sse(events: list[tuple[str | None, dict[str, Any] | str]]) -> httpx2.Response:
    lines = []
    for name, data in events:
        if name:
            lines.append(f"event: {name}")
        lines.append(f"data: {data if isinstance(data, str) else json.dumps(data)}")
        lines.append("")
    return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content="\n".join(lines).encode())


async def collect(llm: Any, messages: list[Message]) -> tuple[Any, list[str]]:
    deltas: list[str] = []

    async def on_text(d: str) -> None:
        deltas.append(d)

    return await llm.complete("SYSTEM", messages, TOOLS, on_text), deltas


# ---------------------------------------------------------------- Anthropic


def anthropic_llm(recorder: Recorder) -> AnthropicLLM:
    http = anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(recorder))
    client = anthropic.AsyncAnthropic(api_key="test-key", http_client=http, max_retries=0)
    return AnthropicLLM("test-key", "claude-sonnet-5-5", client=client)


def anthropic_stream() -> httpx2.Response:
    def block(i: int, start: dict, deltas: list[dict]) -> list:
        return ([("content_block_start", {"type": "content_block_start", "index": i, "content_block": start})]
                + [("content_block_delta", {"type": "content_block_delta", "index": i, "delta": d}) for d in deltas]
                + [("content_block_stop", {"type": "content_block_stop", "index": i})])

    return sse(
        [("message_start", {"type": "message_start", "message": {
            "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-sonnet-5-5", "content": [],
            "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 10, "output_tokens": 1}}})]
        + block(0, {"type": "thinking", "thinking": "", "signature": ""}, [{"type": "signature_delta", "signature": "sig-123"}])
        + block(1, {"type": "text", "text": ""}, [{"type": "text_delta", "text": "Checking "},
                                                  {"type": "text_delta", "text": "tomorrow."}])
        + block(2, {"type": "tool_use", "id": "toolu_1", "name": "list_bookings", "input": {}},
                [{"type": "input_json_delta", "partial_json": '{"start_date": '},
                 {"type": "input_json_delta", "partial_json": '"2026-12-15"}'}])
        + [("message_delta", {"type": "message_delta", "delta": {"stop_reason": "tool_use", "stop_sequence": None},
                              "usage": {"output_tokens": 30}}),
           ("message_stop", {"type": "message_stop"})])


async def test_anthropic_request_shape() -> None:
    rec = Recorder(anthropic_stream())
    await collect(anthropic_llm(rec), HISTORY)
    req = rec.requests[0]
    assert req.url.path == "/v1/messages"
    betas = req.headers["anthropic-beta"]
    assert "thinking-binding-controls-2026-08-01" in betas and "server-side-fallback-2026-07-01" in betas
    body = rec.body()
    assert body["model"] == "claude-sonnet-5-5" and body["stream"] is True and body["system"] == "SYSTEM"
    assert "temperature" not in body  # Sonnet 5.5 rejects non-default sampling
    assert body["thinking"] == {"type": "adaptive", "block_binding": {"prefix_mismatch_behavior": "drop_block"}}
    assert body["output_config"] == {"effort": "low"} and body["fallbacks"] == "default"
    assert body["tools"][0] == {"name": "list_bookings", "description": "List bookings.",
                                "input_schema": TOOLS[0]["parameters"], "eager_input_streaming": True}


async def test_anthropic_converts_history_to_blocks() -> None:
    msgs = to_anthropic_messages(HISTORY)
    assert [m["role"] for m in msgs] == ["user", "assistant", "user"]
    assert msgs[1]["content"] == [
        {"type": "text", "text": "Checking."},
        {"type": "tool_use", "id": "t1", "name": "list_bookings", "input": {"start_date": "2026-12-15"}},
        {"type": "tool_use", "id": "t2", "name": "get_event_types", "input": {}},
    ]
    assert msgs[2]["content"] == [  # both results in one user message
        {"type": "tool_result", "tool_use_id": "t1", "content": '{"count":1}'},
        {"type": "tool_result", "tool_use_id": "t2", "content": '{"error":"boom"}', "is_error": True},
    ]


async def test_anthropic_parses_stream_and_replays_thinking() -> None:
    rec = Recorder(anthropic_stream(), anthropic_stream())
    llm = anthropic_llm(rec)
    resp, deltas = await collect(llm, [Message(role="user", content="What's on tomorrow?")])
    assert deltas == ["Checking ", "tomorrow."]
    assert resp.stop_reason == "tool_use"
    msg = resp.message
    assert msg.content == "Checking tomorrow."
    assert msg.tool_calls == [ToolCall(id="toolu_1", name="list_bookings", arguments={"start_date": "2026-12-15"})]

    history = [Message(role="user", content="What's on tomorrow?"), msg,
               Message(role="tool", content="{}", tool_call_id="toolu_1")]
    await collect(llm, history)
    replayed = rec.body()["messages"][1]["content"]
    assert replayed[0] == {"type": "thinking", "thinking": "", "signature": "sig-123"}  # unchanged
    assert replayed[2]["type"] == "tool_use" and replayed[2]["input"] == {"start_date": "2026-12-15"}


async def test_anthropic_refusal() -> None:
    rec = Recorder(sse([
        ("message_start", {"type": "message_start", "message": {
            "id": "m", "type": "message", "role": "assistant", "model": "claude-sonnet-5-5", "content": [],
            "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}}}),
        ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "refusal", "stop_sequence": None},
                           "usage": {"output_tokens": 1}}),
        ("message_stop", {"type": "message_stop"}),
    ]))
    resp, _ = await collect(anthropic_llm(rec), [Message(role="user", content="hi")])
    assert resp.stop_reason == "refusal" and resp.message.raw is None


@pytest.mark.parametrize("status, body, needle", [
    (401, {"type": "error", "error": {"type": "authentication_error", "message": "bad key"}}, "API key"),
    (400, {"type": "error", "error": {"type": "invalid_request_error", "message": "Your credit balance is too low"}}, "out of credits"),
    (529, {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}, "had a problem"),
])
async def test_anthropic_errors_become_llm_errors(status: int, body: dict, needle: str) -> None:
    rec = Recorder(httpx2.Response(status, json=body))
    with pytest.raises(LLMError, match=needle):
        await collect(anthropic_llm(rec), [Message(role="user", content="hi")])


# ---------------------------------------------------------------- OpenAI


def openai_llm(recorder: Recorder, base_url: str | None = None) -> OpenAILLM:
    http = openai.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(recorder))
    client = openai.AsyncOpenAI(api_key="test-key", base_url=base_url, http_client=http, max_retries=0)
    return OpenAILLM("test-key", "gpt-6.1-terra", client=client)


def chunk(delta: dict[str, Any], finish: str | None = None) -> tuple[None, dict[str, Any]]:
    return (None, {"id": "c1", "object": "chat.completion.chunk", "created": 1, "model": "gpt-6.1-terra",
                   "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]})


def openai_stream() -> httpx2.Response:
    return sse([
        chunk({"role": "assistant", "content": "Checking "}),
        chunk({"content": "tomorrow."}),
        chunk({"tool_calls": [{"index": 0, "id": "call_1", "type": "function",
                               "function": {"name": "list_bookings", "arguments": ""}}]}),
        chunk({"tool_calls": [{"index": 0, "function": {"arguments": '{"start_date":'}}]}),
        chunk({"tool_calls": [{"index": 0, "function": {"arguments": ' "2026-12-15"}'}}]}),
        chunk({}, "tool_calls"),
        (None, "[DONE]"),
    ])


async def test_openai_request_and_parse() -> None:
    rec = Recorder(openai_stream())
    resp, deltas = await collect(openai_llm(rec), HISTORY)
    body = rec.body()
    assert rec.requests[0].url.path.endswith("/chat/completions")
    assert body["temperature"] == 0.3 and body["stream"] is True
    assert body["tools"][0] == {"type": "function", "function": {
        "name": "list_bookings", "description": "List bookings.", "parameters": TOOLS[0]["parameters"]}}
    assert deltas == ["Checking ", "tomorrow."]
    assert resp.stop_reason == "tool_use"
    assert resp.message.tool_calls == [ToolCall(id="call_1", name="list_bookings", arguments={"start_date": "2026-12-15"})]


def test_openai_converts_history() -> None:
    msgs = to_openai_messages("SYSTEM", HISTORY)
    assert msgs[0] == {"role": "system", "content": "SYSTEM"}
    assert msgs[2]["tool_calls"][0] == {"id": "t1", "type": "function",
                                        "function": {"name": "list_bookings", "arguments": '{"start_date": "2026-12-15"}'}}
    assert msgs[3] == {"role": "tool", "tool_call_id": "t1", "content": '{"count":1}'}
    assert msgs[4] == {"role": "tool", "tool_call_id": "t2", "content": '{"error":"boom"}'}


async def test_openai_drops_temperature_when_rejected() -> None:
    rejected = httpx2.Response(400, json={"error": {"message": "Unsupported value: 'temperature' does not support 0.3",
                                                    "type": "invalid_request_error"}})
    rec = Recorder(rejected, openai_stream(), openai_stream())
    llm = openai_llm(rec)
    await collect(llm, [Message(role="user", content="hi")])
    await collect(llm, [Message(role="user", content="hi")])
    assert "temperature" in rec.body(0) and "temperature" not in rec.body(1) and "temperature" not in rec.body(2)


async def test_openai_compatible_base_url_and_bad_json() -> None:
    rec = Recorder(sse([
        chunk({"tool_calls": [{"index": 0, "id": "c", "type": "function",
                               "function": {"name": "list_bookings", "arguments": "{not json"}}]}),
        chunk({}, "tool_calls"), (None, "[DONE]")]))
    resp, _ = await collect(openai_llm(rec, base_url="https://api.groq.com/openai/v1"), [Message(role="user", content="x")])
    assert rec.requests[0].url.host == "api.groq.com"
    assert resp.message.tool_calls[0].parse_error == "arguments were not valid JSON"


async def test_openai_auth_error() -> None:
    rec = Recorder(httpx2.Response(401, json={"error": {"message": "bad key", "type": "invalid_request_error"}}))
    with pytest.raises(LLMError, match="OPENAI_API_KEY"):
        await collect(openai_llm(rec), [Message(role="user", content="hi")])


async def test_gemini_thought_signature_is_sent_back() -> None:
    """Gemini's OpenAI-compatible API returns a thought signature on each tool call and rejects
    the next request with a 400 unless it comes back unchanged."""
    signature = {"google": {"thought_signature": "sig=="}}
    rec = Recorder(sse([
        chunk({"tool_calls": [{"index": 0, "id": "g1", "type": "function", "extra_content": signature,
                               "function": {"name": "list_bookings", "arguments": '{"start_date": "2026-12-15"}'}}]}),
        chunk({}, "tool_calls"), (None, "[DONE]")]), openai_stream())
    llm = openai_llm(rec, base_url="https://generativelanguage.googleapis.com/v1beta/openai/")
    first, _ = await collect(llm, [Message(role="user", content="tomorrow?")])
    assert first.message.tool_calls[0].extra == {"extra_content": signature}
    history = [Message(role="user", content="tomorrow?"), first.message,
               Message(role="tool", content="{}", tool_call_id="g1")]
    await collect(llm, history)
    sent = rec.body(1)["messages"][2]["tool_calls"][0]
    assert sent["extra_content"] == signature and sent["id"] == "g1"


async def test_gemini_tool_call_without_signature_gets_the_placeholder() -> None:
    """A tool call written by another model (a fallback) has no signature; Gemini 3 rejects the
    request unless every earlier call carries one, so the documented placeholder is added."""
    rec = Recorder(openai_stream())
    llm = openai_llm(rec, base_url="https://generativelanguage.googleapis.com/v1beta/openai/")
    await collect(llm, HISTORY)
    calls = rec.body(0)["messages"][2]["tool_calls"]
    assert all(c["extra_content"] == {"google": {"thought_signature": "skip_thought_signature_validator"}}
               for c in calls)
    assert "extra_content" not in to_openai_messages("S", HISTORY)[2]["tool_calls"][0]  # other providers: untouched


async def test_signature_rejection_moves_on_to_the_next_model() -> None:
    body = [{"error": {"code": 400, "message": "Function call is missing a thought_signature in functionCall parts.",
                       "status": "INVALID_ARGUMENT"}}]
    rec = Recorder(httpx2.Response(400, json=body))
    with pytest.raises(LLMError) as info:
        await collect(openai_llm(rec), [Message(role="user", content="hi")])
    assert info.value.slow and info.value.retryable


async def test_gemini_daily_quota_says_how_long_to_wait() -> None:
    body = [{"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message":
                       "Generate content requests per day limit exceeded on Free Tier.\nPlease retry in 5h14m41.59s."}}]
    with pytest.raises(LLMError) as info:
        await collect(openai_llm(Recorder(httpx2.Response(429, json=body))), [Message(role="user", content="hi")])
    assert info.value.retryable and info.value.retry_after == pytest.approx(5 * 3600 + 14 * 60 + 41.59)
    body[0]["error"]["message"] = "Per-minute limit. Please retry in 41.5s."
    with pytest.raises(LLMError) as info:
        await collect(openai_llm(Recorder(httpx2.Response(429, json=body))), [Message(role="user", content="hi")])
    assert info.value.retry_after == pytest.approx(41.5)


async def test_gemini_error_list_is_unwrapped() -> None:
    rec = Recorder(httpx2.Response(400, json=[{"error": {"code": 400, "message": "Function call is missing a thought_signature",
                                                         "status": "INVALID_ARGUMENT"}}]))
    with pytest.raises(LLMError, match="missing a thought_signature"):
        await collect(openai_llm(rec), [Message(role="user", content="hi")])


async def test_openai_rate_limit_and_timeout_are_marked_for_the_fallback() -> None:
    rec = Recorder(httpx2.Response(429, json={"error": {"message": "quota", "type": "rate_limit_error"}}))
    with pytest.raises(LLMError) as busy:
        await collect(openai_llm(rec), [Message(role="user", content="hi")])
    assert busy.value.retryable and not busy.value.slow

    def hang(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ReadTimeout("no bytes", request=request)

    with pytest.raises(LLMError, match="too long") as slow:
        await collect(openai_llm(hang), [Message(role="user", content="hi")])  # type: ignore[arg-type]
    assert slow.value.slow and slow.value.retryable
