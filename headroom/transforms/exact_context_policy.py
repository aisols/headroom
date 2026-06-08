"""Exact-context protection policy for coding-agent tool outputs.

This module keeps provider-specific message parsing separate from compression
routing.  The policy is intentionally conservative: when a tool result looks
like an exact file read or known source-of-truth path, the router should pass it
through verbatim instead of letting age/context-pressure heuristics compress it.
"""

from __future__ import annotations

import fnmatch
import json
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from ..config import ExactContextProtectionConfig

READ_LIKE_TOOL_NAMES: frozenset[str] = frozenset(
    name.casefold()
    for name in (
        "Read",
        "read",
        "read_file",
        "ReadFile",
        "view",
        "open_file",
        "filesystem_read",
        "file_read",
    )
)


@dataclass(frozen=True)
class ToolMetadata:
    """Normalized metadata for a tool call/tool result pair."""

    tool_name: str | None = None
    tool_call_id: str | None = None
    file_path: str | None = None
    read_offset: int | None = None
    read_limit: int | None = None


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


@dataclass(frozen=True)
class ExactContextDecision:
    protect: bool
    reason: str | None
    content_class: str | None
    confidence: float
    allow_lifecycle_replacement: bool
    allow_ccr_autoexpand: bool


_NO_PROTECTION = ExactContextDecision(
    protect=False,
    reason=None,
    content_class="unknown",
    confidence=0.0,
    allow_lifecycle_replacement=True,
    allow_ccr_autoexpand=False,
)


_PATH_KEYS = ("path", "file_path", "filepath", "filename", "uri")
_OFFSET_KEYS = ("offset", "start", "start_line", "line", "line_offset")
_LIMIT_KEYS = ("limit", "end", "end_line", "num_lines")


def is_read_like_tool(tool_name: str | None) -> bool:
    return bool(tool_name and tool_name.casefold() in READ_LIKE_TOOL_NAMES)


def build_tool_metadata_map(messages: list[dict[str, Any]]) -> dict[str, ToolMetadata]:
    """Build a provider-neutral tool_call_id -> metadata map.

    Supports OpenAI-style assistant ``tool_calls`` and Anthropic content-block
    ``tool_use`` entries.  Unknown/malformed argument payloads are tolerated and
    simply produce name-only metadata.
    """

    metadata: dict[str, ToolMetadata] = {}
    for msg in messages:
        if not isinstance(msg, dict):
            continue

        # OpenAI format: assistant.tool_calls[].function.{name,arguments}
        for tool_call in msg.get("tool_calls") or []:
            if not isinstance(tool_call, dict):
                continue
            tool_call_id = tool_call.get("id")
            if not tool_call_id:
                continue
            function = tool_call.get("function") or {}
            if not isinstance(function, dict):
                function = {}
            tool_name = function.get("name") or tool_call.get("name")
            args = _parse_arguments(function.get("arguments") or tool_call.get("arguments"))
            metadata[str(tool_call_id)] = _metadata_from_args(str(tool_call_id), tool_name, args)

        # Anthropic format: content[].type == tool_use
        content = msg.get("content")
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict) or block.get("type") != "tool_use":
                    continue
                tool_call_id = block.get("id")
                if not tool_call_id:
                    continue
                tool_name = block.get("name")
                args = _parse_arguments(block.get("input"))
                metadata[str(tool_call_id)] = _metadata_from_args(str(tool_call_id), tool_name, args)

    return metadata


def classify_exact_context(
    exact_input: ExactContextInput,
    config: ExactContextProtectionConfig | None = None,
) -> ExactContextDecision:
    """Return whether a tool/text output must remain exact."""

    cfg = config or ExactContextProtectionConfig()
    if not cfg.enabled:
        return _NO_PROTECTION

    tool_name = exact_input.tool_name
    path = exact_input.file_path

    if cfg.protect_source_of_truth_paths and is_source_of_truth_path(path, cfg.source_path_patterns):
        return _decision("source_of_truth_path", _class_for_path(path), 0.98, cfg)

    if is_read_like_tool(tool_name):
        if (exact_input.read_offset is not None or exact_input.read_limit is not None):
            if cfg.protect_partial_file_reads:
                return _decision("partial_file_read", "file_read", 0.95, cfg)
        elif cfg.protect_full_file_reads:
            return _decision("full_file_read", _class_for_path(path) or "file_read", 0.95, cfg)

    # MVP keeps content classification off unless configured; this lightweight
    # high-confidence classifier is useful for pathless schemas/diffs/docs but
    # deliberately avoids broad prose/log matches.
    if cfg.protect_source_of_truth_content and cfg.content_classifier_mode != "off":
        content_decision = classify_source_of_truth_content(exact_input.content, cfg)
        if content_decision.protect:
            return content_decision

    return _NO_PROTECTION


def is_source_of_truth_path(path: str | None, patterns: tuple[str, ...]) -> bool:
    if not path:
        return False
    normalized = _normalize_path(path)
    basename = PurePosixPath(normalized).name
    for pattern in patterns:
        pat = _normalize_path(pattern)
        if fnmatch.fnmatchcase(normalized.casefold(), pat.casefold()):
            return True
        if "/" not in pat and fnmatch.fnmatchcase(basename.casefold(), pat.casefold()):
            return True
    return False


def classify_source_of_truth_content(
    content: str,
    config: ExactContextProtectionConfig | None = None,
) -> ExactContextDecision:
    cfg = config or ExactContextProtectionConfig()
    sample = content[:12000]
    lower = sample.casefold()

    schema_markers = (
        "openapi:",
        "swagger:",
        '"$schema"',
        "type query {",
        'syntax = "proto3"',
        "create table",
    )
    if any(marker in lower for marker in schema_markers):
        return _decision("schema_or_api_contract", "schema", 0.96, cfg)

    if (
        "diff --git" in lower
        or "*** begin patch" in lower
        or ("@@" in sample and "*** update file:" in lower)
        or ("@@" in sample and "--- a/" in sample and "+++ b/" in sample)
    ):
        return _decision("diff_or_patch", "diff_patch", 0.95, cfg)

    source_headings = (
        "# goal",
        "# plan",
        "# architecture",
        "# requirements",
        "# acceptance criteria",
        "# design",
        "# migration plan",
        "# system instructions",
        "# agent instructions",
    )
    heading_hit = any(h in lower for h in source_headings)
    imperative_hits = sum(
        1
        for marker in ("must", "should", "do not", "never", "always", "acceptance:", "phase 1", "phase 2")
        if marker in lower
    )
    checkbox_hit = "- [ ]" in sample
    if heading_hit and (imperative_hits >= 1 or checkbox_hit or len(sample) > 500):
        reason = "agent_instruction_file" if "instructions" in lower else "source_of_truth_content"
        cls = "agent_instruction" if "instructions" in lower else "source_of_truth_doc"
        return _decision(reason, cls, 0.9, cfg)

    return _NO_PROTECTION


def _decision(
    reason: str,
    content_class: str | None,
    confidence: float,
    config: ExactContextProtectionConfig,
) -> ExactContextDecision:
    return ExactContextDecision(
        protect=True,
        reason=reason,
        content_class=content_class,
        confidence=confidence,
        allow_lifecycle_replacement=config.allow_stale_read_replacement,
        allow_ccr_autoexpand=config.autoexpand_source_of_truth_ccr,
    )


def _metadata_from_args(
    tool_call_id: str,
    tool_name: Any,
    args: dict[str, Any],
) -> ToolMetadata:
    return ToolMetadata(
        tool_name=str(tool_name) if tool_name is not None else None,
        tool_call_id=tool_call_id,
        file_path=_extract_first(args, _PATH_KEYS),
        read_offset=_extract_int(args, _OFFSET_KEYS),
        read_limit=_extract_int(args, _LIMIT_KEYS),
    )


def _parse_arguments(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _extract_first(args: dict[str, Any], keys: tuple[str, ...]) -> str | None:
    for key in keys:
        value = args.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _extract_int(args: dict[str, Any], keys: tuple[str, ...]) -> int | None:
    for key in keys:
        value = args.get(key)
        if isinstance(value, bool) or value is None:
            continue
        if isinstance(value, int):
            return value
        if isinstance(value, str):
            try:
                return int(value)
            except ValueError:
                continue
    return None


def _normalize_path(path: str) -> str:
    normalized = path.replace("\\", "/").strip()
    if normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def _class_for_path(path: str | None) -> str | None:
    if not path:
        return None
    name = PurePosixPath(_normalize_path(path)).name.casefold()
    if name in {"agents.md", "claude.md", "gemini.md", "llms.txt", "llms-full.txt", ".cursorrules"}:
        return "agent_instruction"
    if name.endswith((".json", ".yaml", ".yml", ".toml")):
        return "config"
    if name.endswith((".proto", ".graphql", ".graphqls")):
        return "api_contract"
    if name.endswith((".py", ".rs", ".go", ".ts", ".tsx", ".js", ".jsx", ".java", ".cpp", ".c", ".h")):
        return "source_code"
    return "source_of_truth_doc"
