# Headroom plan: exact tool-output protection and usage/statistics endpoints

Status: draft implementation plan
Date: 2026-06-08
Owner: TBD
Repository: `/home/m/projects/headroom`

## 1. Problem statement

During agentic codebase inspection, Headroom compression can currently turn high-value local tool outputs into CCR placeholders such as:

```text
<<ccr:c02e3a2240ff,string,23.6KB>>
```

This is acceptable for low-value verbose prose, but harmful for source-of-truth inspection outputs where the agent needs exact bytes or exact lines:

- `read_file` line ranges;
- `codegraph_explore` / `codegraph_node` source snippets;
- `search_files` results;
- stack traces;
- failing test output;
- git diffs;
- route maps and symbol definitions;
- structured JSON API responses.

When exact outputs are compressed, the agent cannot verify details and tends to compensate by issuing many tiny fallback calls, for example repeated `python3 - <<'PY' ...` snippets that print 5-20 file lines. This increases tool-call count, latency, token churn, and makes transcripts noisy.

Separately, Headroom should expose explicit endpoints/modes for counting tokens and estimating/recording cost without performing compression. This supports debugging, dashboarding, and cost introspection independently from compression behavior.

## 2. Goals

### 2.1 Exact-context protection

Implement stronger protection for exact local inspection outputs so they are not silently summarized, compressed, aged out, or replaced by opaque CCR handles when the agent needs literal content.

Target behavior:

1. Exact source/debug outputs under a configurable threshold pass through unchanged.
2. Large exact outputs are truncated deterministically with exact visible slices and pagination hints, not semantically compressed.
3. CCR placeholders include enough metadata to explain why compression happened and how to retrieve or re-request exact content.
4. Existing exact-context policy remains compatible with current CCR and tool-output routing.
5. The policy is tested against realistic agent inspection patterns.

### 2.2 Token/cost count-only endpoint

Add an endpoint that only estimates tokens and cost. It must not:

- compress messages;
- call upstream LLM APIs;
- mutate input;
- write misleading savings metrics.

Proposed endpoint:

```text
POST /v1/usage/estimate
```

It should support OpenAI Chat Completions style payloads first and be extensible to Responses API and provider-specific formats.

### 2.3 Stats-only passthrough mode

Add or formalize a mode where real LLM requests pass through uncompressed but still record usage/cost statistics.

Proposed header:

```text
x-headroom-mode: stats
```

Alternative explicit pair:

```text
x-headroom-mode: passthrough
x-headroom-track-usage: true
```

Initial recommendation: implement `x-headroom-mode: stats` as the public UX, internally map it to `passthrough + track_usage`.

## 3. Non-goals

1. Do not redesign all CCR storage.
2. Do not claim exact token counts for providers where only estimates are available.
3. Do not implement full multimodal/image token accounting in the first pass.
4. Do not change normal compression behavior for ordinary chat prose unless it is tagged as exact/source/debug content.
5. Do not require agent tools to stop using `terminal`; the goal is to remove the need for terminal as a workaround for source inspection.

## 4. Current relevant code areas

Observed during inspection:

- `headroom/proxy/server.py`
  - FastAPI app setup.
  - Existing `/v1/compress` endpoint around line 2926.
  - Existing `/stats`, `/stats-history`, `/metrics` endpoints around the stats section.

- `headroom/proxy/handlers/openai.py`
  - `handle_compress()` handles `POST /v1/compress` and returns compression metrics.
  - `handle_openai_chat()` handles Chat Completions.
  - `handle_openai_responses()` handles Responses API.
  - Existing bypass handling uses `_headroom_bypass_enabled()`.

- `headroom/providers/proxy_routes.py`
  - Registers `/v1/chat/completions` and `/v1/responses` routes.

- `headroom/proxy/helpers.py`
  - `_headroom_bypass_enabled()` recognizes `x-headroom-bypass: true` and `x-headroom-mode: passthrough`.

- `headroom/proxy/cost.py`
  - `CostTracker.estimate_cost()` estimates cost via LiteLLM pricing.
  - `CostTracker.record_tokens()` records usage.
  - `CostTracker.stats()` feeds statistics.

- `headroom/tokenizers/*`
  - `get_tokenizer()` and tokenizer classes expose `count_messages()` / `count_text()`.

- `tests/test_proxy_compress_endpoint.py`
  - Existing tests for `/v1/compress` response shape and bypass behavior.

- `docs/project-records/goal-proxy-side-exact-context-protection.md`
  - Existing project record related to proxy-side exact context protection. New work should either link to it or update it if this plan supersedes part of it.

## 5. Proposed architecture

### 5.1 Add exact-output classification metadata

Introduce a small internal classification model for proxy/tool-output handling.

Suggested module:

```text
headroom/proxy/exact_output_policy.py
```

Core concepts:

```python
@dataclass(frozen=True)
class ExactOutputPolicyDecision:
    protect_exact: bool
    content_class: str
    max_exact_chars: int
    max_exact_lines: int | None
    allow_exact_truncation: bool
    allow_semantic_compression: bool
    reason: str
```

Suggested content classes:

```text
source_code
source_snippet
search_results
git_diff
stack_trace
test_failure
json_api_response
structured_tool_result
ordinary_text
unknown
```

Initial policy:

| Class | Under threshold | Over threshold |
|---|---|---|
| source_code/source_snippet | exact passthrough | exact truncation with offset/limit hint |
| search_results | exact passthrough | exact top-N + pagination hint |
| git_diff | exact passthrough if modest | exact file/hunk truncation, no semantic summary |
| stack_trace/test_failure | exact passthrough | exact head+tail truncation |
| JSON API response | exact passthrough if valid/modest | exact truncation or field-aware elision |
| ordinary_text | existing compression policy | existing compression policy |

Config knobs:

```yaml
exact_context:
  enabled: true
  max_exact_chars: 16000
  max_exact_lines: 400
  source_max_exact_chars: 24000
  search_max_exact_chars: 16000
  diff_max_exact_chars: 32000
  large_output_strategy: exact_truncate
  include_compression_reason: true
```

### 5.2 Prefer exact truncation over CCR placeholders for protected content

For protected exact content, do not return only:

```text
<<ccr:hash,string,23.6KB>>
```

Instead return exact visible content plus metadata:

```text
[HEADROOM EXACT TRUNCATED]
content_class=source_code
reason=protected_exact_output_over_budget
shown_chars=16000
raw_chars=23600
next_action=retry with offset/limit or retrieve raw handle

<exact content slice here>
```

If a CCR handle is still emitted, include metadata outside the opaque placeholder:

```json
{
  "compressed": true,
  "compression_kind": "exact_truncated_with_raw_handle",
  "raw_handle": "c02e3a2240ff",
  "raw_chars": 23600,
  "shown_chars": 16000,
  "content_class": "source_code",
  "reason": "protected_exact_output_over_budget",
  "suggestion": "retry with smaller range or call raw retrieval"
}
```

### 5.3 Add raw CCR retrieval for agents

Add a small retrieval path for CCR handles created from exact tool outputs.

Potential endpoint:

```text
GET /v1/retrieve/raw/{handle}?offset=0&limit=12000
```

or extend existing retrieve endpoints if appropriate:

```text
POST /v1/retrieve/raw
{
  "handle": "c02e3a2240ff",
  "offset": 0,
  "limit": 12000
}
```

Requirements:

- loopback/auth protected like other debug/retrieve endpoints;
- only retrieve handles already stored in CCR/compression store;
- enforce max response size;
- return exact substring/slice, never semantic summary;
- include `raw_chars`, `offset`, `limit`, `has_more`.

### 5.4 Add count-only usage estimator endpoint

Endpoint:

```text
POST /v1/usage/estimate
```

Supported MVP input:

```json
{
  "model": "gpt-4o",
  "messages": [
    {"role": "user", "content": "hello"}
  ],
  "max_tokens": 1000
}
```

Also accept aliases:

- `max_completion_tokens`
- `expected_output_tokens`

MVP output:

```json
{
  "object": "headroom.usage_estimate",
  "model": "gpt-4o",
  "input": {
    "prompt_tokens": 1234,
    "token_count_type": "estimated",
    "tokenizer_backend": "tiktoken"
  },
  "output": {
    "expected_output_tokens": null,
    "max_output_tokens": 1000
  },
  "cost": {
    "estimated_input_cost_usd": 0.0031,
    "estimated_output_cost_usd": 0.0100,
    "estimated_total_cost_usd": 0.0131,
    "pricing_source": "litellm",
    "pricing_available": true
  },
  "compression": {
    "compressed": false,
    "pipeline_invoked": false,
    "tokens_saved": 0,
    "compression_ratio": 1.0
  },
  "warnings": []
}
```

Error behavior:

- missing `model`: HTTP 400;
- missing `messages` or unsupported payload: HTTP 400 with clear message;
- pricing unavailable: HTTP 200 with `pricing_available=false`, token counts still returned;
- tokenizer unavailable: use fallback estimator and set `token_count_type="estimated"` with warning.

Implementation placement:

Option A, direct in OpenAI handler:

```text
headroom/proxy/handlers/openai.py
  async def handle_usage_estimate(...)
```

Option B, cleaner helper module:

```text
headroom/proxy/usage_estimator.py
```

Recommendation: create `usage_estimator.py` so token/cost logic is reusable by Chat Completions, Responses API, CLI, and tests.

### 5.5 Add stats-only passthrough mode

Extend mode parsing:

Current helper:

```text
headroom/proxy/helpers.py::_headroom_bypass_enabled
```

Current accepted bypass modes:

- `x-headroom-bypass: true`
- `x-headroom-mode: passthrough`

Add a distinct helper instead of overloading bypass only:

```python
def get_headroom_mode(headers: Any) -> HeadroomMode:
    ...
```

Modes:

```python
class HeadroomMode(str, Enum):
    AUTO = "auto"
    PASSTHROUGH = "passthrough"
    STATS = "stats"
```

Behavior:

| Mode | Compress? | Call upstream? | Record usage/cost? |
|---|---:|---:|---:|
| auto | yes, if policy says so | yes | yes |
| passthrough | no | yes | optional/current behavior |
| stats | no | yes | yes |

Implementation details:

1. Request mutation/compression gates should treat `stats` as bypass for mutation.
2. Metrics/cost recording should not treat `stats` as disabled.
3. Logs should include `mode=stats` and `compression=disabled`.
4. Response headers can include:

```text
x-headroom-mode: stats
x-headroom-compression: skipped
x-headroom-usage-tracked: true
```

### 5.6 Surface count-only/stat-only data in `/stats`

Extend stats payload with a new section:

```json
{
  "usage_estimates": {
    "requests_total": 12,
    "prompt_tokens_estimated": 34567,
    "estimated_cost_usd": 0.1234,
    "pricing_unavailable": 2,
    "tokenizer_fallbacks": 1
  },
  "stats_mode": {
    "requests_total": 8,
    "prompt_tokens": 22222,
    "completion_tokens": 4444,
    "total_cost_usd": 0.4567
  }
}
```

Avoid mixing estimate-only requests with realized compression savings. They are different semantics.

## 6. Implementation phases

### Phase 0: Baseline tests that reproduce the problem

Create tests that demonstrate why this work matters before changing behavior.

Suggested files:

```text
tests/test_exact_tool_output_policy.py
tests/test_proxy_usage_estimate_endpoint.py
tests/test_proxy_stats_mode.py
```

Tests:

1. Protected `read_file`-like small source snippet is not replaced by CCR placeholder.
2. Protected `codegraph_node`-like source output under threshold is exact.
3. Protected output over threshold is exact-truncated, not semantically summarized.
4. Truncated protected output includes reason and next-action metadata.
5. Ordinary prose can still use existing compression path.

Acceptance:

- tests fail on current behavior or are marked with precise TODO if the policy hook does not exist yet;
- no production behavior changed in this phase.

### Phase 1: Exact-output policy module

Add:

```text
headroom/proxy/exact_output_policy.py
```

Implement:

- `classify_tool_output(tool_name, content, metadata) -> str`
- `decide_exact_output_policy(...) -> ExactOutputPolicyDecision`
- `format_exact_truncation(...) -> str | dict`

Classification heuristics:

- tool name contains `read_file` -> `source_snippet`;
- tool name contains `codegraph_node` or `codegraph_explore` -> `source_code`;
- tool name contains `search_files` -> `search_results`;
- tool name contains `terminal` and content has traceback markers -> `stack_trace`;
- content starts with diff headers -> `git_diff`;
- content parses as JSON and has tool-result fields -> `structured_tool_result`;
- otherwise `ordinary_text`.

Acceptance:

- unit tests cover classifications;
- decisions are deterministic;
- config defaults are conservative.

### Phase 2: Integrate policy into compression/CCR path

Locate the common path where proxy-side CCR/offload/compression decides to emit a placeholder. Integrate policy before semantic compression.

Expected integration areas to inspect:

```text
headroom/proxy/server.py
headroom/proxy/handlers/openai.py
headroom/proxy/helpers.py
headroom/ccr/*
headroom/compression/*
```

Rules:

1. If `protect_exact=True` and content is under budget: return exact content.
2. If `protect_exact=True` and content is over budget: return exact truncation + raw handle if available.
3. If `allow_semantic_compression=False`: do not summarize the content.
4. If raw handle is emitted, include metadata explaining retrieval.

Acceptance:

- exact source snippets no longer become opaque CCR placeholders under default thresholds;
- large protected outputs preserve exact visible slices;
- no regression in ordinary compression benchmarks/tests.

### Phase 3: Raw handle retrieval

Add or extend retrieve endpoint:

```text
GET /v1/retrieve/raw/{handle}
```

or equivalent POST variant.

Implementation requirements:

- loopback/auth guard;
- max `limit` guard;
- clear 404 for missing handle;
- exact byte/character slicing;
- response metadata:

```json
{
  "handle": "...",
  "offset": 0,
  "limit": 12000,
  "raw_chars": 23600,
  "has_more": true,
  "content": "..."
}
```

Tests:

- can retrieve first slice;
- can retrieve second slice;
- out-of-range offset returns empty content with `has_more=false`;
- unauthorized non-loopback request rejected consistently with existing retrieve/debug policy.

### Phase 4: Usage estimator helper

Add:

```text
headroom/proxy/usage_estimator.py
```

Suggested interface:

```python
@dataclass(frozen=True)
class UsageEstimateRequest:
    model: str
    messages: list[dict[str, Any]]
    max_output_tokens: int | None = None
    expected_output_tokens: int | None = None

@dataclass(frozen=True)
class UsageEstimate:
    model: str
    prompt_tokens: int
    token_count_type: Literal["exact", "estimated"]
    tokenizer_backend: str
    max_output_tokens: int | None
    expected_output_tokens: int | None
    estimated_input_cost_usd: float | None
    estimated_output_cost_usd: float | None
    estimated_total_cost_usd: float | None
    pricing_available: bool
    pricing_source: str | None
    warnings: list[str]
```

Implementation:

1. Validate `model` and `messages`.
2. Resolve tokenizer via existing registry.
3. Count prompt tokens via `count_messages()`.
4. Determine output-token assumption:
   - `expected_output_tokens` if present;
   - else `max_completion_tokens` / `max_tokens` if present;
   - else `None`.
5. Estimate cost via `CostTracker.estimate_cost()` or a lower-level pricing helper.
6. Return structured result with warnings.

Important distinction:

- If output tokens are assumed from max, name them `estimated_max_output_cost_usd` or clearly mark the assumption.
- Do not call this `actual_cost_usd`.

### Phase 5: Add `POST /v1/usage/estimate`

Register route near existing OpenAI/proxy routes:

```text
headroom/providers/proxy_routes.py
```

or near `/v1/compress` if that is where utility endpoints live:

```text
headroom/proxy/server.py
```

Recommendation: implement handler method on proxy/OpenAI handler, register route in the same place as `/v1/compress` utility endpoints.

Tests:

1. Valid chat messages return token count and `compressed=false`.
2. Missing model returns HTTP 400.
3. Missing messages returns HTTP 400.
4. `max_tokens` contributes output-cost estimate when pricing exists.
5. Pricing unavailable still returns tokens and warning.
6. Endpoint does not call compression pipeline.
7. Endpoint does not call upstream network.

### Phase 6: Stats-only mode

Add mode parsing:

```text
headroom/proxy/helpers.py
```

Add tests around:

- `x-headroom-mode: stats` disables mutation/compression;
- request still goes upstream;
- response usage is recorded;
- metrics distinguish stats-mode from normal compressed mode;
- streaming and non-streaming behavior are covered separately.

Implementation detail:

Do not rely only on `_headroom_bypass_enabled()` returning true. That helper loses the distinction between `passthrough` and `stats`. Use a richer mode object in handlers.

Acceptance:

- `stats` mode has logs and response headers showing compression skipped intentionally;
- `CostTracker.record_tokens()` is still called when upstream usage is available;
- compression savings are not fabricated.

### Phase 7: Stats/dashboard integration

Extend runtime stats with separate counters:

- estimate-only requests;
- stats-mode passthrough requests;
- protected exact-output decisions;
- exact truncations;
- raw retrieval calls.

Potential metrics:

```text
headroom_exact_output_protected_total{class="source_code"}
headroom_exact_output_truncated_total{class="source_code"}
headroom_usage_estimate_requests_total
headroom_stats_mode_requests_total
headroom_raw_retrieve_requests_total
```

Dashboard can be later; MVP is JSON `/stats` + Prometheus `/metrics`.

### Phase 8: Documentation

Update docs:

```text
docs/app/docs/... appropriate page TBD
wiki/troubleshooting.md
```

Document:

- `/v1/usage/estimate` contract;
- `x-headroom-mode: stats`;
- exact-output protection policy;
- how agents should retrieve raw slices;
- caveats around estimated vs exact token counts.

Include examples:

```bash
curl http://localhost:8283/v1/usage/estimate \
  -H 'content-type: application/json' \
  -d '{"model":"gpt-4o","messages":[{"role":"user","content":"hello"}],"max_tokens":1000}'
```

```bash
curl http://localhost:8283/v1/chat/completions \
  -H 'content-type: application/json' \
  -H 'x-headroom-mode: stats' \
  -d '{"model":"gpt-4o","messages":[{"role":"user","content":"hello"}]}'
```

## 7. Testing strategy

### 7.1 Unit tests

- exact-output classifier;
- truncation formatter;
- usage estimator;
- header/mode parser;
- cost estimator fallback behavior.

### 7.2 Proxy endpoint tests

- `/v1/usage/estimate` response shape;
- error cases;
- no compression pipeline invocation;
- no upstream call;
- stats counters increment.

### 7.3 Integration tests

- normal compression still works;
- `passthrough` still works;
- `stats` mode passthrough records usage;
- exact protected output remains exact in realistic agent-tool payloads.

### 7.4 Regression fixtures

Add realistic fixtures from observed bad cases:

1. `codegraph_explore` 20-25KB source output.
2. `read_file` 30-line source range.
3. `search_files` route search output.
4. Python stack trace.
5. Failing pytest output.
6. Git diff with multiple hunks.

Expected outcomes:

- small fixtures exact passthrough;
- large fixtures exact truncation;
- no opaque-only placeholder for protected classes.

## 8. Verification commands

Use RTK for potentially large output where appropriate.

Focused tests:

```bash
uv run --extra dev pytest \
  tests/test_exact_tool_output_policy.py \
  tests/test_proxy_usage_estimate_endpoint.py \
  tests/test_proxy_stats_mode.py
```

Existing relevant tests:

```bash
uv run --extra dev pytest tests/test_proxy_compress_endpoint.py
```

Broader proxy suite:

```bash
rtk pytest tests/test_proxy_compress_endpoint.py tests/test_proxy*.py
```

Lint/type checks, depending on current repo commands:

```bash
uv run --extra dev ruff check headroom tests
uv run --extra dev mypy headroom
```

If exact commands differ, inspect `pyproject.toml` before running.

## 9. Acceptance criteria

### Exact-output protection

- Agent inspection tools no longer need tiny terminal snippets for ordinary source ranges.
- `read_file(offset=N, limit<=100)`-style outputs are exact under default config.
- `codegraph_node` source bodies under default threshold are exact.
- `search_files` top matches are exact and paginated/truncated deterministically.
- Opaque CCR-only placeholders are not emitted for protected exact outputs unless a raw retrieval handle and exact visible slice are also provided.
- Tests prove ordinary prose compression still works.

### `/v1/usage/estimate`

- Endpoint returns token and cost estimates without compression or upstream calls.
- Pricing unavailable is non-fatal.
- Output cost is clearly marked as assumed/max/expected, not actual.
- Tests cover success and validation errors.

### Stats-only mode

- `x-headroom-mode: stats` skips compression.
- Usage/cost are recorded when upstream response includes usage.
- `/stats` distinguishes stats-mode calls from compression savings.
- No fabricated savings are recorded.

## 10. Risks and mitigations

### Risk: exact protection increases prompt size

Mitigation:

- conservative thresholds;
- exact truncation for large outputs;
- class-specific budgets;
- metrics for protected/truncated bytes.

### Risk: token counts differ from provider billing

Mitigation:

- return `token_count_type` and `tokenizer_backend`;
- mark provider-specific unknowns as estimates;
- do not call estimates actual usage.

### Risk: stats mode bypasses too much instrumentation

Mitigation:

- introduce richer `HeadroomMode` instead of boolean bypass;
- add tests proving cost tracking still happens.

### Risk: raw retrieval leaks data

Mitigation:

- loopback/auth guard;
- max response limit;
- reuse existing retrieve/debug authorization pattern;
- audit logs for raw retrieval.

### Risk: duplicate counting in `/stats`

Mitigation:

- separate counters for estimate-only, stats-mode actuals, and compressed requests;
- no mixing estimated savings with realized savings.

## 11. Suggested task breakdown

1. Add failing/characterization tests for exact source output behavior.
2. Add `exact_output_policy.py` with classifier and policy decision tests.
3. Integrate exact policy at the compression/offload decision point.
4. Add exact truncation formatting and metadata.
5. Add raw retrieval endpoint for stored handles.
6. Add `usage_estimator.py` helper.
7. Add `/v1/usage/estimate` endpoint and tests.
8. Add `HeadroomMode` parser and `x-headroom-mode: stats` behavior.
9. Add stats counters and Prometheus metrics.
10. Update docs and troubleshooting examples.
11. Run focused tests, then broader proxy tests.
12. Audit diffs for accidental compression behavior changes.

## 12. Recommended MVP cut

If we want the smallest useful implementation first:

1. Implement `/v1/usage/estimate`.
2. Implement exact passthrough for protected outputs under 16KB.
3. Implement exact truncation metadata for protected outputs over 16KB.
4. Add tests for `read_file`/`codegraph_node`-like fixtures.

Defer:

- raw retrieval endpoint;
- dashboard UI changes;
- multimodal token accounting;
- full stats-mode streaming support.

This MVP should already reduce the observed pathological behavior where the agent makes many tiny source-reading terminal calls to work around opaque CCR placeholders.

---

# Part II: Agent/tool protocol and adaptive compression improvements

This block expands the plan from a local exact-output fix into a broader Headroom design goal: keep the token/cost benefits of context compression while preserving coding-agent effectiveness. The proxy should optimize for total task efficiency, not only immediate prompt-size reduction.

The key metric is not only `tokens_saved`. For development workflows, Headroom should also minimize:

- retries caused by unusable compressed context;
- extra tool calls caused by opaque placeholders;
- terminal/script fallbacks used only to obtain exact source lines;
- incorrect edits caused by missing source-of-truth details;
- latency and cost from re-fetch loops.

A compression decision that saves 10K tokens but causes 12 extra tool calls and a wrong code edit is a bad optimization.

## 13. Product principle: compression must be workflow-preserving

Headroom should make this invariant explicit:

> Compression is successful only when it reduces context cost without removing the information the agent needs to complete the task correctly.

For coding workflows, this means:

1. Literal source and diagnostics are more valuable per token than generic prose.
2. Tool outputs are often already selected, bounded, or summarized by the tool.
3. Opaque handles are only useful if the agent has a reliable, cheap, machine-readable way to retrieve exact content.
4. The proxy should detect when compression caused agent friction and adapt within the session.

## 14. Machine-readable tool result metadata contract

### Goal

Stop guessing from raw text where possible. Let tools or the integration layer attach structured metadata that tells Headroom whether semantic compression is safe.

### Proposed metadata

For every tool result passed through Headroom, support optional metadata:

```json
{
  "tool_name": "read_file",
  "tool_result_kind": "line_numbered_source",
  "content_kind": "source_code",
  "exact_context_required": true,
  "lossless_required": true,
  "safe_to_summarize": false,
  "already_compacted": true,
  "line_numbered": true,
  "source_path": "headroom/proxy/server.py",
  "offset": 1450,
  "limit": 120,
  "total_lines": 3415,
  "truncated_by_tool": false,
  "raw_chars": 8120,
  "raw_lines": 120
}
```

### Required fields when available

- `tool_name`: stable tool name, for example `read_file`, `search_files`, `terminal`, `mcp_codegraph_codegraph_node`.
- `tool_result_kind`: more specific shape, for example `line_numbered_source`, `symbol_source`, `grep_matches`, `git_diff`, `test_output`.
- `content_kind`: broad class used by policy.
- `safe_to_summarize`: boolean; if false, semantic compression is disabled.
- `already_compacted`: true when the tool already selected top-N, a line range, or a summary.

### Headroom behavior

If metadata says:

```json
{"exact_context_required": true, "safe_to_summarize": false}
```

Headroom must choose one of:

1. exact passthrough;
2. exact deterministic truncation;
3. exact visible slice + raw retrieval handle.

It must not choose semantic summary or opaque-only CCR placeholder.

### Implementation tasks

1. Define a metadata dataclass in `headroom/proxy/exact_output_policy.py` or a new `headroom/proxy/tool_result_metadata.py`.
2. Add metadata-aware policy decision tests.
3. Add fallback text heuristics for clients/tools that do not provide metadata.
4. Add logging/metrics to prove whether a decision was metadata-based or heuristic-based.

### Acceptance criteria

- Metadata can force exact protection without relying on regex/classifier guesses.
- Missing metadata falls back to conservative heuristics.
- Tests cover both metadata-present and metadata-absent paths.

## 15. Content value aware budgets

### Goal

Replace one-size-fits-all size thresholds with content-class budgets. A 12KB source snippet may be worth preserving exactly; a 12KB generic web page may be safe to summarize.

### Proposed budget table

| Content class | Default under-budget behavior | Default over-budget behavior | Suggested budget |
|---|---|---|---:|
| `line_numbered_source` | exact passthrough | exact range truncation + continuation | 24KB |
| `symbol_source` | exact passthrough | exact symbol/file chunk truncation | 32KB |
| `grep_matches` | exact passthrough | exact top-N + offset hint | 16KB |
| `git_diff` | exact passthrough | exact file/hunk truncation | 32KB |
| `test_failure` | exact passthrough | exact head+tail failure excerpt | 24KB |
| `stack_trace` | exact passthrough | exact head+tail frames | 16KB |
| `json_api_response` | exact passthrough if small | structural elision only if safe | 16KB |
| `ordinary_terminal_log` | compressible | semantic/log compression | 8KB |
| `generic_web_text` | compressible | semantic compression | 8KB |
| `chat_prose` | compressible | semantic compression | 8KB |

### Implementation tasks

1. Add `ExactContextProtectionConfig` fields for per-class budgets.
2. Add `budget_for_content_class(content_class)` helper.
3. Ensure protected classes use exact truncation, not semantic compression.
4. Add metrics by class and decision.

### Acceptance criteria

- Source/debug outputs receive larger exact budgets than generic prose.
- Ordinary large logs are still compressed.
- Config can tune budgets without code changes.

## 16. Already-compacted output protection

### Problem

Some tools already reduce output before Headroom sees it:

- `read_file(offset, limit)` returns a bounded exact range;
- `search_files(limit=N)` returns top matches;
- `codegraph_explore(maxFiles=N)` returns selected relevant files/symbols;
- `rtk` returns compressed shell output;
- test runners may already show only failure summaries.

Applying another lossy compression pass can destroy the tool's deliberate shape.

### Policy

If `already_compacted=true`, Headroom should prefer:

1. exact passthrough under class budget;
2. exact truncation over semantic compression;
3. semantic compression only if `safe_to_summarize=true`.

### Implementation tasks

1. Teach policy to identify known already-compacted tools.
2. Add metadata support for `already_compacted`.
3. Add regression tests for double-compression prevention.

### Acceptance criteria

- Bounded `read_file` ranges are not compressed again.
- `codegraph_node` exact symbol bodies are not replaced by opaque handles under budget.
- `search_files` top-N results remain exact/paginated.

## 17. Adaptive coding/debugging context policies

### Goal

Let Headroom use different compression strategies for different task types.

Coding/debugging sessions need stronger exact preservation than casual chat or web research. The proxy can expose explicit policy profiles and also auto-detect common development workflows.

### Proposed header

```text
x-headroom-context-policy: exact-tools
```

Supported policies:

```text
default
coding
debugging
exact-tools
low-cost
research
```

### Initial policy behavior

| Policy | Exact tool budget | Semantic compression aggressiveness | Use case |
|---|---:|---:|---|
| `default` | medium | medium | current general behavior |
| `coding` | high | medium-low for source/debug | code inspection/editing |
| `debugging` | high for stack/test output | low for diagnostics | failure investigation |
| `exact-tools` | highest for local tools | low for exact classes | agent development workflows |
| `low-cost` | low | high | token-constrained chat/research |
| `research` | medium | medium-high | long web/doc context |

### Auto-detection signals

- Frequent `read_file`, `search_files`, `codegraph_*`, `git diff`, `pytest` outputs.
- Active project workdir or repository context.
- Requests containing tool-result blocks with source paths.
- Agent/client stack header identifying coding agent.

### Implementation tasks

1. Add context policy parser for header/env/config.
2. Add policy profile to exact-output decision input.
3. Add metrics showing active policy.
4. Ensure explicit header overrides auto-detection.

### Acceptance criteria

- A coding profile can preserve more exact tool output without changing global defaults.
- Low-cost profile still enables aggressive compression for non-coding tasks.
- `/stats` shows active policy counts.

## 18. Refetch-loop and friction detection

### Goal

Detect when compression likely caused the agent to refetch the same information through smaller calls.

Observed anti-pattern:

```text
read or codegraph output is compressed -> agent cannot inspect exact lines -> agent issues many tiny terminal/read_file snippets against same file.
```

### Detection heuristics

Within a session/window, track:

- repeated reads of the same path with small ranges;
- terminal snippets that only print selected file lines;
- repeated `search_files`/`read_file` calls after a protected output was compressed;
- CCR placeholder emitted, followed by same-file/range retrieval attempts;
- high ratio of local-inspection calls to completed task progress.

### Metrics

```text
headroom_refetch_loop_suspected_total
headroom_refetch_loop_same_file_reads_total
headroom_refetch_loop_after_ccr_placeholder_total
headroom_compression_friction_score
```

### Adaptive response

When friction is detected:

1. Raise exact budget for source/debug outputs for the session.
2. Disable opaque-only CCR for exact classes for N minutes.
3. Prefer exact truncation with continuation hints.
4. Emit a debug event explaining adaptation.

### Implementation tasks

1. Add lightweight per-session inspection history.
2. Add pattern detector for same-file small reads.
3. Add adaptive policy override with TTL.
4. Add stats/debug visibility.

### Acceptance criteria

- Synthetic test reproduces repeated small reads and triggers adaptation.
- Adaptation is scoped to session, not global.
- Compression remains active for ordinary prose/logs.

## 19. Compression decision diagnostics

### Goal

Make compression decisions inspectable. If a tool result is compressed, users and developers should know why.

### Add debug endpoint

```text
GET /debug/compression-decisions
```

Loopback-only, with query params:

```text
?limit=50&content_class=source_code&session_id=...
```

Response shape:

```json
{
  "decisions": [
    {
      "timestamp": "2026-06-08T00:00:00Z",
      "request_id": "...",
      "session_id": "...",
      "tool_name": "codegraph_explore",
      "content_class": "source_code",
      "context_policy": "coding",
      "raw_chars": 23600,
      "decision": "exact_truncate",
      "reason": "protected_exact_over_budget",
      "budget_chars": 16000,
      "metadata_source": "heuristic",
      "raw_handle": "c02e3a2240ff",
      "suggested_next_action": "retrieve_raw offset=16000 limit=7600"
    }
  ]
}
```

### Add response/debug metadata

Where safe, include internal metadata in logs or debug response fields:

```json
{
  "headroom_compression_decision": {
    "decision": "exact_passthrough",
    "content_class": "line_numbered_source",
    "reason": "under_exact_budget"
  }
}
```

Do not inject this into upstream LLM-visible content unless explicitly configured; prefer logs/stats/debug endpoints.

### Acceptance criteria

- Developers can explain why a specific output was compressed or preserved.
- Metrics aggregate decision reasons.
- Debug endpoint is loopback/auth protected.

## 20. Raw retrieval should be agent-friendly

### Goal

If Headroom emits a handle, the next step should be obvious and machine-readable.

### Required raw handle metadata

Any exact-class handle should include:

```json
{
  "raw_handle": "...",
  "raw_chars": 23600,
  "shown_chars": 16000,
  "has_more": true,
  "next_offset": 16000,
  "suggested_retrieval": {
    "method": "POST",
    "path": "/v1/retrieve/raw",
    "body": {"handle": "...", "offset": 16000, "limit": 12000}
  }
}
```

### Retrieval requirements

- exact content only;
- support offset/limit;
- stable handle TTL or clear expiry message;
- include content hash/checksum for verification if cheap;
- preserve line numbers if the original had line numbers;
- never return semantic summaries from raw retrieval.

### Acceptance criteria

- Agent can retrieve the next exact slice without guessing path/offset.
- Expired handles return actionable errors.
- Retrieval is observable in `/stats` and debug logs.

## 21. Tool-output shaping API

### Goal

Coordinate with local tools so they can produce Headroom-friendly exact outputs.

### Desired tool capabilities

For tools like `codegraph_explore`, `codegraph_node`, `read_file`, and `search_files`, support parameters or metadata equivalent to:

```json
{
  "max_output_chars": 12000,
  "exact": true,
  "no_semantic_compression": true,
  "already_compacted": true
}
```

### Headroom behavior

If a tool says `no_semantic_compression=true`, Headroom respects it unless a hard global emergency cap is reached. In that case, Headroom uses exact truncation with retrieval metadata.

### Implementation tasks

1. Define the metadata contract in Headroom docs.
2. Add support in policy now, even before all tools emit it.
3. Add integration tests with synthetic tool metadata.
4. Later coordinate Hermes/tool runtime changes to emit metadata.

### Acceptance criteria

- Headroom is ready to consume exact-output metadata from tools.
- Current tools still work through heuristics.
- Future tools can avoid regex-based classification entirely.

## 22. Agent-task efficiency benchmark

### Goal

Measure whether compression helps or harms real coding-agent workflows.

### Benchmark design

Create a deterministic local benchmark with tasks such as:

1. Find where `/v1/compress` is registered and explain handler flow.
2. Locate a failing test and identify the exact assertion.
3. Inspect a route registration file and one handler method.
4. Review a diff and identify risky hunks.
5. Debug a traceback from a fixture.

For each task, run with policy variants:

- current/default compression;
- exact-tools profile;
- no compression baseline;
- low-cost aggressive compression.

Collect:

```json
{
  "task_id": "find_compress_route",
  "policy": "exact-tools",
  "input_tokens_sent": 123456,
  "tokens_saved": 45678,
  "tool_calls_total": 14,
  "extra_refetch_calls": 0,
  "terminal_source_snippet_calls": 0,
  "ccr_placeholders_seen": 1,
  "raw_retrieval_calls": 1,
  "answer_correct": true,
  "latency_seconds": 42.1
}
```

### Success metric

Optimize for:

```text
lowest total cost subject to correctness and no pathological refetch loop
```

Do not optimize only for `tokens_saved`.

### Implementation tasks

1. Add fixtures under `benchmarks/scenarios/agent_inspection.py` or a similar location.
2. Add a benchmark runner that replays tool-output payloads through compression policy.
3. Add a report comparing policies.
4. Use results to tune default budgets.

### Acceptance criteria

- Benchmark catches the observed failure mode where exact outputs become unusable.
- Exact-tools profile reduces refetch calls versus current behavior.
- Default policy remains cost-effective for non-coding context.

## 23. Safety and privacy for richer metadata

Richer tool metadata can contain paths, project names, and potentially sensitive file names. Treat metadata as operationally sensitive.

Requirements:

1. Do not include raw paths in external telemetry by default.
2. Hash or redact paths for remote/aggregate metrics.
3. Keep full metadata only in local debug logs or loopback endpoints.
4. Document privacy behavior.
5. Respect stateless mode where filesystem persistence is disabled.

Acceptance:

- Telemetry tests verify no raw source paths leak into remote aggregate payloads.
- Debug endpoints remain loopback/auth protected.

## 24. Expanded implementation sequence

After the MVP from Part I, implement Part II in this order:

1. Add metadata dataclasses and metadata-aware policy decisions.
2. Add content-class-specific budgets.
3. Add already-compacted output protection.
4. Add `x-headroom-context-policy` parsing and policy profiles.
5. Add compression decision ring buffer and `/debug/compression-decisions`.
6. Add raw retrieval metadata improvements.
7. Add refetch-loop detection and session-scoped adaptive exact budget.
8. Add agent-task efficiency benchmark.
9. Add privacy/redaction tests for metadata and telemetry.
10. Tune defaults based on benchmark results.

## 25. Expanded acceptance criteria

The full solution is acceptable when all of these are true:

1. Coding-agent source inspection no longer relies on terminal snippets to work around compression.
2. Exact local tool outputs are preserved or exact-truncated with retrieval hints.
3. Compression still reduces token usage for low-risk prose/log/web contexts.
4. `/stats` and `/metrics` expose decision counts by content class and reason.
5. Developers can inspect recent compression decisions locally.
6. Headroom can consume explicit tool metadata and falls back to heuristics when absent.
7. Adaptive policy reduces repeated same-file refetch loops in tests.
8. Agent-task benchmark shows lower or equal total task cost at equal correctness versus no-compression baseline.
9. Remote telemetry does not leak raw paths or sensitive metadata.
10. Documentation explains how to choose `default`, `coding`, `debugging`, `exact-tools`, and `low-cost` policies.

## 26. Revised definition of done

This project should not be considered done after only implementing endpoints or simple exact passthrough. It is done when Headroom can demonstrate both:

1. Token/cost savings remain meaningful.
2. Coding-agent workflow quality is preserved.

Evidence should include:

- focused tests;
- policy regression tests;
- endpoint tests;
- stats/debug visibility;
- at least one agent-task benchmark report;
- a short before/after analysis showing reduced refetch/terminal-snippet behavior.
