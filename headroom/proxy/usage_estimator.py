"""Count-only token and cost estimation for proxy utility endpoints.

This module deliberately does not invoke compression pipelines or upstream LLM
APIs. It estimates prompt tokens for OpenAI Chat Completions style payloads and
uses the existing proxy cost tracker pricing path when LiteLLM pricing is
available.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any, Literal

from headroom.providers.openai import OpenAIProvider
from headroom.proxy.cost import CostTracker

logger = logging.getLogger(__name__)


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
    warnings: list[str] = field(default_factory=list)
    compressed: bool = False
    pipeline_invoked: bool = False
    tokens_saved: int = 0
    compression_ratio: float = 1.0

    @property
    def assumed_output_tokens_for_cost(self) -> int | None:
        """Output-token assumption used for the output cost estimate."""
        if self.expected_output_tokens is not None:
            return self.expected_output_tokens
        return self.max_output_tokens

    def to_response_dict(self) -> dict[str, Any]:
        return {
            "object": "headroom.usage_estimate",
            "model": self.model,
            "input": {
                "prompt_tokens": self.prompt_tokens,
                "token_count_type": self.token_count_type,
                "tokenizer_backend": self.tokenizer_backend,
            },
            "output": {
                "expected_output_tokens": self.expected_output_tokens,
                "max_output_tokens": self.max_output_tokens,
                "assumed_output_tokens_for_cost": self.assumed_output_tokens_for_cost,
            },
            "cost": {
                "estimated_input_cost_usd": self.estimated_input_cost_usd,
                "estimated_output_cost_usd": self.estimated_output_cost_usd,
                "estimated_total_cost_usd": self.estimated_total_cost_usd,
                "pricing_source": self.pricing_source,
                "pricing_available": self.pricing_available,
            },
            "compression": {
                "compressed": self.compressed,
                "pipeline_invoked": self.pipeline_invoked,
                "tokens_saved": self.tokens_saved,
                "compression_ratio": self.compression_ratio,
            },
            "warnings": list(self.warnings),
        }


def _require_model(payload: dict[str, Any]) -> str:
    model = payload.get("model")
    if not isinstance(model, str) or not model.strip():
        raise ValueError("Missing required field: model")
    return model


def _require_messages(payload: dict[str, Any]) -> list[dict[str, Any]]:
    messages = payload.get("messages")
    if messages is None:
        raise ValueError("Missing required field: messages")
    if not isinstance(messages, list) or not all(isinstance(item, dict) for item in messages):
        raise ValueError("Field 'messages' must be a list of message objects")
    return messages


def _coerce_non_negative_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None


def _output_token_fields(payload: dict[str, Any]) -> tuple[int | None, int | None]:
    expected_output_tokens = _coerce_non_negative_int(payload.get("expected_output_tokens"))
    max_output_tokens = _coerce_non_negative_int(payload.get("max_completion_tokens"))
    if max_output_tokens is None:
        max_output_tokens = _coerce_non_negative_int(payload.get("max_tokens"))
    return expected_output_tokens, max_output_tokens


def _fallback_count_messages(messages: list[dict[str, Any]]) -> int:
    """Rough fallback: JSON chars / 4 plus chat framing overhead."""
    raw = json.dumps(messages, ensure_ascii=False, separators=(",", ":"))
    return max(1, len(raw) // 4 + len(messages) * 4 + 3)


def estimate_usage_from_payload(
    payload: dict[str, Any],
    *,
    provider: OpenAIProvider | None = None,
    cost_tracker: CostTracker | None = None,
) -> UsageEstimate:
    """Estimate tokens and cost for an OpenAI Chat Completions style payload.

    The input payload is read-only: callers can safely reuse it for the real
    request path. No compression, upstream calls, or savings accounting happen
    here.
    """
    model = _require_model(payload)
    messages = _require_messages(payload)
    expected_output_tokens, max_output_tokens = _output_token_fields(payload)
    warnings: list[str] = []

    token_count_type: Literal["exact", "estimated"] = "estimated"
    tokenizer_backend = "fallback_chars_per_token"
    try:
        counter = (provider or OpenAIProvider()).get_token_counter(model)
        prompt_tokens = int(counter.count_messages(messages))
        tokenizer_backend = type(counter).__name__
    except Exception as exc:
        logger.debug("Usage estimator token counter fallback for model %s: %s", model, exc)
        prompt_tokens = _fallback_count_messages(messages)
        warnings.append(
            f"Tokenizer unavailable for model {model!r}; used conservative character estimator."
        )

    tracker = cost_tracker or CostTracker()
    pricing_source = "litellm"
    estimated_input_cost_usd: float | None = None
    estimated_output_cost_usd: float | None = None

    try:
        estimated_input_cost_usd = tracker.estimate_cost(
            model=model,
            input_tokens=prompt_tokens,
            output_tokens=0,
        )
    except Exception as exc:  # pragma: no cover - defensive, tracker normally swallows pricing errors
        logger.debug("Input cost estimate failed for model %s: %s", model, exc)

    output_tokens_for_cost = expected_output_tokens if expected_output_tokens is not None else max_output_tokens
    if output_tokens_for_cost is not None:
        try:
            estimated_output_cost_usd = tracker.estimate_cost(
                model=model,
                input_tokens=0,
                output_tokens=output_tokens_for_cost,
            )
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug("Output cost estimate failed for model %s: %s", model, exc)

    cost_parts = [part for part in (estimated_input_cost_usd, estimated_output_cost_usd) if part is not None]
    pricing_available = bool(cost_parts)
    estimated_total_cost_usd = round(sum(cost_parts), 8) if cost_parts else None
    if not pricing_available:
        warnings.append(f"Pricing unavailable for model {model!r}; returned token estimate only.")

    return UsageEstimate(
        model=model,
        prompt_tokens=prompt_tokens,
        token_count_type=token_count_type,
        tokenizer_backend=tokenizer_backend,
        max_output_tokens=max_output_tokens,
        expected_output_tokens=expected_output_tokens,
        estimated_input_cost_usd=estimated_input_cost_usd,
        estimated_output_cost_usd=estimated_output_cost_usd,
        estimated_total_cost_usd=estimated_total_cost_usd,
        pricing_available=pricing_available,
        pricing_source=pricing_source,
        warnings=warnings,
    )
