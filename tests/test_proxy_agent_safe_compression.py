import json
from types import SimpleNamespace

import httpx
import pytest

pytest.importorskip("fastapi")

from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient

from headroom.proxy.server import ProxyConfig, create_app
from headroom.transforms.content_detector import ContentType
from headroom.transforms.content_router import (
    CompressionStrategy,
    ContentRouter,
    RouterCompressionResult,
    RoutingDecision,
)


def _file_read() -> str:
    return "\n".join(f"{i}|critical source line {i} = {i}" for i in range(1, 220))


def _build_log() -> str:
    return "\n".join(f"tests/test_{i % 10}.py::test_{i} PASSED {'noise ' * 25}" for i in range(300))


def _fake_result(original: str) -> RouterCompressionResult:
    return RouterCompressionResult(
        compressed="COMPRESSED_LOG",
        original=original,
        strategy_used=CompressionStrategy.KOMPRESS,
        routing_log=[
            RoutingDecision(
                content_type=ContentType.BUILD_OUTPUT,
                strategy=CompressionStrategy.KOMPRESS,
                original_tokens=900,
                compressed_tokens=90,
            )
        ],
    )


def _client():
    return TestClient(
        create_app(
            ProxyConfig(
                optimize=True,
                cache_enabled=False,
                rate_limit_enabled=False,
                cost_tracking_enabled=False,
            )
        )
    )


def _app_and_proxy(*, mode: str = "token"):
    app = create_app(
        ProxyConfig(
            optimize=True,
            mode=mode,
            cache_enabled=False,
            rate_limit_enabled=False,
            cost_tracking_enabled=False,
            log_requests=False,
            ccr_inject_tool=False,
            ccr_handle_responses=False,
            ccr_context_tracking=False,
            image_optimize=False,
        )
    )
    return app, app.state.proxy


class _FakePrefixTracker:
    def __init__(self) -> None:
        self._frozen_count = 0
        self._cached_token_count = 0
        self._last_original_messages: list[dict] = []
        self._last_forwarded_messages: list[dict] = []

    def get_frozen_message_count(self) -> int:
        return self._frozen_count

    def get_last_original_messages(self):  # noqa: ANN201
        return self._last_original_messages.copy()

    def get_last_forwarded_messages(self):  # noqa: ANN201
        return self._last_forwarded_messages.copy()

    def update_from_response(self, **kwargs):  # noqa: ANN003
        self._last_original_messages = kwargs.get("original_messages", kwargs.get("messages", [])).copy()
        self._last_forwarded_messages = kwargs.get("messages", []).copy()


def _openai_ok_response(prompt_tokens: int = 20) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl_agent_safe",
            "object": "chat.completion",
            "model": "gpt-4o",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "ok"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": 3,
                "total_tokens": prompt_tokens + 3,
            },
        },
    )


def _anthropic_ok_response(input_tokens: int = 20) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "msg_agent_safe",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "text", "text": "ok"}],
            "usage": {
                "input_tokens": input_tokens,
                "output_tokens": 3,
                "cache_read_input_tokens": 0,
                "cache_creation_input_tokens": 0,
            },
        },
    )


def test_openai_agent_request_preserves_tool_id_and_read_while_compressing_log(monkeypatch):
    read_content = _file_read()
    log_content = _build_log()

    def fake_compress(self, original: str, **_kwargs):
        assert original == log_content
        assert read_content not in original
        return _fake_result(original)

    monkeypatch.setattr(ContentRouter, "compress", fake_compress)
    messages = [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_read",
                    "type": "function",
                    "function": {
                        "name": "read_file",
                        "arguments": json.dumps({"path": "src/core/engine.py", "offset": 50, "limit": 80}),
                    },
                },
                {
                    "id": "call_bash",
                    "type": "function",
                    "function": {"name": "Bash", "arguments": json.dumps({"command": "pytest -vv"})},
                },
            ],
        },
        {"role": "tool", "tool_call_id": "call_read", "content": read_content},
        {"role": "tool", "tool_call_id": "call_bash", "content": log_content},
    ]

    with _client() as client:
        response = client.post("/v1/compress", json={"model": "gpt-4", "messages": messages})

    assert response.status_code == 200
    data = response.json()
    assert data["messages"][0]["tool_calls"][0]["id"] == "call_read"
    assert data["messages"][1]["tool_call_id"] == "call_read"
    assert data["messages"][1]["content"] == read_content
    assert data["messages"][0]["tool_calls"][1]["id"] == "call_bash"
    assert data["messages"][2]["tool_call_id"] == "call_bash"
    assert data["messages"][2]["content"] == "COMPRESSED_LOG"
    assert data["tokens_saved"] > 0
    assert "router:protected:exact_context:partial_file_read" in data["transforms_applied"]


def test_anthropic_agent_request_preserves_tool_result_shape_and_compresses_log(monkeypatch):
    read_content = _file_read()
    log_content = _build_log()

    def fake_compress(self, original: str, **_kwargs):
        assert original == log_content
        assert read_content not in original
        return _fake_result(original)

    monkeypatch.setattr(ContentRouter, "compress", fake_compress)
    messages = [
        {
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "toolu_read",
                    "name": "read_file",
                    "input": {"path": "src/core/engine.py", "offset": 50, "limit": 80},
                },
                {"type": "tool_use", "id": "toolu_bash", "name": "Bash", "input": {"command": "pytest -vv"}},
            ],
        },
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "toolu_read", "content": read_content},
                {"type": "tool_result", "tool_use_id": "toolu_bash", "content": log_content},
            ],
        },
    ]

    with _client() as client:
        response = client.post("/v1/compress", json={"model": "claude-3-5-sonnet-latest", "messages": messages})

    assert response.status_code == 200
    data = response.json()
    blocks = data["messages"][1]["content"]
    assert data["messages"][0]["content"][0]["id"] == "toolu_read"
    assert blocks[0]["tool_use_id"] == "toolu_read"
    assert blocks[0]["content"] == read_content
    assert blocks[1]["tool_use_id"] == "toolu_bash"
    assert blocks[1]["content"] == "COMPRESSED_LOG"
    assert data["tokens_after"] <= data["tokens_before"]
    assert "router:protected:exact_context:partial_file_read" in data["transforms_applied"]


def test_openai_chat_handler_forwards_agent_safe_compressed_body(monkeypatch):
    read_content = _file_read()
    log_content = _build_log()
    captured: dict[str, object] = {}

    async def noop_auth(headers, *, url):  # noqa: ANN001
        return headers

    def fake_compress(self, original: str, **_kwargs):
        assert original == log_content
        assert read_content not in original
        return _fake_result(original)

    async def fake_retry(method, url, headers, body, **kwargs):  # noqa: ANN001
        captured["method"] = method
        captured["url"] = url
        captured["body"] = body
        return _openai_ok_response(prompt_tokens=42)

    monkeypatch.setattr("headroom.proxy.handlers.openai.apply_copilot_api_auth", noop_auth)
    monkeypatch.setattr(ContentRouter, "compress", fake_compress)
    app, proxy = _app_and_proxy()
    proxy._retry_request = fake_retry

    messages = [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_read",
                    "type": "function",
                    "function": {
                        "name": "read_file",
                        "arguments": json.dumps({"path": "src/core/engine.py", "offset": 50, "limit": 80}),
                    },
                },
                {
                    "id": "call_bash",
                    "type": "function",
                    "function": {"name": "Bash", "arguments": json.dumps({"command": "pytest -vv"})},
                },
            ],
        },
        {"role": "tool", "tool_call_id": "call_read", "content": read_content},
        {"role": "tool", "tool_call_id": "call_bash", "content": log_content},
    ]

    with TestClient(app) as client:
        response = client.post(
            "/v1/chat/completions",
            headers={"authorization": "Bearer sk-test"},
            json={"model": "gpt-4o", "messages": messages},
        )

    assert response.status_code == 200, response.text
    sent = captured["body"]
    assert isinstance(sent, dict)
    assert captured["url"].endswith("/v1/chat/completions")
    assert sent["messages"][0]["tool_calls"][0]["id"] == "call_read"
    assert sent["messages"][1]["tool_call_id"] == "call_read"
    assert sent["messages"][1]["content"] == read_content
    assert sent["messages"][2]["tool_call_id"] == "call_bash"
    assert sent["messages"][2]["content"] == "COMPRESSED_LOG"
    assert "router:protected:exact_context:partial_file_read" in response.headers[
        "x-headroom-transforms"
    ]
    assert int(response.headers["x-headroom-tokens-saved"]) > 0


def test_openai_chat_streaming_handler_compresses_before_stream_handoff(monkeypatch):
    read_content = _file_read()
    log_content = _build_log()
    captured: dict[str, object] = {}

    def fake_compress(self, original: str, **_kwargs):
        assert original == log_content
        assert read_content not in original
        return _fake_result(original)

    async def fake_stream_response(
        url,
        headers,
        body,
        provider,
        model,
        request_id,
        original_tokens,
        optimized_tokens,
        tokens_saved,
        transforms_applied,
        tags,
        optimization_latency,
        **kwargs,
    ):  # noqa: ANN001
        captured["url"] = url
        captured["body"] = body
        captured["provider"] = provider
        captured["tokens_saved"] = tokens_saved
        captured["transforms_applied"] = transforms_applied
        return StreamingResponse(iter([b"data: [DONE]\\n\\n"]), media_type="text/event-stream")

    monkeypatch.setattr(ContentRouter, "compress", fake_compress)
    app, proxy = _app_and_proxy()
    proxy._stream_response = fake_stream_response

    with TestClient(app) as client:
        with client.stream(
            "POST",
            "/v1/chat/completions",
            headers={"authorization": "Bearer sk-test"},
            json={
                "model": "gpt-4o",
                "stream": True,
                "messages": [
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_read",
                                "type": "function",
                                "function": {
                                    "name": "read_file",
                                    "arguments": json.dumps(
                                        {"path": "src/core/engine.py", "offset": 50, "limit": 80}
                                    ),
                                },
                            },
                            {
                                "id": "call_bash",
                                "type": "function",
                                "function": {
                                    "name": "Bash",
                                    "arguments": json.dumps({"command": "pytest -vv"}),
                                },
                            },
                        ],
                    },
                    {"role": "tool", "tool_call_id": "call_read", "content": read_content},
                    {"role": "tool", "tool_call_id": "call_bash", "content": log_content},
                ],
            },
        ) as response:
            assert response.status_code == 200
            assert b"data: [DONE]" in b"".join(response.iter_bytes())

    sent = captured["body"]
    assert isinstance(sent, dict)
    assert captured["provider"] == "openai"
    assert sent["stream_options"] == {"include_usage": True}
    assert sent["messages"][1]["content"] == read_content
    assert sent["messages"][2]["content"] == "COMPRESSED_LOG"
    assert captured["tokens_saved"] > 0
    assert "router:protected:exact_context:partial_file_read" in captured["transforms_applied"]


def test_anthropic_messages_handler_forwards_valid_agent_safe_body(monkeypatch):
    read_content = _file_read()
    log_content = _build_log()
    captured: dict[str, object] = {}

    def fake_compress(self, original: str, **_kwargs):
        assert original == log_content
        assert read_content not in original
        return _fake_result(original)

    async def fake_retry(method, url, headers, body, **kwargs):  # noqa: ANN001
        captured["method"] = method
        captured["url"] = url
        captured["body"] = body
        return _anthropic_ok_response(input_tokens=42)

    monkeypatch.setattr(ContentRouter, "compress", fake_compress)
    app, proxy = _app_and_proxy()
    proxy._retry_request = fake_retry

    messages = [
        {
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "toolu_read",
                    "name": "read_file",
                    "input": {"path": "src/core/engine.py", "offset": 50, "limit": 80},
                },
                {"type": "tool_use", "id": "toolu_bash", "name": "Bash", "input": {"command": "pytest -vv"}},
            ],
        },
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "toolu_read", "content": read_content},
                {"type": "tool_result", "tool_use_id": "toolu_bash", "content": log_content},
            ],
        },
    ]

    with TestClient(app) as client:
        response = client.post(
            "/v1/messages",
            headers={"x-api-key": "test-key", "anthropic-version": "2023-06-01"},
            json={"model": "claude-sonnet-4-6", "max_tokens": 32, "messages": messages},
        )

    assert response.status_code == 200, response.text
    sent = captured["body"]
    assert isinstance(sent, dict)
    blocks = sent["messages"][1]["content"]
    assert captured["url"].endswith("/v1/messages")
    assert sent["messages"][0]["content"][0]["id"] == "toolu_read"
    assert blocks[0]["tool_use_id"] == "toolu_read"
    assert blocks[0]["content"] == read_content
    assert blocks[1]["tool_use_id"] == "toolu_bash"
    assert blocks[1]["content"] == "COMPRESSED_LOG"


def test_anthropic_cache_delta_keeps_forwarded_exact_prefix_and_compresses_only_new_suffix():
    read_content = _file_read()
    log_content = _build_log()
    captured = {"calls": []}
    app, proxy = _app_and_proxy(mode="cache")

    tracker = _FakePrefixTracker()
    tracker._last_original_messages = [
        {
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "toolu_read",
                    "name": "read_file",
                    "input": {"path": "src/core/engine.py", "offset": 50, "limit": 80},
                }
            ],
        },
        {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "toolu_read", "content": read_content}],
        },
    ]
    tracker._last_forwarded_messages = [
        {
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "toolu_read",
                    "name": "read_file",
                    "input": {"path": "src/core/engine.py", "offset": 50, "limit": 80},
                }
            ],
        },
        {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "toolu_read", "content": read_content}],
        },
    ]
    proxy.session_tracker_store.compute_session_id = lambda request, model, messages: "agent-safe-cache"
    proxy.session_tracker_store.get_or_create = lambda session_id, provider: tracker

    def fake_apply(**kwargs):
        captured["calls"].append(kwargs["messages"])
        assert kwargs["messages"] == [
            {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_bash",
                        "name": "Bash",
                        "input": {"command": "pytest -vv"},
                    }
                ],
            },
            {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "toolu_bash", "content": log_content}],
            },
        ]
        return SimpleNamespace(
            messages=[
                kwargs["messages"][0],
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "toolu_bash",
                            "content": "COMPRESSED_LOG",
                        }
                    ],
                },
            ],
            transforms_applied=["router:tool_result:kompress"],
            timing={},
            tokens_before=1000,
            tokens_after=100,
            waste_signals=None,
        )

    async def fake_retry(method, url, headers, body, **kwargs):  # noqa: ANN001
        captured["body"] = body
        return _anthropic_ok_response(input_tokens=100)

    proxy.anthropic_pipeline.apply = fake_apply
    proxy._retry_request = fake_retry

    with TestClient(app) as client:
        response = client.post(
            "/v1/messages",
            headers={"x-api-key": "test-key", "anthropic-version": "2023-06-01"},
            json={
                "model": "claude-sonnet-4-6",
                "max_tokens": 32,
                "messages": tracker._last_original_messages
                + [
                    {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "toolu_bash",
                                "name": "Bash",
                                "input": {"command": "pytest -vv"},
                            }
                        ],
                    },
                    {
                        "role": "user",
                        "content": [
                            {"type": "tool_result", "tool_use_id": "toolu_bash", "content": log_content}
                        ],
                    },
                ],
            },
        )

    assert response.status_code == 200, response.text
    assert len(captured["calls"]) == 1
    sent = captured["body"]
    assert isinstance(sent, dict)
    assert sent["messages"][1]["content"][0]["content"] == read_content
    assert sent["messages"][3]["content"][0]["content"] == "COMPRESSED_LOG"
