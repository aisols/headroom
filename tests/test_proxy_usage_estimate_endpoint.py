"""Tests for the count-only /v1/usage/estimate proxy endpoint."""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient

from headroom.proxy.server import ProxyConfig, create_app
from headroom.proxy.usage_estimator import estimate_usage_from_payload


@pytest.fixture
def client() -> TestClient:
    config = ProxyConfig(
        optimize=True,
        cache_enabled=False,
        rate_limit_enabled=False,
        cost_tracking_enabled=True,
    )
    app = create_app(config)
    with TestClient(app) as c:
        yield c


def test_usage_estimator_counts_chat_messages_without_mutating_payload() -> None:
    payload = {
        "model": "gpt-4o-mini",
        "messages": [{"role": "user", "content": "hello"}],
        "max_tokens": 100,
    }
    original = {"model": payload["model"], "messages": [dict(payload["messages"][0])], "max_tokens": 100}

    estimate = estimate_usage_from_payload(payload)

    assert payload == original
    assert estimate.model == "gpt-4o-mini"
    assert estimate.prompt_tokens > 0
    assert estimate.max_output_tokens == 100
    assert estimate.expected_output_tokens is None
    assert estimate.pipeline_invoked is False
    assert estimate.compressed is False
    assert estimate.tokens_saved == 0


def test_usage_estimate_endpoint_returns_tokens_cost_and_no_compression(client: TestClient) -> None:
    response = client.post(
        "/v1/usage/estimate",
        json={
            "model": "gpt-4o-mini",
            "messages": [{"role": "user", "content": "hello"}],
            "max_tokens": 100,
        },
    )

    assert response.status_code == 200
    data = response.json()
    assert data["object"] == "headroom.usage_estimate"
    assert data["model"] == "gpt-4o-mini"
    assert data["input"]["prompt_tokens"] > 0
    assert data["input"]["token_count_type"] == "estimated"
    assert data["output"]["max_output_tokens"] == 100
    assert data["output"]["expected_output_tokens"] is None
    assert data["cost"]["pricing_source"] == "litellm"
    assert "pricing_available" in data["cost"]
    assert data["compression"] == {
        "compressed": False,
        "pipeline_invoked": False,
        "tokens_saved": 0,
        "compression_ratio": 1.0,
    }


def test_usage_estimate_endpoint_rejects_missing_model(client: TestClient) -> None:
    response = client.post(
        "/v1/usage/estimate",
        json={"messages": [{"role": "user", "content": "hello"}]},
    )

    assert response.status_code == 400
    data = response.json()
    assert data["error"]["type"] == "invalid_request"
    assert "model" in data["error"]["message"]


def test_usage_estimate_endpoint_rejects_missing_messages(client: TestClient) -> None:
    response = client.post("/v1/usage/estimate", json={"model": "gpt-4o-mini"})

    assert response.status_code == 400
    data = response.json()
    assert data["error"]["type"] == "invalid_request"
    assert "messages" in data["error"]["message"]


def test_usage_estimate_endpoint_records_separate_stats_counter(client: TestClient) -> None:
    response = client.post(
        "/v1/usage/estimate",
        json={
            "model": "gpt-4o-mini",
            "messages": [{"role": "user", "content": "hello"}],
            "expected_output_tokens": 42,
        },
    )
    assert response.status_code == 200

    stats = client.get("/stats").json()
    assert stats["usage_estimates"]["requests_total"] == 1
    assert stats["usage_estimates"]["prompt_tokens_estimated"] > 0
    assert stats["usage_estimates"]["estimated_output_tokens"] == 42
    assert stats["tokens"]["saved"] == 0
