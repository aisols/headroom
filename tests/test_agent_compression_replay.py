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


def _file_read() -> str:
    return "\n".join(f"{i}|def important_{i}(): return {i}" for i in range(1, 260))


def _build_log() -> str:
    return "\n".join(f"tests/test_{i % 20}.py::test_{i} PASSED {'noise ' * 30}" for i in range(500))


def _search_noise() -> str:
    return "\n".join(f"src/mod_{i % 30}.py:{i}: hit {'search noise ' * 25}" for i in range(450))


def _fake_result(original: str, label: str) -> RouterCompressionResult:
    return RouterCompressionResult(
        compressed=label,
        original=original,
        strategy_used=CompressionStrategy.KOMPRESS,
        routing_log=[
            RoutingDecision(
                content_type=ContentType.BUILD_OUTPUT,
                strategy=CompressionStrategy.KOMPRESS,
                original_tokens=1200,
                compressed_tokens=120,
            )
        ],
    )


def test_realistic_agent_replay_preserves_exact_context_and_saves_tokens(monkeypatch):
    observer = RecordingObserver()
    router = ContentRouter(
        ContentRouterConfig(
            min_section_tokens=1,
            min_chars_for_block_compression=1,
            protect_recent_reads_fraction=0.01,
        ),
        observer=observer,
    )
    read_content = _file_read()
    build_log = _build_log()
    search_noise = _search_noise()

    def fake_compress(original: str, **_kwargs):
        assert read_content not in original
        if original == build_log:
            return _fake_result(original, "COMPRESSED_BUILD_LOG")
        if original == search_noise:
            return _fake_result(original, "COMPRESSED_SEARCH_NOISE")
        raise AssertionError("unexpected content reached compression")

    monkeypatch.setattr(router, "compress", fake_compress)
    messages = [
        {"role": "system", "content": "You are a coding agent. Preserve exact tool output when editing."},
        {"role": "user", "content": "Fix the bug using the exact file lines from read_file."},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_read",
                    "type": "function",
                    "function": {
                        "name": "read_file",
                        "arguments": '{"path":"src/core/engine.py","offset":120,"limit":80}',
                    },
                },
                {
                    "id": "call_pytest",
                    "type": "function",
                    "function": {"name": "Bash", "arguments": '{"command":"pytest -vv"}'},
                },
                {
                    "id": "call_search",
                    "type": "function",
                    "function": {"name": "Grep", "arguments": '{"pattern":"important","path":"src"}'},
                },
            ],
        },
        {"role": "tool", "tool_call_id": "call_read", "content": read_content},
        {"role": "tool", "tool_call_id": "call_pytest", "content": build_log},
        {"role": "tool", "tool_call_id": "call_search", "content": search_noise},
        {"role": "user", "content": "Now edit line 120 without losing the exact read_file context."},
    ]

    result = router.apply(messages, FakeTokenizer(), model_limit=1)

    assert result.messages[3]["tool_call_id"] == "call_read"
    assert result.messages[3]["content"] == read_content
    assert "120|def important_120(): return 120" in result.messages[3]["content"]
    assert result.messages[4]["tool_call_id"] == "call_pytest"
    assert result.messages[4]["content"] == "COMPRESSED_BUILD_LOG"
    assert result.messages[5]["tool_call_id"] == "call_search"
    assert result.messages[5]["content"] == "COMPRESSED_SEARCH_NOISE"
    assert result.tokens_after < result.tokens_before
    assert result.tokens_before - result.tokens_after > 0
    assert observer.route_counts["protected_exact_context"] == 1
    assert observer.route_counts["protected_exact_context_tokens"] > 0
    assert observer.route_counts["compressed_tokens_saved"] > 0
    assert "router:protected:exact_context:partial_file_read" in result.transforms_applied
