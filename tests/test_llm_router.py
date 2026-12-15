from __future__ import annotations

import json
from typing import Any

import pytest
from pydantic import BaseModel

from app.config import Settings
from app.core.llm_router import (
    LLMMessage,
    LLMRouter,
    ModelTier,
    TokenBudgetExceededError,
)


class DummyReviewOutput(BaseModel):
    severity: str
    summary: str


async def test_llm_router_tier_routing_and_usage_tracking(test_settings: Settings) -> None:
    recorded_calls: list[dict[str, Any]] = []

    async def fake_completion(**kwargs: Any) -> dict[str, Any]:
        recorded_calls.append(kwargs)
        model = kwargs["model"]
        return {
            "choices": [
                {
                    "message": {"content": f"response from {model}"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": 100,
                "completion_tokens": 40,
                "total_tokens": 140,
            },
        }

    router = LLMRouter.from_settings(
        test_settings,
        completion_fn=fake_completion,
        cost_fn=lambda _resp: 0.0015,
    )

    fast_resp = await router.complete(
        tier=ModelTier.FAST,
        messages=[LLMMessage(role="user", content="quick check")],
        pr_run_id="run-123",
    )
    reasoning_resp = await router.complete(
        tier="reasoning",
        messages=[LLMMessage(role="user", content="deep security review")],
        pr_run_id="run-123",
    )

    assert fast_resp.model == "gpt-4o-mini"
    assert fast_resp.tier is ModelTier.FAST
    assert fast_resp.usage.prompt_tokens == 100
    assert fast_resp.usage.completion_tokens == 40
    assert fast_resp.usage.total_tokens == 140
    assert fast_resp.usage.cost_usd == pytest.approx(0.0015)
    assert fast_resp.usage.latency_ms >= 0.0

    assert reasoning_resp.model == "claude-3-7-sonnet-20250219"
    assert reasoning_resp.tier is ModelTier.REASONING

    totals = router.total_usage()
    assert totals.prompt_tokens == 200
    assert totals.completion_tokens == 80
    assert totals.total_tokens == 280
    assert totals.cost_usd == pytest.approx(0.003)
    assert len(recorded_calls) == 2


async def test_llm_router_complete_structured(test_settings: Settings) -> None:
    async def fake_json_completion(**kwargs: Any) -> dict[str, Any]:
        assert kwargs.get("response_format") == {"type": "json_object"}
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps({"severity": "low", "summary": "Looks clean"})
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 50, "completion_tokens": 15, "total_tokens": 65},
        }

    router = LLMRouter.from_settings(
        test_settings,
        completion_fn=fake_json_completion,
        cost_fn=lambda _resp: 0.0005,
    )

    parsed, raw = await router.complete_structured(
        tier=ModelTier.BALANCED,
        messages=[LLMMessage(role="user", content="review this")],
        response_model=DummyReviewOutput,
        pr_run_id="run-456",
    )

    assert parsed.severity == "low"
    assert parsed.summary == "Looks clean"
    assert raw.model == "gpt-4o"
    assert raw.usage.total_tokens == 65


async def test_llm_router_token_budget_guard(test_settings: Settings) -> None:
    async def should_not_be_called(**_kwargs: Any) -> dict[str, Any]:
        raise AssertionError("Completion function must not be called when budget is exhausted")

    router = LLMRouter.from_settings(test_settings, completion_fn=should_not_be_called)

    with pytest.raises(TokenBudgetExceededError):
        await router.complete(
            tier=ModelTier.FAST,
            messages=[LLMMessage(role="user", content="hello")],
            used_tokens=150_000,
            token_budget=150_000,
        )
