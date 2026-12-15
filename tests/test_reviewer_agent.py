from __future__ import annotations

import json
from typing import Any

import pytest

from app.agents.reviewer import ReviewerAgent, render_review_markdown
from app.config import Settings
from app.core.llm_router import LLMRouter, ModelTier
from app.db.models import RiskLevel
from app.policy.engine import PolicyEvaluationResult
from app.providers.base import ChangedFile, PRDiff


@pytest.mark.parametrize(
    ("risk_level", "expected_tier", "expected_model", "expected_depth"),
    [
        (RiskLevel.LOW, ModelTier.FAST, "gpt-4o-mini", "quick"),
        (RiskLevel.MEDIUM, ModelTier.BALANCED, "gpt-4o", "standard"),
        (RiskLevel.HIGH, ModelTier.REASONING, "claude-3-7-sonnet-20250219", "deep"),
    ],
)
async def test_reviewer_agent_routes_model_by_risk_and_parses_report(
    test_settings: Settings,
    risk_level: RiskLevel,
    expected_tier: ModelTier,
    expected_model: str,
    expected_depth: str,
) -> None:
    captured_models: list[str] = []

    async def fake_completion(**kwargs: Any) -> dict[str, Any]:
        captured_models.append(kwargs["model"])
        payload = {
            "summary": "Found one potential null check issue and one lint fix.",
            "issues": [
                {
                    "severity": "high",
                    "file": "app/service.py",
                    "line": 42,
                    "category": "bug",
                    "message": "Possible None dereference when user is missing.",
                    "suggestion": "Guard against None before accessing user.id.",
                    "auto_fixable": False,
                },
                {
                    "severity": "low",
                    "file": "app/service.py",
                    "line": 10,
                    "category": "style",
                    "message": "Unused import os.",
                    "suggestion": "Remove unused import.",
                    "auto_fixable": True,
                },
            ],
        }
        return {
            "choices": [{"message": {"content": json.dumps(payload)}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 200, "completion_tokens": 80, "total_tokens": 280},
        }

    router = LLMRouter.from_settings(
        test_settings,
        completion_fn=fake_completion,
        cost_fn=lambda _r: 0.002,
    )
    reviewer = ReviewerAgent(llm_router=router)

    diff = PRDiff(
        repo_full_name="acme/demo",
        pr_number=8,
        head_sha="sha-8",
        raw_diff="diff --git a/app/service.py b/app/service.py\n+import os\n",
        files=[ChangedFile(filename="app/service.py", additions=2, deletions=0, changes=2)],
        total_additions=2,
        total_deletions=0,
    )
    policy_res = PolicyEvaluationResult(
        final_risk=risk_level,
        deterministic_risk=risk_level,
        review_depth=expected_depth,  # type: ignore[arg-type]
        reasons=[f"Classified as {risk_level.value}"],
        changed_files_count=1,
        changed_lines_count=2,
    )

    result = await reviewer.review(
        diff=diff,
        policy_result=policy_res,
        pr_title="Improve service lookup",
        pr_run_id="run-rev-1",
    )

    assert captured_models == [expected_model]
    assert result.llm_response.tier is expected_tier
    assert result.output.risk_level is risk_level
    assert result.output.review_depth == expected_depth
    assert len(result.output.issues) == 2
    assert result.output.blocking_issues_count == 1
    assert result.output.has_auto_fixable_issues is True

    md = render_review_markdown(
        policy_result=policy_res,
        review_report=result.output,
        pr_run_id="run-rev-1",
        mode="observe",
        model_name=result.llm_response.model,
        total_tokens=result.llm_response.usage.total_tokens,
        total_cost_usd=result.llm_response.usage.cost_usd,
    )
    assert "observe-only" in md
    assert f"`{risk_level.value}`" in md
    assert "`app/service.py:42`" in md
    assert "run-rev-1" in md
    assert expected_model in md
