import json

import pytest

pytest.importorskip("fastapi")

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
