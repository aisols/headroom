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


class RecordingObserver:
    def __init__(self) -> None:
        self.route_counts: dict[str, int] = {}

    def record_compression(self, strategy: str, original_tokens: int, compressed_tokens: int) -> None:
        pass

    def record_router_route_counts(self, counts: dict[str, int]) -> None:
        for key, value in counts.items():
            self.route_counts[key] = self.route_counts.get(key, 0) + value


def make_router(observer: RecordingObserver | None = None) -> ContentRouter:
    return ContentRouter(
        ContentRouterConfig(
            min_section_tokens=1,
            min_chars_for_block_compression=1,
            protect_recent_reads_fraction=0.01,
        ),
        observer=observer,
    )


def large_numbered_file_read() -> str:
    return "\n".join(
        f"{i}|def important_{i}(): return {i}  # exact line {i}"
        for i in range(1, 250)
    )


def repetitive_pytest_log() -> str:
    return "\n".join(
        f"tests/test_mod_{i % 20}.py::test_case_{i} PASSED {'noise ' * 30}"
        for i in range(500)
    )


def broad_search_results() -> str:
    return "\n".join(
        f"src/module_{i % 25}.py:{i}: match_{i} {'repeated search noise ' * 20}"
        for i in range(400)
    )


def source_patch() -> str:
    return """*** Begin Patch
*** Update File: src/core/engine.py
@@
-old_value = 1
+old_value = 2
*** End Patch
""" + ("# preserve this patch exactly\n" * 100)


def openai_tool_messages(tool_name: str, args: dict, content: str, *, tail: int = 30) -> list[dict]:
    messages = [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_read",
                    "type": "function",
                    "function": {"name": tool_name, "arguments": json.dumps(args)},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_read", "content": content},
    ]
    messages.extend({"role": "user", "content": f"filler {i}"} for i in range(tail))
    return messages


def openai_two_tool_messages(read_content: str, log_content: str, *, tail: int = 30) -> list[dict]:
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
                        "arguments": json.dumps({"path": "src/core/engine.py", "offset": 120, "limit": 80}),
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
    ]
    messages.extend({"role": "user", "content": f"filler {i}"} for i in range(tail))
    return messages


def fake_compression_result(original: str, compressed: str = "COMPRESSED_LOG") -> RouterCompressionResult:
    return RouterCompressionResult(
        compressed=compressed,
        original=original,
        strategy_used=CompressionStrategy.KOMPRESS,
        routing_log=[
            RoutingDecision(
                content_type=ContentType.BUILD_OUTPUT,
                strategy=CompressionStrategy.KOMPRESS,
                original_tokens=1000,
                compressed_tokens=100,
            )
        ],
    )


def test_openai_partial_read_line_metadata_never_enters_compression(monkeypatch):
    router = make_router()

    def fail_compress(*_args, **_kwargs):
        raise AssertionError("partial file read must not enter compression")

    monkeypatch.setattr(router, "compress", fail_compress)
    content = large_numbered_file_read()
    messages = openai_tool_messages(
        "read_file",
        {"path": "src/core/engine.py", "line": 120, "limit": 80},
        content,
    )

    result = router.apply(messages, FakeTokenizer(), model_limit=1)

    assert result.messages[1]["content"] == content
    assert "router:protected:exact_context:partial_file_read" in result.transforms_applied


def test_openai_view_tool_full_file_read_never_enters_compression(monkeypatch):
    router = make_router()

    def fail_compress(*_args, **_kwargs):
        raise AssertionError("view file output must not enter compression")

    monkeypatch.setattr(router, "compress", fail_compress)
    content = large_numbered_file_read()
    messages = openai_tool_messages("view", {"path": "src/core/engine.py"}, content)

    result = router.apply(messages, FakeTokenizer(), model_limit=1)

    assert result.messages[1]["content"] == content
    assert "router:protected:exact_context:full_file_read" in result.transforms_applied


def test_anthropic_tool_result_file_read_preserves_shape_and_id(monkeypatch):
    router = make_router()

    def fail_compress(*_args, **_kwargs):
        raise AssertionError("Anthropic file read must not enter compression")

    monkeypatch.setattr(router, "compress", fail_compress)
    content = large_numbered_file_read()
    messages = [
        {
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "toolu_read",
                    "name": "read_file",
                    "input": {"path": "src/core/engine.py", "offset": 120, "limit": 80},
                }
            ],
        },
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "toolu_read", "content": content}
            ],
        },
    ]
    messages.extend({"role": "user", "content": f"filler {i}"} for i in range(30))

    result = router.apply(messages, FakeTokenizer(), model_limit=1)

    assert result.messages[0]["content"][0]["id"] == "toolu_read"
    assert result.messages[1]["content"][0]["tool_use_id"] == "toolu_read"
    assert result.messages[1]["content"][0]["content"] == content
    assert "router:protected:exact_context:partial_file_read" in result.transforms_applied


def test_pathless_apply_patch_content_never_enters_compression(monkeypatch):
    router = make_router()

    def fail_compress(*_args, **_kwargs):
        raise AssertionError("source-of-truth patch must not enter compression")

    monkeypatch.setattr(router, "compress", fail_compress)
    content = source_patch()
    messages = openai_tool_messages("OtherTool", {}, content)

    result = router.apply(messages, FakeTokenizer(), model_limit=1)

    assert result.messages[1]["content"] == content
    assert "router:protected:exact_context:diff_or_patch" in result.transforms_applied


def test_recent_bash_build_log_still_compresses(monkeypatch):
    router = make_router()
    content = repetitive_pytest_log()
    messages = openai_tool_messages("Bash", {"command": "pytest -vv"}, content, tail=0)

    def fake_compress(original: str, **_kwargs):
        assert original == content
        return fake_compression_result(original)

    monkeypatch.setattr(router, "compress", fake_compress)

    result = router.apply(messages, FakeTokenizer(), model_limit=1)

    assert result.messages[1]["content"] == "COMPRESSED_LOG"
    assert not any(t.startswith("router:protected:exact_context") for t in result.transforms_applied)
    assert any(t.startswith("router:kompress:") for t in result.transforms_applied)
    assert result.tokens_after < result.tokens_before


def test_broad_search_results_still_compress_unless_source_of_truth(monkeypatch):
    router = make_router()
    content = broad_search_results()
    messages = openai_tool_messages("Grep", {"pattern": "match_", "path": "src"}, content, tail=0)

    def fake_compress(original: str, **_kwargs):
        assert original == content
        return fake_compression_result(original, compressed="COMPRESSED_SEARCH")

    monkeypatch.setattr(router, "compress", fake_compress)

    result = router.apply(messages, FakeTokenizer(), model_limit=1)

    assert result.messages[1]["content"] == "COMPRESSED_SEARCH"
    assert not any(t.startswith("router:protected:exact_context") for t in result.transforms_applied)
    assert result.tokens_after < result.tokens_before


def test_mixed_agent_transcript_preserves_read_but_compresses_build_log(monkeypatch):
    router = make_router()
    read_content = large_numbered_file_read()
    log_content = repetitive_pytest_log()
    messages = openai_two_tool_messages(read_content, log_content)

    def fake_compress(original: str, **_kwargs):
        assert original == log_content
        assert read_content not in original
        return fake_compression_result(original)

    monkeypatch.setattr(router, "compress", fake_compress)

    result = router.apply(messages, FakeTokenizer(), model_limit=1)

    assert result.messages[1]["content"] == read_content
    assert result.messages[2]["content"] == "COMPRESSED_LOG"
    assert result.messages[0]["tool_calls"][0]["id"] == "call_read"
    assert result.messages[1]["tool_call_id"] == "call_read"
    assert result.messages[0]["tool_calls"][1]["id"] == "call_bash"
    assert result.messages[2]["tool_call_id"] == "call_bash"
    assert "router:protected:exact_context:partial_file_read" in result.transforms_applied
    assert any(t.startswith("router:kompress:") for t in result.transforms_applied)
    assert result.tokens_after < result.tokens_before


def test_protected_only_request_reports_protected_tokens_without_savings(monkeypatch):
    observer = RecordingObserver()
    router = make_router(observer)
    content = large_numbered_file_read()
    messages = openai_tool_messages(
        "read_file",
        {"path": "src/core/engine.py", "offset": 120, "limit": 80},
        content,
    )

    def fail_compress(*_args, **_kwargs):
        raise AssertionError("protected content must not enter compression")

    monkeypatch.setattr(router, "compress", fail_compress)

    result = router.apply(messages, FakeTokenizer(), model_limit=1)

    assert result.messages[1]["content"] == content
    assert result.tokens_after == result.tokens_before
    assert observer.route_counts["protected_exact_context"] == 1
    assert observer.route_counts["protected_exact_context_tokens"] > 0
    assert observer.route_counts["protected_exact_context_bytes"] == len(content.encode())
    assert observer.route_counts.get("compressed_tokens_saved", 0) == 0


def test_compressible_only_request_reports_compressed_tokens_and_savings(monkeypatch):
    observer = RecordingObserver()
    router = make_router(observer)
    content = repetitive_pytest_log()
    messages = openai_tool_messages("Bash", {"command": "pytest -vv"}, content, tail=0)

    def fake_compress(original: str, **_kwargs):
        assert original == content
        return fake_compression_result(original)

    monkeypatch.setattr(router, "compress", fake_compress)

    result = router.apply(messages, FakeTokenizer(), model_limit=1)

    assert result.messages[1]["content"] == "COMPRESSED_LOG"
    assert result.tokens_after < result.tokens_before
    assert observer.route_counts.get("protected_exact_context", 0) == 0
    assert observer.route_counts["compressed_input_tokens"] > observer.route_counts["compressed_output_tokens"]
    assert observer.route_counts["compressed_tokens_saved"] > 0
    assert observer.route_counts["compressed_input_bytes"] == len(content.encode())
    assert observer.route_counts["compressed_output_bytes"] == len(b"COMPRESSED_LOG")


def test_mixed_request_reports_protected_and_compressed_accounting(monkeypatch):
    observer = RecordingObserver()
    router = make_router(observer)
    read_content = large_numbered_file_read()
    log_content = repetitive_pytest_log()
    messages = openai_two_tool_messages(read_content, log_content)

    def fake_compress(original: str, **_kwargs):
        assert original == log_content
        return fake_compression_result(original)

    monkeypatch.setattr(router, "compress", fake_compress)

    result = router.apply(messages, FakeTokenizer(), model_limit=1)

    assert result.messages[1]["content"] == read_content
    assert result.messages[2]["content"] == "COMPRESSED_LOG"
    assert result.tokens_after < result.tokens_before
    assert observer.route_counts["protected_exact_context"] == 1
    assert observer.route_counts["protected_exact_context_tokens"] > 0
    assert observer.route_counts["compressed_tokens_saved"] > 0


def test_anthropic_mixed_tool_result_blocks_preserve_read_and_compress_log(monkeypatch):
    router = make_router()
    read_content = large_numbered_file_read()
    log_content = repetitive_pytest_log()
    messages = [
        {
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "toolu_read",
                    "name": "read_file",
                    "input": {"path": "src/core/engine.py", "offset": 120, "limit": 80},
                },
                {
                    "type": "tool_use",
                    "id": "toolu_bash",
                    "name": "Bash",
                    "input": {"command": "pytest -vv"},
                },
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

    def fake_compress(original: str, **_kwargs):
        assert original == log_content
        assert read_content not in original
        return fake_compression_result(original)

    monkeypatch.setattr(router, "compress", fake_compress)

    result = router.apply(messages, FakeTokenizer(), model_limit=1)

    blocks = result.messages[1]["content"]
    assert blocks[0]["tool_use_id"] == "toolu_read"
    assert blocks[0]["content"] == read_content
    assert blocks[1]["tool_use_id"] == "toolu_bash"
    assert blocks[1]["content"] == "COMPRESSED_LOG"
    assert "router:protected:exact_context:partial_file_read" in result.transforms_applied
    assert "router:tool_result:kompress" in result.transforms_applied
    assert result.tokens_after < result.tokens_before
