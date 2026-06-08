# Agent-Safe Compression Mode Implementation Plan

> **For Hermes:** Use subagent-driven-development skill to implement this plan task-by-task. Do not implement usage-estimation endpoints, stats-only modes, passthrough-with-accounting modes, or other no-compression proxy paths in this slice.

**Goal:** Improve Headroom proxy compression mode so coding agents keep working correctly while Headroom still produces positive context-compression savings.

**Architecture:** Keep the proxy in its existing compression path and make the compressor more selective. Protect exact, instruction-critical, schema-critical, and recent working-context payloads from destructive compression; continue compressing high-volume low-risk material such as build logs, repetitive command output, search result noise, and old bulky observations. Track protected-vs-compressed bytes/tokens so we can prove the change preserves agent safety and still saves tokens.

**Tech Stack:** Python 3.12, FastAPI proxy handlers, `headroom.transforms.content_router`, `headroom.transforms.exact_context_policy`, existing tokenizer/cost/proxy statistics, pytest via `uv run --extra proxy --with pytest pytest ...`.

---

## Scope for this session

### In scope

- Compression-mode behavior only.
- Safer routing decisions inside the existing compression pipeline.
- Regression tests that model real agent traffic and failure modes.
- Metrics/debug fields that explain why content was protected or compressed.
- Validation that token savings remain positive on compressible traffic.

### Explicitly out of scope

- `POST /v1/usage/estimate` or any token-estimate-only endpoint.
- `x-headroom-mode: stats` or any no-compression accounting mode.
- Separate stats endpoint without compression.
- Cost-only simulation features.
- New public API surfaces unless they directly support debugging the compression path.

### Current branch note

Current branch is `share/exact-context-protection` and currently contains:

- `2f877c1b Protect exact context from compression`
- `f18c8451 Add usage estimate endpoint`

Because `f18c8451` is now explicitly deferred, start the next implementation session from a clean compression-focused base:

Option A, preferred:

```bash
git checkout share/exact-context-protection
git checkout -b compression/agent-safe 2f877c1b
```

Option B, if continuing on the current branch:

```bash
git revert f18c8451
```

Do not mix the usage-estimate endpoint work into the compression safety PR.

---

## Current relevant files

Likely production files:

- `headroom/transforms/exact_context_policy.py`
  - Classifies exact/source-of-truth content that must not be compressed.
- `headroom/transforms/content_router.py`
  - Applies compression/protection decisions to message content.
- `headroom/transforms/compression_units.py`
  - Unit-level compression helpers and provider slot preservation.
- `headroom/transforms/smart_crusher.py`
  - SmartCrusher behavior and CCR metadata.
- `headroom/proxy/handlers/anthropic.py`
  - Anthropic `/v1/messages` compression flow, cache-delta flow, outcome recording.
- `headroom/proxy/handlers/openai.py`
  - OpenAI chat/responses compression flow.
- `headroom/proxy/outcome.py`
  - RequestOutcome fields used for savings/statistics.
- `headroom/proxy/cost.py`
  - Token/cost stats and `tokens_saved` reporting.
- `headroom/proxy/prometheus_metrics.py`
  - Optional counters/histograms for compression decisions.

Existing tests to keep green:

- `tests/test_exact_context_protection.py`
- `tests/test_proxy_compress_endpoint.py`
- `tests/test_token_headroom_mode.py`
- `tests/test_tag_protection_integration.py`
- `tests/test_transforms_content_router.py`
- `tests/test_transforms/test_content_router.py`
- `tests/test_transforms/test_smart_crusher_lossless_default.py`
- `tests/test_proxy_passthrough_integration.py`
- `tests/test_request_outcome.py`

---

## Acceptance criteria

1. Agent-critical content is byte-faithfully preserved:
   - full file reads;
   - partial file reads with line numbers/offsets;
   - patches/diffs/plans/specs/schemas;
   - tool outputs that are source of truth for the next action;
   - recent user instructions and recent assistant/tool exchange needed for tool-call continuity.

2. Compressible noise is still compressed:
   - long build/test logs;
   - repetitive shell output;
   - broad search results;
   - old non-source-of-truth observations;
   - duplicated boilerplate.

3. The router exposes enough decision evidence in tests/logs/stats to explain:
   - protected token count;
   - compressed token count;
   - reason labels, e.g. `exact_context:partial_file_read`, `agent_safety:recent_tool_result`, `compressible:build_output`.

4. Existing proxy behavior remains compatible with agents:
   - Anthropic `/v1/messages` requests forward valid message shapes;
   - OpenAI chat/responses requests preserve tool-call IDs and slot ordering;
   - streaming/non-streaming paths still work;
   - cache-delta path does not re-compress already-forwarded historical bytes incorrectly.

5. Token savings remain positive for representative compressible traffic.

---

## Plan

### Task 1: Start from a clean compression-focused branch

**Objective:** Prevent the deferred estimate/stats-only work from contaminating the compression PR.

**Files:** none.

**Steps:**

1. Check current branch and cleanliness:

```bash
git status --short --branch
```

Expected: current branch known; only acceptable untracked local files are `.codegraph/` and `AGENTS.md`.

2. Create a focused branch from the exact-context commit:

```bash
git checkout -b compression/agent-safe 2f877c1b
```

3. Verify deferred endpoint files are absent from the branch:

```bash
git log --oneline -3
python3 - <<'PY'
from pathlib import Path
for p in [
    'headroom/proxy/usage_estimator.py',
    'tests/test_proxy_usage_estimate_endpoint.py',
]:
    print(p, Path(p).exists())
PY
```

Expected: no `Add usage estimate endpoint` commit in `git log`; both files should be absent unless they existed before `f18c8451`.

**Commit:** none, branch setup only.

---

### Task 2: Add an agent-safety fixture file

**Objective:** Create reusable representative agent transcripts for routing tests.

**Files:**

- Create: `tests/fixtures/agent_compression_cases.py` or add helper functions to `tests/test_agent_safe_compression.py`.

**Test data to include:**

1. Exact file read:

```python
def large_numbered_file_read() -> str:
    return "\n".join(
        f"{i}|def important_{i}(): return {i}  # exact line {i}"
        for i in range(1, 250)
    )
```

2. Partial read with offset/limit:

```python
def partial_read_args() -> dict:
    return {"path": "src/core/engine.py", "offset": 120, "limit": 80}
```

3. Build log noise:

```python
def repetitive_pytest_log() -> str:
    return "\n".join(
        f"tests/test_mod_{i % 20}.py::test_case_{i} PASSED {'noise ' * 30}"
        for i in range(500)
    )
```

4. Patch/source-of-truth content:

```python
def source_patch() -> str:
    return """*** Begin Patch
*** Update File: src/core/engine.py
@@
-old_value = 1
+old_value = 2
*** End Patch
""" + ("# preserve this patch exactly\n" * 100)
```

**Verification:** fixture imports cleanly.

```bash
uv run --extra proxy --with pytest pytest tests/test_agent_safe_compression.py -q
```

Expected at this stage: may fail because tests are not written yet, but should not fail with import syntax errors.

---

### Task 3: RED tests — exact and source-of-truth content remains untouched

**Objective:** Lock down content that must not enter lossy compression.

**Files:**

- Create/modify: `tests/test_agent_safe_compression.py`
- Exercise: `headroom.transforms.content_router.ContentRouter`

**Tests:**

1. OpenAI old-style `Read` tool result preserves content exactly.
2. OpenAI partial `read_file` output preserves content exactly.
3. Anthropic `tool_use` + `tool_result` file read preserves content exactly.
4. Pathless source-of-truth patch/schema/plan preserves content exactly.
5. Tool-call IDs and message ordering are unchanged when protection happens.

**Important RED pattern:** monkeypatch `router.compress` to raise. If protected content accidentally reaches compression, the test must fail loudly.

Example:

```python
def test_partial_read_tool_result_never_enters_compression(monkeypatch):
    router = make_router()

    def fail_compress(*_args, **_kwargs):
        raise AssertionError("partial file read must not enter compression")

    monkeypatch.setattr(router, "compress", fail_compress)
    content = large_numbered_file_read()
    messages = openai_tool_messages(
        "read_file",
        {"path": "src/core/engine.py", "offset": 120, "limit": 80},
        content,
    )

    result = router.apply(messages, FakeTokenizer(), model_limit=1)

    assert result.messages[1]["content"] == content
    assert any(t.startswith("router:protected:exact_context") for t in result.transforms_applied)
```

**Run RED:**

```bash
uv run --extra proxy --with pytest pytest tests/test_agent_safe_compression.py -q
```

Expected: fail only for missing/new behaviors not already covered by `tests/test_exact_context_protection.py`.

---

### Task 4: GREEN — extend exact-context classification only where tests require it

**Objective:** Make the tests pass with minimal policy changes.

**Files:**

- Modify: `headroom/transforms/exact_context_policy.py`
- Possibly modify: `headroom/transforms/content_router.py`

**Implementation rules:**

- Prefer narrow, explainable classifiers over broad “protect all tool output”.
- Protect high-confidence exact contexts:
  - read-like tool names: `Read`, `read_file`, `view`, `open_file`, similar existing conventions;
  - tool args with `path` + `offset`/`limit`/`line` metadata;
  - paths matching source-of-truth patterns;
  - patch/diff/schema/plan content with high-confidence markers.
- Do not protect `Bash`, `terminal`, `pytest`, `rg`, `grep`, or search output by default unless they contain a source-of-truth artifact.
- Return explicit reason strings so stats/tests can distinguish protected classes.

**Run GREEN:**

```bash
uv run --extra proxy --with pytest pytest tests/test_agent_safe_compression.py tests/test_exact_context_protection.py -q
```

Expected: all pass.

**Commit:**

```bash
git add tests/test_agent_safe_compression.py headroom/transforms/exact_context_policy.py headroom/transforms/content_router.py
git commit -m "Protect agent-critical context during compression"
```

---

### Task 5: RED tests — compressible noise still compresses

**Objective:** Prevent the safety policy from becoming no-op compression.

**Files:**

- Modify: `tests/test_agent_safe_compression.py`

**Tests:**

1. Long build log from `Bash` compresses.
2. Repetitive pytest output compresses.
3. Broad search results compress unless marked source-of-truth.
4. Mixed transcript preserves exact file read but compresses old log output in the same request.

Example:

```python
def test_mixed_agent_transcript_preserves_read_but_compresses_build_log(monkeypatch):
    router = make_router()
    read_content = large_numbered_file_read()
    log_content = repetitive_pytest_log()

    def fake_compress(original: str, **_kwargs):
        assert log_content in original or "pytest" in original
        assert read_content not in original
        return RouterCompressionResult(
            compressed="COMPRESSED_LOG",
            original=original,
            strategy_used=CompressionStrategy.KOMPRESS,
            routing_log=[RoutingDecision(
                content_type=ContentType.BUILD_OUTPUT,
                strategy=CompressionStrategy.KOMPRESS,
                original_tokens=1000,
                compressed_tokens=100,
            )],
        )

    monkeypatch.setattr(router, "compress", fake_compress)
    messages = mixed_read_and_bash_messages(read_content, log_content)

    result = router.apply(messages, FakeTokenizer(), model_limit=1)

    assert any(msg_contains(result.messages, read_content))
    assert any(msg_contains(result.messages, "COMPRESSED_LOG"))
    assert any(t.startswith("router:protected:exact_context") for t in result.transforms_applied)
    assert any("compressed" in t or "router:" in t for t in result.transforms_applied)
```

**Run RED:**

```bash
uv run --extra proxy --with pytest pytest tests/test_agent_safe_compression.py -q
```

Expected: fail if current router protects too broadly or compresses whole envelopes instead of safe units.

---

### Task 6: GREEN — route at unit/slot level instead of envelope level where needed

**Objective:** Allow protected and compressible content to coexist in one request.

**Files:**

- Modify: `headroom/transforms/content_router.py`
- Possibly modify: `headroom/transforms/compression_units.py`

**Implementation direction:**

- Extract candidate text slots from provider messages.
- For each slot:
  - classify exact-context protection;
  - if protected, copy content byte-for-byte;
  - if compressible and over threshold, compress that slot;
  - if small/recent/instructional, leave unchanged.
- Preserve provider envelope shape:
  - Anthropic content block arrays stay arrays;
  - OpenAI `tool_call_id` and `tool_calls[].id` are unchanged;
  - non-text blocks are untouched;
  - message ordering is unchanged.
- Avoid recompressing protected historical prefix in cache-delta mode.

**Run GREEN:**

```bash
uv run --extra proxy --with pytest pytest tests/test_agent_safe_compression.py tests/test_exact_context_protection.py tests/test_transforms_content_router.py tests/test_transforms/test_content_router.py -q
```

Expected: pass.

**Commit:**

```bash
git add headroom/transforms/content_router.py headroom/transforms/compression_units.py tests/test_agent_safe_compression.py
git commit -m "Compress safe agent transcript units selectively"
```

---

### Task 7: Add decision accounting for protected vs compressed content

**Objective:** Make safety/savings tradeoffs visible without adding new no-compression endpoints.

**Files:**

- Modify: `headroom/proxy/outcome.py`
- Modify: `headroom/proxy/cost.py`
- Modify: `headroom/proxy/prometheus_metrics.py` if existing metric structure supports it.
- Modify tests around stats/outcomes as needed.

**Behavior:**

- Keep existing `tokens_saved` semantics for actual compression savings.
- Add or expose internal counters for:
  - protected tokens/bytes;
  - compressed tokens/bytes;
  - protection reasons;
  - compression reasons/content types.
- Do not count protected tokens as saved.
- Do not reduce reported savings by protected tokens; just report them separately.

**Tests:**

- Protected-only request: `tokens_saved == 0`, protected counter > 0.
- Compressible-only request: `tokens_saved > 0`, compressed counter > 0.
- Mixed request: both protected and compressed counters > 0; savings positive.

**Run:**

```bash
uv run --extra proxy --with pytest pytest tests/test_request_outcome.py tests/test_proxy_savings_history.py tests/test_agent_safe_compression.py -q
```

Expected: pass.

**Commit:**

```bash
git add headroom/proxy/outcome.py headroom/proxy/cost.py headroom/proxy/prometheus_metrics.py tests/test_request_outcome.py tests/test_proxy_savings_history.py tests/test_agent_safe_compression.py
git commit -m "Track protected context separately from compression savings"
```

---

### Task 8: Proxy-boundary regression tests for Anthropic and OpenAI agent requests

**Objective:** Prove the actual proxy handlers, not just the router helper, preserve agent compatibility.

**Files:**

- Create/modify: `tests/test_proxy_agent_safe_compression.py`
- Exercise:
  - `headroom/proxy/handlers/anthropic.py`
  - `headroom/proxy/handlers/openai.py`

**Test cases:**

1. Anthropic `/v1/messages` with a `tool_result` file read and a long old build log:
   - upstream receives valid Anthropic message format;
   - file read content is exact;
   - build log is compressed;
   - response is passed back normally.

2. OpenAI `/v1/chat/completions` with tool call/result:
   - `tool_call_id` is preserved;
   - tool result exact content is preserved when classified exact;
   - separate compressible output compresses.

3. Streaming path, if existing tests have an easy fake upstream:
   - compression decision happens before forwarding;
   - streaming response parsing still works.

**Run:**

```bash
uv run --extra proxy --with pytest pytest tests/test_proxy_agent_safe_compression.py -q
```

Expected: pass.

**Commit:**

```bash
git add tests/test_proxy_agent_safe_compression.py headroom/proxy/handlers/anthropic.py headroom/proxy/handlers/openai.py
git commit -m "Verify agent-safe compression at proxy boundaries"
```

---

### Task 9: Add a realistic replay/smoke scenario

**Objective:** Measure that savings remain positive on a representative agent conversation.

**Files:**

- Create/modify: `tests/test_agent_compression_replay.py`
- Optional fixture: `tests/fixtures/agent_replay_transcript.json`

**Scenario:**

Transcript should include:

- system/developer instruction;
- user task;
- assistant tool call;
- exact file read result;
- long pytest/build log;
- search result noise;
- later user instruction referencing exact line content;
- assistant answer/tool call continuation.

**Assertions:**

- exact line content survives byte-for-byte;
- tool call IDs survive;
- long logs are shorter after routing;
- total optimized tokens < original tokens;
- `tokens_saved > 0` for the mixed transcript;
- protected reasons and compressed reasons are both present.

**Run:**

```bash
uv run --extra proxy --with pytest pytest tests/test_agent_compression_replay.py -q
```

Expected: pass and print/record representative original/optimized token counts if the existing test style allows it.

**Commit:**

```bash
git add tests/test_agent_compression_replay.py tests/fixtures/agent_replay_transcript.json
git commit -m "Add realistic agent compression replay coverage"
```

---

### Task 10: Full focused verification

**Objective:** Ensure compression changes did not regress existing proxy behavior.

**Commands:**

```bash
python3 -m py_compile \
  headroom/transforms/exact_context_policy.py \
  headroom/transforms/content_router.py \
  headroom/transforms/compression_units.py \
  headroom/proxy/handlers/anthropic.py \
  headroom/proxy/handlers/openai.py \
  headroom/proxy/outcome.py \
  headroom/proxy/cost.py
```

```bash
uv run --extra proxy --with pytest pytest \
  tests/test_agent_safe_compression.py \
  tests/test_agent_compression_replay.py \
  tests/test_proxy_agent_safe_compression.py \
  tests/test_exact_context_protection.py \
  tests/test_proxy_compress_endpoint.py \
  tests/test_transforms_content_router.py \
  tests/test_transforms/test_content_router.py \
  tests/test_transforms/test_smart_crusher_lossless_default.py \
  tests/test_proxy_savings_history.py \
  tests/test_request_outcome.py \
  -q
```

```bash
uv run --extra proxy --with ruff ruff check \
  headroom/transforms/exact_context_policy.py \
  headroom/transforms/content_router.py \
  headroom/transforms/compression_units.py \
  headroom/proxy/handlers/anthropic.py \
  headroom/proxy/handlers/openai.py \
  headroom/proxy/outcome.py \
  headroom/proxy/cost.py \
  tests/test_agent_safe_compression.py \
  tests/test_agent_compression_replay.py \
  tests/test_proxy_agent_safe_compression.py
```

Expected:

- py_compile succeeds;
- focused pytest suite passes;
- ruff passes;
- test output includes positive savings in mixed/replay case.

---

## Risks and tradeoffs

1. Over-protection can erase compression savings.
   - Mitigation: tests must assert compressible logs still compress and mixed replay has positive savings.

2. Under-protection can break agents by corrupting exact file/patch/schema context.
   - Mitigation: tests monkeypatch compression to raise if exact contexts reach lossy compressors.

3. Provider envelope corruption can break tool-call continuation.
   - Mitigation: proxy-boundary tests assert IDs, content block shapes, and ordering.

4. Cache-delta compression can accidentally mutate historical forwarded bytes.
   - Mitigation: add/keep tests around prefix replay and avoid recompressing protected prior prefixes.

5. Broad content classifiers may hide bugs by protecting too much.
   - Mitigation: reason labels must be precise; no blanket “protect all tool output”.

---

## Open questions for the next session

1. Which agent traffic should be the primary acceptance target first: Claude Code, Codex/OpenAI-compatible, or both equally?
2. Do we have captured real transcripts that can be sanitized into replay fixtures?
3. What minimum acceptable compression effect should be required in replay tests: e.g. `optimized_tokens <= 0.85 * original_tokens`, or just `tokens_saved > 0` for now?
4. Should protection reasons be user-visible in `/stats`, debug logs only, or Prometheus only?

---

## Suggested first prompt for a fresh session

Use this prompt after starting a new session to avoid mixing with the deferred usage-estimate work:

```text
Работаем только над compression-mode Headroom proxy. Не трогаем usage-estimate endpoint, stats-only/no-compression modes и связанные API. План лежит в /home/m/projects/headroom/.hermes/plans/2026-06-08_080543-compression-agent-safe-plan.md. Начни с чистой ветки от commit 2f877c1b или revert f18c8451, затем выполняй план TDD-циклами: сначала RED tests для agent-safe compression, потом минимальная реализация, потом focused verification. Цель: агенты не ломаются, exact/source-of-truth context сохраняется, compressible logs/search noise всё ещё дают positive token savings.
```
