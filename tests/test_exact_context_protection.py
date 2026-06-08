import json

from headroom.transforms.content_detector import ContentType
from headroom.transforms.content_router import (
    CompressionStrategy,
    ContentRouter,
    ContentRouterConfig,
    RouterCompressionResult,
    RoutingDecision,
)


class FakeTokenizer:
    def count_text(self, text: str) -> int:
        return max(1, len(str(text)) // 4)


def _old_openai_tool_messages(tool_name: str, args: dict, content: str) -> list[dict]:
    messages = [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": tool_name, "arguments": json.dumps(args)},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": content},
    ]
    messages.extend({"role": "user", "content": f"filler {i}"} for i in range(30))
    return messages


def _router() -> ContentRouter:
    return ContentRouter(
        ContentRouterConfig(
            min_section_tokens=1,
            min_chars_for_block_compression=1,
            protect_recent_reads_fraction=0.01,
        )
    )


def _large_exact_content() -> str:
    return "\n".join(f"{i}|important exact line {i} = {'x' * 80}" for i in range(200))


def test_old_openai_read_is_protected_by_exact_context(monkeypatch):
    router = _router()

    def fail_compress(*_args, **_kwargs):
        raise AssertionError("Read content must not enter compression")

    monkeypatch.setattr(router, "compress", fail_compress)
    content = _large_exact_content()
    messages = _old_openai_tool_messages("Read", {"path": "src/foo.py"}, content)

    result = router.apply(messages, FakeTokenizer(), model_limit=1)

    assert result.messages[1]["content"] == content
    assert "router:protected:exact_context:full_file_read" in result.transforms_applied


def test_old_openai_source_of_truth_path_is_protected(monkeypatch):
    router = _router()
    monkeypatch.setattr(
        router,
        "compress",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("source-of-truth content must not enter compression")
        ),
    )
    content = _large_exact_content()
    messages = _old_openai_tool_messages("Read", {"path": "docs/project-records/phase-2.md"}, content)

    result = router.apply(messages, FakeTokenizer(), model_limit=1)

    assert result.messages[1]["content"] == content
    assert "router:protected:exact_context:source_of_truth_path" in result.transforms_applied


def test_old_openai_partial_read_is_protected(monkeypatch):
    router = _router()
    monkeypatch.setattr(
        router,
        "compress",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("partial Read content must not enter compression")
        ),
    )
    content = _large_exact_content()
    messages = _old_openai_tool_messages(
        "read_file", {"path": "src/foo.py", "offset": 100, "limit": 50}, content
    )

    result = router.apply(messages, FakeTokenizer(), model_limit=1)

    assert result.messages[1]["content"] == content
    assert "router:protected:exact_context:partial_file_read" in result.transforms_applied


def test_old_anthropic_tool_result_read_is_protected(monkeypatch):
    router = _router()
    monkeypatch.setattr(
        router,
        "compress",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("Anthropic Read tool_result must not enter compression")
        ),
    )
    content = _large_exact_content()
    messages = [
        {
            "role": "assistant",
            "content": [
                {"type": "tool_use", "id": "toolu_1", "name": "Read", "input": {"path": "PLAN.md"}}
            ],
        },
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": content}]},
    ]
    messages.extend({"role": "user", "content": f"filler {i}"} for i in range(30))

    result = router.apply(messages, FakeTokenizer(), model_limit=1)

    assert result.messages[1]["content"][0]["content"] == content
    assert "router:protected:exact_context:source_of_truth_path" in result.transforms_applied


def test_pathless_source_of_truth_tool_output_is_protected(monkeypatch):
    router = _router()
    monkeypatch.setattr(
        router,
        "compress",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("pathless source-of-truth content must not enter compression")
        ),
    )
    content = "# Plan\n\n## Phase 1\nMUST preserve exact context.\n" + ("details\n" * 200)
    messages = _old_openai_tool_messages("OtherTool", {}, content)

    result = router.apply(messages, FakeTokenizer(), model_limit=1)

    assert result.messages[1]["content"] == content
    assert "router:protected:exact_context:source_of_truth_content" in result.transforms_applied


def test_old_bash_output_still_compresses(monkeypatch):
    router = _router()
    content = "\n".join(f"pytest log line {i}: {'noise ' * 40}" for i in range(300))
    messages = _old_openai_tool_messages("Bash", {"command": "pytest -vv"}, content)

    def fake_compress(original: str, **_kwargs):
        return RouterCompressionResult(
            compressed="COMPRESSED",
            original=original,
            strategy_used=CompressionStrategy.KOMPRESS,
            routing_log=[
                RoutingDecision(
                    content_type=ContentType.BUILD_OUTPUT,
                    strategy=CompressionStrategy.KOMPRESS,
                    original_tokens=1000,
                    compressed_tokens=10,
                )
            ],
        )

    monkeypatch.setattr(router, "compress", fake_compress)

    result = router.apply(messages, FakeTokenizer(), model_limit=1)

    assert result.messages[1]["content"] == "COMPRESSED"
    assert not any(t.startswith("router:protected:exact_context") for t in result.transforms_applied)
