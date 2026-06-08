# GOAL: Proxy-side exact-context protection for coding-agent workflows

## 1. Problem

Headroom proxy автоматически сжимает контекст перед отправкой в LLM. Это экономит токены, но иногда сжимается контент, который агент должен видеть целиком и без искажений.

Особенно опасные случаи:

- агент читает план проекта;
- агент читает архитектуру;
- агент читает инструкции;
- агент читает требования;
- агент читит файл, который потом будет редактировать;
- агент читает schema/config/API contract;
- агент читает source-of-truth документ и должен следовать ему буквально.

Примеры файлов:

```text
PLAN.md
GOAL.md
ARCHITECTURE.md
DESIGN.md
SPEC.md
REQUIREMENTS.md
AGENTS.md
CLAUDE.md
GEMINI.md
llms.txt
README.md
docs/project-records/*.md
.cursorrules
.cursor/rules/*
OpenAPI schemas
JSON schemas
GraphQL schemas
protobuf files
YAML/TOML/JSON configs
```

Текущий риск:

- свежий Read может быть защищён;
- но старый Read в token mode / при context pressure может попасть в compression path;
- CCR делает сжатие обратимым, но агент должен понять, что оригинал нужен, и запросить его;
- на практике агент часто продолжает работать по compressed view и теряет детали.

Это ломает coding-agent workflows.

## 2. Goal

Сделать proxy-side защиту exact context, которая работает автоматически и не требует изменения поведения агентов.

После реализации прокси должен сам определять, что некоторый контент является exact-reference / source-of-truth, и не сжимать его lossy-методами.

Агенты не должны:

- добавлять специальные маркеры;
- использовать новые tool args;
- менять промпты;
- вручную вызывать CCR retrieve;
- знать о новой политике прокси;
- менять способ чтения файлов.

## 3. Non-goals

Эта работа НЕ включает:

- специальные no-compress маркеры;
- `<!-- HEADROOM:PRESERVE -->`;
- `<headroom:verbatim>`;
- новые инструкции агентам;
- новые обязанности для Claude/Codex/OpenCode/etc;
- изменение поведения инструментов Read/read_file со стороны агента;
- требование, чтобы агент сам классифицировал важность контента.

Эта работа также НЕ пытается полностью отключить compression.

Цель — сохранить агрессивное сжатие там, где оно безопасно, и автоматически защитить контент, где ошибка дорогая.

## 4. Core principle

Прокси должен различать два класса контента.

### 4.1 Low-risk compressible context

Можно сжимать агрессивно:

```text
Bash logs
test output
build output
npm/pip/uv install logs
server logs
long traceback repeats
web pages
large API JSON arrays
telemetry
large search result dumps
long generated output
dependency resolver output
```

### 4.2 High-risk exact-reference context

Нельзя сжимать lossy-методами по умолчанию:

```text
full file reads
source files read for editing
plans
architecture docs
requirements
acceptance criteria
agent instructions
project docs
schemas
API contracts
configs
diffs
patches
line-numbered file contents
markdown tables where structure matters
code/config blocks where indentation matters
```

Если прокси сомневается, для coding-agent workflow лучше сохранить exact content, чем получить token saving ценой неправильной реализации.

## 5. Desired proxy-side behavior

### 5.1 Full file Read/read_file outputs are protected by default

Если прокси видит результат полного чтения файла, он не должен сжимать этот output только из-за возраста, размера или context pressure.

Examples:

```text
Read(path="PLAN.md")
Read(path="src/foo.py")
read_file(path="docs/architecture.md")
read_file(path="config.yaml")
```

Default behavior:

```text
fresh full file read -> passthrough
old full file read -> passthrough
full file read in token mode -> passthrough
full file read beyond recent window -> passthrough
```

Allowed exceptions:

```text
stale read -> may be replaced by lifecycle CCR marker if file was edited later
superseded read -> may be replaced if explicitly enabled and safely covered
```

Important distinction:

- “old” is not enough reason to compress;
- only “provably stale/superseded” can justify replacement.

### 5.2 Partial file reads are protected by default

If an agent requested `offset` / `limit`, this usually means the selected range is intentional.

Default behavior:

```text
partial read -> passthrough
old partial read -> passthrough
```

Do not compress partial reads just because they are smaller pieces of a file.

### 5.3 Source-of-truth paths are protected automatically

The proxy should classify file paths and protect known source-of-truth files.

Initial built-in path patterns:

```text
AGENTS.md
CLAUDE.md
GEMINI.md
llms.txt
llms-full.txt
README.md
PLAN.md
GOAL.md
ARCHITECTURE.md
DESIGN.md
SPEC.md
SPECS.md
ROADMAP.md
REQUIREMENTS.md
SECURITY.md
CONTRIBUTING.md
CHANGELOG.md
MIGRATION.md
API.md
PROMPT.md
SYSTEM_PROMPT.md

docs/**/plan*
docs/**/goal*
docs/**/architecture*
docs/**/design*
docs/**/spec*
docs/**/requirements*
docs/**/roadmap*
docs/**/migration*
docs/**/api*
docs/project-records/**
.cursor/rules/**
.cursorrules
```

Matching should be case-insensitive where appropriate.

Expected behavior:

```text
Read("ARCHITECTURE.md") -> passthrough
Read("docs/project-records/phase-1.md") -> passthrough
Read("AGENTS.md") -> passthrough
Read(".cursorrules") -> passthrough
```

### 5.4 Source-of-truth content is protected even if path is missing

Sometimes path metadata may be unavailable or incomplete.

The proxy should inspect content and protect high-confidence source-of-truth documents.

Strong indicators:

```text
# Goal
# Plan
# Architecture
# Requirements
# Acceptance Criteria
# Design
# Migration Plan
# System Instructions
# Agent Instructions
MUST
SHOULD
Do not
Never
Always
Acceptance:
- [ ]
Phase 1
Phase 2
```

Schema/API indicators:

```text
openapi:
swagger:
"$schema":
type Query {
syntax = "proto3"
message SomeRequest
service SomeService
CREATE TABLE
```

Patch/diff indicators:

```text
diff --git
@@
--- a/
+++ b/
```

Config/code indicators:

````text
```json
```yaml
```toml
```python
```rust
```
````

Default behavior:

- high-confidence source-of-truth content -> passthrough;
- low-confidence content -> normal compression;
- avoid trying to summarize exact docs.

### 5.5 Token mode must not override exact-context protection

If Headroom is in token mode, exact-context safety should still apply.

Bad behavior:

```text
old Read is outside recent protection window -> compress it
```

Desired behavior:

```text
old Read of file -> still protected
old source-of-truth doc -> still protected
old Bash log -> compressible
old web output -> compressible
old large JSON API output -> compressible
```

The proxy can still be aggressive with low-risk outputs, but not with exact file reads.

### 5.6 Read lifecycle remains available but becomes the only safe read replacement path

Read lifecycle should be preserved and clarified.

Read states:

```text
fresh      -> preserve exact
stale      -> can be replaced because file changed after read
superseded -> can be replaced if later read fully covers earlier read
old        -> not a valid lifecycle state by itself
```

Default policy:

```text
fresh reads: preserve
old reads: preserve
stale reads: replace with CCR marker if enabled
superseded reads: conservative, disabled by default or protected for source docs
```

Important:

Age-based compression and lifecycle-based replacement should be separate mechanisms.

### 5.7 Existing CCR markers for source-of-truth content should be auto-expanded when safe

If previous turns already contain CCR markers for source-of-truth reads, proxy should not rely on the model to retrieve them manually.

Desired proxy behavior:

- detect CCR marker;
- look up CCR metadata;
- if marker refers to source-of-truth read, auto-expand if budget allows;
- if budget does not allow expansion, keep marker but log why.

Example:

```text
[Read content stale: docs/architecture.md was modified after this read. Retrieve original: hash=abc123]
```

If CCR metadata says:

```text
tool_name=Read
file_path=docs/architecture.md
content_class=source_of_truth
```

Then proxy should consider auto-expansion.

Default:

```text
autoexpand source-of-truth CCR = true
autoexpand logs/web/low-risk CCR = false
```

### 5.8 Compression should remain aggressive for known low-risk outputs

This work should not turn Headroom into passthrough mode.

Continue compressing:

```text
Bash logs
test logs
build logs
web fetches
large JSON arrays
package manager output
server output
search result dumps where not exact-edit critical
```

Acceptance should include token-saving regression checks.

## 6. Proposed implementation design

### 6.1 Add `ExactContextProtectionConfig`

Add config object, probably in:

```text
headroom/config.py
```

Suggested shape:

```python
@dataclass
class ExactContextProtectionConfig:
    enabled: bool = True

    protect_full_file_reads: bool = True
    protect_partial_file_reads: bool = True
    protect_source_of_truth_paths: bool = True
    protect_source_of_truth_content: bool = True

    compress_old_reads_by_age: bool = False
    compress_old_source_docs_by_age: bool = False

    allow_stale_read_replacement: bool = True
    allow_superseded_read_replacement: bool = False

    autoexpand_source_of_truth_ccr: bool = True

    source_path_patterns: tuple[str, ...] = (...)
    content_classifier_mode: str = "high_confidence"  # off | high_confidence | balanced
```

Default should be safe for coding agents.

### 6.2 Add provider-neutral exact-context policy module

Create:

```text
headroom/transforms/exact_context_policy.py
```

Responsibilities:

- classify tool result risk;
- classify path;
- classify content;
- return structured decision;
- provide reason strings for logging/metrics.

Suggested dataclasses:

```python
@dataclass(frozen=True)
class ExactContextInput:
    role: str
    tool_name: str | None
    tool_call_id: str | None
    file_path: str | None
    read_offset: int | None
    read_limit: int | None
    content: str
    provider: str | None = None
    message_index: int | None = None
    messages_from_end: int | None = None
```

```python
@dataclass(frozen=True)
class ExactContextDecision:
    protect: bool
    reason: str | None
    content_class: str | None
    confidence: float
    allow_lifecycle_replacement: bool
    allow_ccr_autoexpand: bool
```

Reason values:

```text
full_file_read
partial_file_read
source_of_truth_path
source_of_truth_content
agent_instruction_file
schema_or_api_contract
diff_or_patch
code_or_config_read
line_numbered_file_content
```

Content classes:

```text
file_read
source_of_truth_doc
agent_instruction
schema
api_contract
config
source_code
diff_patch
low_risk_log
unknown
```

### 6.3 Integrate policy into `ContentRouter`

Relevant file:

```text
headroom/transforms/content_router.py
```

Integration points:

1. OpenAI-style string tool messages:

```python
if role == "tool":
    ...
```

2. Anthropic content block tool results:

```python
if block_type == "tool_result":
    ...
```

3. Any text block compression path where content may represent exact source.

Policy must run before:

- age-based excluded-tool fallthrough;
- compression cache lookup;
- SmartCrusher;
- Kompress;
- CodeCompressor;
- SearchCompressor;
- LogCompressor;
- mixed compression.

Pseudo-flow:

```python
decision = exact_context_policy.classify(...)
if decision.protect:
    passthrough unchanged
    transforms_applied.append(f"router:protected:exact_context:{decision.reason}")
    route_counts[f"protected_{decision.reason}"] += 1
    continue
```

### 6.4 Stop age-based compression for Read/read_file by default

Current behavior to change:

- excluded tools are protected only within an adaptive recent window;
- old excluded-tool outputs can fall through to compression.

New behavior:

```text
Read/read_file outputs do not fall through to compression by age.
```

Implementation idea:

- distinguish read-like excluded tools from other excluded tools;
- for read-like tools, route through exact-context policy;
- if policy says protect, preserve;
- only stale/superseded lifecycle can replace.

Read-like tool names should include:

```text
Read
read
read_file
ReadFile
filesystem_read
file_read
```

The exact set should match provider integrations and common MCP/tool names.

### 6.5 Keep old-output compression for low-risk excluded tools if needed

Not every excluded tool should necessarily be protected forever.

But for MVP:

- Read/read_file: protected;
- Write/Edit: probably protected or small;
- Grep/search: conservative;
- Bash/log: compressible if not excluded in current config.

If there is existing logic that excludes Bash, decide explicitly:

- Either Bash is compressible by default;
- or Bash is excluded only for exact command outputs that are edit-critical.

The core requirement is that Read-like exact file content is not compressed by age.

### 6.6 Extend tool metadata extraction

The policy needs tool name and file path.

Current read_lifecycle already extracts metadata from:

- OpenAI tool calls;
- Anthropic tool_use blocks.

Reuse or factor this logic so ContentRouter can know:

```text
tool_call_id -> tool_name
tool_call_id -> file_path
tool_call_id -> offset
tool_call_id -> limit
```

Avoid duplicating inconsistent parsing.

Possible module:

```text
headroom/transforms/tool_metadata.py
```

Responsibilities:

- build tool metadata index;
- support OpenAI and Anthropic formats;
- expose normalized tool information.

### 6.7 CCR metadata enrichment

When storing compressed/replaced content in CCR, include metadata if available:

```text
tool_name
tool_call_id
file_path
read_offset
read_limit
content_class
exact_context_reason
provider
compression_strategy
```

This is needed for auto-expansion and observability.

If the current CCR store only stores original/compressed/hash, extend metadata carefully and keep backward compatibility.

### 6.8 CCR auto-expansion for source-of-truth entries

Add pre-send pass:

```text
detect CCR marker -> lookup metadata -> maybe expand
```

Behavior:

```text
if content_class is source_of_truth/agent_instruction/schema/config/source_code:
    expand if budget allows
else:
    keep marker
```

Budget guard:

- do not blindly exceed provider context;
- estimate token impact;
- if multiple source markers exist, prioritize:
  1. agent instructions;
  2. current plan/goal;
  3. architecture/spec;
  4. source/config/schema;
  5. older docs.

This can be a later phase if first PR focuses on preventing new bad compressions.

## 7. Configuration and defaults

Recommended default config:

```text
exact_context_protection.enabled = true

protect_full_file_reads = true
protect_partial_file_reads = true
protect_source_of_truth_paths = true
protect_source_of_truth_content = true

compress_old_reads_by_age = false
compress_old_source_docs_by_age = false

allow_stale_read_replacement = true
allow_superseded_read_replacement = false

autoexpand_source_of_truth_ccr = true
content_classifier_mode = high_confidence
```

Possible env vars:

```text
HEADROOM_EXACT_CONTEXT_PROTECTION=1
HEADROOM_PROTECT_FULL_FILE_READS=1
HEADROOM_PROTECT_SOURCE_PATHS=1
HEADROOM_PROTECT_SOURCE_CONTENT=1
HEADROOM_COMPRESS_OLD_READS=0
HEADROOM_COMPRESS_OLD_SOURCE_DOCS=0
HEADROOM_AUTOEXPAND_SOURCE_CCR=1
HEADROOM_EXACT_CONTEXT_CLASSIFIER=high_confidence
```

Aggressive mode can exist, but should be explicit:

```text
HEADROOM_COMPRESS_OLD_READS=1
```

Unsafe mode should require even more explicit opt-in:

```text
HEADROOM_COMPRESS_OLD_SOURCE_DOCS=1
```

## 8. Observability requirements

Add counters/reasons so operators understand why token savings changed.

Counters:

```text
protected_exact_context_total
protected_full_file_read_total
protected_partial_file_read_total
protected_source_of_truth_path_total
protected_source_of_truth_content_total
protected_agent_instruction_total
protected_schema_total
protected_config_total
protected_diff_patch_total
protected_code_or_config_read_total

compressed_old_low_risk_tool_total
compressed_stale_read_total
compressed_superseded_read_total

ccr_autoexpanded_source_total
ccr_autoexpand_skipped_budget_total
```

Route summary examples:

```text
4 protected exact context (2 full_file_read, 1 source_of_truth_path, 1 schema)
```

Debug log example:

```text
ContentRouter: exact context protected reason=source_of_truth_path path=docs/architecture.md tool=Read bytes=18422
```

This is important because the feature intentionally trades some token savings for correctness.

## 9. MVP implementation phases

### Phase 1: Protect Read/read_file from age-based compression

Scope:

- no content classifier yet;
- no auto-expansion yet;
- no marker support;
- no agent changes.

Tasks:

1. Identify all age-based fallthrough paths for excluded tools.
2. Add read-like tool detection.
3. Ensure read-like outputs do not compress by age.
4. Preserve lifecycle stale/superseded behavior.
5. Add tests for OpenAI-style tool messages.
6. Add tests for Anthropic `tool_result` blocks.
7. Add route counters.

Acceptance:

```text
Old full Read output remains exact.
Old partial Read output remains exact.
Token mode does not compress Read by age.
Bash/log outputs remain compressible.
Stale read lifecycle still works.
```

### Phase 2: Source-of-truth path protection

Scope:

- use tool metadata path;
- protect known important paths.

Tasks:

1. Add path pattern classifier.
2. Match source-of-truth paths case-insensitively.
3. Integrate into ContentRouter.
4. Add config for pattern list.
5. Add tests.

Acceptance:

```text
PLAN.md is protected.
ARCHITECTURE.md is protected.
AGENTS.md is protected.
docs/project-records/*.md is protected.
.cursorrules is protected.
Normal logs are not protected by this classifier.
```

### Phase 3: High-confidence content classifier

Scope:

- protect pathless source-of-truth content;
- avoid broad false positives.

Tasks:

1. Implement heading/keyword/schema/diff heuristics.
2. Keep classifier conservative.
3. Add tests for pathless content.
4. Add observability.

Acceptance:

```text
Pathless architecture doc is protected.
Pathless plan is protected.
Pathless OpenAPI schema is protected.
Pathless diff is protected.
Long pytest log is still compressible.
Long npm install log is still compressible.
```

### Phase 4: CCR metadata enrichment

Scope:

- store enough metadata for future auto-expansion.

Tasks:

1. Extend CCR store entries with optional metadata.
2. Store tool/path/content_class when available.
3. Preserve backward compatibility.
4. Add tests.

Acceptance:

```text
CCR entry for Read("docs/architecture.md") stores file_path and content_class.
Old CCR entries without metadata still work.
```

### Phase 5: Source-of-truth CCR auto-expansion

Scope:

- recover already-compressed source context without agent action.

Tasks:

1. Detect CCR markers before upstream request.
2. Lookup metadata.
3. Auto-expand protected source entries if budget allows.
4. Add prioritization.
5. Add logs/counters.
6. Add tests.

Acceptance:

```text
Source-of-truth CCR marker auto-expands without model asking.
Low-risk log CCR marker does not auto-expand.
Budget-limited auto-expansion logs skipped reason.
```

## 10. Detailed test plan

### 10.1 OpenAI-style messages

Input shape:

```json
{
  "role": "tool",
  "tool_call_id": "call_123",
  "content": "large exact file content..."
}
```

With previous assistant tool call metadata:

```json
{
  "role": "assistant",
  "tool_calls": [
    {
      "id": "call_123",
      "function": {
        "name": "Read",
        "arguments": "{\"path\":\"ARCHITECTURE.md\"}"
      }
    }
  ]
}
```

Expected:

```text
content unchanged
transform includes router:protected:exact_context:source_of_truth_path
no compressor invoked
```

### 10.2 Anthropic-style content blocks

Input shape:

```json
{
  "role": "user",
  "content": [
    {
      "type": "tool_result",
      "tool_use_id": "toolu_123",
      "content": "large exact file content..."
    }
  ]
}
```

With prior tool_use:

```json
{
  "type": "tool_use",
  "id": "toolu_123",
  "name": "Read",
  "input": {"path": "PLAN.md"}
}
```

Expected:

```text
tool_result content unchanged
protected reason recorded
```

### 10.3 Token mode regression

Setup:

```text
HEADROOM_MODE=token
old Read output appears far back in message list
```

Expected:

```text
old Read remains unchanged
old Bash log remains compressible
```

### 10.4 Full and partial reads

Cases:

```text
Read(path="src/foo.py")
Read(path="src/foo.py", offset=100, limit=200)
read_file(path="config.yaml")
```

Expected:

```text
all passthrough by default
```

### 10.5 Source-of-truth paths

Cases:

```text
PLAN.md
plan.md
docs/architecture/overview.md
docs/project-records/phase-2.md
AGENTS.md
CLAUDE.md
.cursorrules
.cursor/rules/main.md
```

Expected:

```text
protected_source_of_truth_path
```

### 10.6 Non-source low-risk outputs

Cases:

```text
pytest output with 20k lines
npm install output
server logs
web article
large JSON list from API
```

Expected:

```text
still compressible
```

### 10.7 Content classifier

Pathless content examples:

```text
# Architecture
...
## Components
...
## Data flow
...
```

```text
# Acceptance Criteria
- [ ] ...
- [ ] ...
```

```yaml
openapi: 3.0.0
paths:
  /v1/foo:
```

Expected:

```text
protected_source_of_truth_content
```

Negative examples:

```text
long log file
test progress output
web article prose
package manager output
```

Expected:

```text
not protected by exact-context classifier
```

### 10.8 Read lifecycle interaction

Cases:

1. Read file, then edit same file.

   Expected:

   ```text
   stale replacement allowed if configured
   marker says stale
   original stored in CCR
   ```

2. Read file, then unrelated edit.

   Expected:

   ```text
   read remains protected
   ```

3. Read file, then later full read same file.

   Expected:

   ```text
   superseded replacement only if enabled
   ```

4. Read `ARCHITECTURE.md`, then edit same file.

   Expected:

   ```text
   conservative behavior based on config
   stale marker allowed only if policy says so
   ```

## 11. Acceptance criteria

The project is complete when:

1. No agent behavior changes are required.
2. No explicit preserve/no-compress markers are needed.
3. Full file reads are protected by default.
4. Partial file reads are protected by default.
5. Source-of-truth paths are protected automatically.
6. High-confidence source-of-truth content is protected even without path metadata.
7. Token mode does not compress Read/read_file outputs by age alone.
8. Stale/superseded read lifecycle remains functional.
9. Low-risk outputs still compress normally.
10. CCR still works.
11. Source-of-truth CCR metadata is stored.
12. Source-of-truth CCR auto-expansion works if implemented in the selected phase.
13. Metrics/logs explain protection decisions.
14. Tests cover both OpenAI-style and Anthropic-style request formats.
15. Existing compression tests continue passing.
16. Token savings remain meaningful on logs/web/API outputs.

## 12. Success examples

### Example 1: Agent reads architecture

Input:

```text
Read("ARCHITECTURE.md")
```

Before:

```text
May be compressed later when old/context pressure.
```

After:

```text
Always preserved exact by proxy-side policy.
```

### Example 2: Agent reads source file for edit

Input:

```text
Read("src/service.py")
```

After:

```text
Preserved exact. Agent can use exact old_string later.
```

### Example 3: Long test log

Input:

```text
Bash("pytest -vv")
```

After:

```text
Still compressed if large/noisy.
```

### Example 4: Pathless plan content

Input content:

```text
# Plan
## Phase 1
- [ ] Add exact context policy
- [ ] Add tests
```

After:

```text
Protected by source_of_truth_content classifier.
```

### Example 5: Old Read in token mode

Input:

```text
Read output 80 messages ago
HEADROOM_MODE=token
```

After:

```text
Still preserved if read-like exact file content.
No age-based fallthrough.
```

## 13. Recommended first PR

First PR should be deliberately small.

Implement only:

1. Read/read_file age-based compression protection.
2. Source-of-truth path detection.
3. Integration into OpenAI and Anthropic tool-result paths.
4. Counters/reason strings.
5. Tests.

Do not include:

- special markers;
- agent instructions;
- large content classifier;
- CCR auto-expansion;
- broad refactors.

First PR acceptance:

```text
Old Read("PLAN.md") remains exact in token mode.
Old Read("src/foo.py") remains exact in token mode.
Bash logs still compress.
Tests pass.
```

## 14. Recommended second PR

Add high-confidence content classifier.

Scope:

- pathless plan;
- pathless architecture;
- pathless schema;
- diff/patch;
- agent instruction-like content.

Keep false positives conservative.

## 15. Recommended third PR

Add CCR metadata enrichment and source-of-truth auto-expansion.

Scope:

- store file_path/content_class in CCR;
- auto-expand source-of-truth markers if budget allows;
- log skipped expansion.

## 16. Risks and mitigations

### Risk: Reduced token savings

Protecting reads/docs will reduce savings.

Mitigation:

- keep logs/web/API outputs compressible;
- add metrics for protected token volume;
- allow explicit aggressive config.

### Risk: False positives

Some docs may be protected even though compression would be safe.

Mitigation:

- source path rules are configurable;
- content classifier starts high-confidence only;
- log protection reasons.

### Risk: False negatives

Some important content may still compress.

Mitigation:

- broaden classifier based on telemetry;
- use CCR metadata and auto-expansion;
- later, optionally add explicit markers as separate feature.

### Risk: Provider format complexity

OpenAI and Anthropic represent tools differently.

Mitigation:

- normalize tool metadata once;
- test both formats;
- avoid provider-specific policy duplication.

### Risk: Stale exact docs remain visible

If exact file was edited later, preserving old content can mislead model.

Mitigation:

- preserve read_lifecycle stale detection;
- stale replacement can still occur;
- marker must clearly say stale;
- source-of-truth stale behavior should be configurable.

## 17. Final desired product behavior

Headroom should continue to save tokens aggressively where compression is low-risk.

But for coding-agent workflows, proxy should automatically preserve exact context that agents are likely to rely on as source of truth.

The key rule:

```text
Never compress exact file reads by age alone.
```

Then:

```text
Protect source-of-truth paths.
Protect high-confidence source-of-truth content.
Use lifecycle only for provably stale/superseded reads.
Auto-expand source CCR where safe.
Keep compressing logs, web, build output, and large low-risk data.
```

This solves the issue on the proxy side without requiring any agent behavior changes.
