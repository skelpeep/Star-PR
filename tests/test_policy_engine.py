from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from app.config import Settings
from app.core.llm_router import LLMRouter
from app.db.models import RiskLevel
from app.policy.engine import PolicyEngine, apply_escalation_only, match_glob_pattern
from app.policy.schema import PRPolicy, load_policy_yaml
from app.providers.base import ChangedFile, PRDiff


def _make_diff(
    files: list[tuple[str, int, int]],
    raw_diff: str = "",
) -> PRDiff:
    changed = [
        ChangedFile(filename=name, additions=add, deletions=delete, changes=add + delete)
        for name, add, delete in files
    ]
    return PRDiff(
        repo_full_name="acme/shop",
        pr_number=15,
        head_sha="sha-15",
        raw_diff=raw_diff,
        files=changed,
        total_additions=sum(add for _, add, _ in files),
        total_deletions=sum(delete for _, _, delete in files),
    )


def test_load_policy_yaml_and_example_file() -> None:
    default_policy = load_policy_yaml(None)
    assert default_policy.mode == "observe"
    assert default_policy.limits.max_steward_retries == 3
    assert default_policy.approvals.require_human_on_high_risk is True

    example_path = Path(__file__).resolve().parent.parent / ".pr-policy.example.yaml"
    example_policy = load_policy_yaml(example_path.read_text(encoding="utf-8"))
    assert example_policy.mode == "observe"
    assert "payment/**" in example_policy.risk_rules.high_risk_paths
    assert example_policy.approvals.auto_approve_medium_risk is True

    with pytest.raises(TypeError):
        load_policy_yaml("- not\n- a\n- mapping\n")


def test_match_glob_pattern() -> None:
    assert match_glob_pattern("auth/login.py", "auth/**") is True
    assert match_glob_pattern("auth/v2/oauth/token.py", "auth/**") is True
    assert match_glob_pattern("app/auth/login.py", "auth/**") is False
    assert match_glob_pattern("app/core/security/rbac.py", "**/security/**") is True
    assert match_glob_pattern("security/jwt.py", "**/security/**") is True
    assert match_glob_pattern("app/security/auth.py", "app/**/security/**") is True
    assert match_glob_pattern("app/core/security/auth.py", "app/**/security/**") is True
    assert match_glob_pattern("app_other/security/auth.py", "app/**/security/**") is False
    assert match_glob_pattern("a/b.py", "a/**/b.py") is True
    assert match_glob_pattern("a/x/y/b.py", "a/**/b.py") is True
    assert match_glob_pattern("ab.py", "a/**/b.py") is False
    assert match_glob_pattern("README.md", "*.md") is True
    assert match_glob_pattern("docs/arch/overview.md", "docs/**") is True
    assert match_glob_pattern(".github/workflows/ci.yml", ".github/workflows/**") is True


def test_deterministic_risk_tiers() -> None:
    engine = PolicyEngine()
    policy = PRPolicy()

    # LOW: docs/tests within auto_approve_max_lines
    low_diff = _make_diff([("docs/guide.md", 12, 3), ("README.md", 2, 1)])
    low_res = engine.evaluate_deterministic(low_diff, policy, pr_title="Fix typo in docs")
    assert low_res.final_risk is RiskLevel.LOW
    assert low_res.review_depth == "quick"

    # MEDIUM: ordinary module optimization with no high-risk matches
    med_diff = _make_diff(
        [("app/services/recommendation.py", 25, 10)],
        raw_diff="diff --git a/app/services/recommendation.py b/app/services/recommendation.py\n+cache = {}\n",
    )
    med_res = engine.evaluate_deterministic(med_diff, policy, pr_title="Optimize cache lookup")
    assert med_res.final_risk is RiskLevel.MEDIUM
    assert med_res.review_depth == "standard"

    # HIGH via high-risk path
    high_path_diff = _make_diff([("payment/stripe_client.py", 5, 2)])
    high_path_res = engine.evaluate_deterministic(high_path_diff, policy)
    assert high_path_res.final_risk is RiskLevel.HIGH
    assert high_path_res.review_depth == "deep"
    assert "payment/stripe_client.py" in high_path_res.matched_high_risk_paths

    # HIGH via business-critical keyword inside ordinary path
    high_kw_diff = _make_diff(
        [("app/utils/helper.py", 4, 1)],
        raw_diff="diff --git a/app/utils/helper.py b/app/utils/helper.py\n+execute_refund(order_id)\n",
    )
    high_kw_res = engine.evaluate_deterministic(high_kw_diff, policy)
    assert high_kw_res.final_risk is RiskLevel.HIGH
    assert "refund" in high_kw_res.matched_keywords

    # HIGH via line count exceeding medium_risk_max_lines
    large_diff = _make_diff([("app/ui/theme.py", 350, 100)])
    large_res = engine.evaluate_deterministic(large_diff, policy)
    assert large_res.final_risk is RiskLevel.HIGH

    # HIGH via immutable server-enforced rule: modifying .pr-policy.yaml is ALWAYS HIGH
    weak_policy = PRPolicy.model_validate(
        {"risk_rules": {"high_risk_paths": [], "low_risk_paths": [".pr-policy.yaml"]}}
    )
    policy_change_diff = _make_diff([(".pr-policy.yaml", 2, 1)])
    policy_change_res = engine.evaluate_deterministic(policy_change_diff, weak_policy)
    assert policy_change_res.final_risk is RiskLevel.HIGH
    assert ".pr-policy.yaml" in policy_change_res.matched_high_risk_paths

    # HIGH via renaming a high-risk file into a low-risk path (previous_filename check)
    renamed_high_diff = PRDiff(
        repo_full_name="acme/shop",
        pr_number=16,
        head_sha="sha-16",
        raw_diff="",
        files=[
            ChangedFile(
                filename="docs/notes.md",
                previous_filename="auth/login.py",
                status="renamed",
                additions=1,
                deletions=1,
                changes=2,
            )
        ],
        total_additions=1,
        total_deletions=1,
    )
    renamed_high_res = engine.evaluate_deterministic(renamed_high_diff, policy)
    assert renamed_high_res.final_risk is RiskLevel.HIGH
    assert "auth/login.py" in renamed_high_res.matched_high_risk_paths

    # MEDIUM via renaming a non-low-risk source file into docs/ (must NOT be classified as LOW)
    renamed_med_diff = PRDiff(
        repo_full_name="acme/shop",
        pr_number=17,
        head_sha="sha-17",
        raw_diff="",
        files=[
            ChangedFile(
                filename="docs/helper.md",
                previous_filename="app/services/helper.py",
                status="renamed",
                additions=1,
                deletions=1,
                changes=2,
            )
        ],
        total_additions=1,
        total_deletions=1,
    )
    renamed_med_res = engine.evaluate_deterministic(renamed_med_diff, policy)
    assert renamed_med_res.final_risk is RiskLevel.MEDIUM


def test_apply_escalation_only_invariants() -> None:
    assert apply_escalation_only(RiskLevel.LOW, RiskLevel.HIGH) == (RiskLevel.HIGH, True, False)
    assert apply_escalation_only(RiskLevel.MEDIUM, RiskLevel.HIGH) == (RiskLevel.HIGH, True, False)
    assert apply_escalation_only(RiskLevel.HIGH, RiskLevel.LOW) == (RiskLevel.HIGH, False, True)
    assert apply_escalation_only(RiskLevel.MEDIUM, RiskLevel.LOW) == (RiskLevel.MEDIUM, False, True)
    assert apply_escalation_only(RiskLevel.MEDIUM, RiskLevel.MEDIUM) == (
        RiskLevel.MEDIUM,
        False,
        False,
    )


async def test_semantic_escalation_and_downgrade_blocking(test_settings: Settings) -> None:
    policy = PRPolicy()

    # Case 1: Deterministic MEDIUM escalated to HIGH by semantic classifier
    async def escalate_to_high(**_kwargs: Any) -> dict[str, Any]:
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "risk_level": "HIGH",
                                "impact_scope": "system_critical",
                                "reason": "Modifies settlement amount rounding logic in shared util",
                                "signals": ["financial_rounding", "shared_core_utility"],
                            }
                        )
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 90, "completion_tokens": 35, "total_tokens": 125},
        }

    router_esc = LLMRouter.from_settings(
        test_settings,
        completion_fn=escalate_to_high,
        cost_fn=lambda _r: 0.0004,
    )
    engine_esc = PolicyEngine(llm_router=router_esc)
    med_diff = _make_diff(
        [("app/utils/math_helper.py", 8, 4)],
        raw_diff="+def round_cents(v): return int(v)\n",
    )

    res_esc = await engine_esc.evaluate(med_diff, policy, pr_title="Update rounding helper")
    assert res_esc.deterministic_risk is RiskLevel.MEDIUM
    assert res_esc.semantic_risk is RiskLevel.HIGH
    assert res_esc.final_risk is RiskLevel.HIGH
    assert res_esc.escalated_by_semantic is True
    assert res_esc.downgrade_blocked is False
    assert res_esc.review_depth == "deep"
    assert res_esc.llm_usage is not None
    assert res_esc.llm_usage.total_tokens == 125

    # Case 2: Deterministic HIGH cannot be downgraded even if semantic model outputs LOW
    call_count = 0

    async def try_downgrade_to_low(**_kwargs: Any) -> dict[str, Any]:
        nonlocal call_count
        call_count += 1
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "risk_level": "LOW",
                                "impact_scope": "isolated",
                                "reason": "Looks like a tiny rename",
                                "signals": [],
                            }
                        )
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 60, "completion_tokens": 20, "total_tokens": 80},
        }

    router_down = LLMRouter.from_settings(
        test_settings,
        completion_fn=try_downgrade_to_low,
        cost_fn=lambda _r: 0.0,
    )
    engine_down = PolicyEngine(llm_router=router_down)
    high_diff = _make_diff([("payment/charge.py", 2, 2)])

    # Default behavior skips LLM call when deterministic is already HIGH
    res_skipped = await engine_down.evaluate(high_diff, policy)
    assert res_skipped.final_risk is RiskLevel.HIGH
    assert call_count == 0

    # Even when forced, downgrade attempt is strictly blocked
    res_blocked = await engine_down.evaluate(high_diff, policy, force_semantic_on_high=True)
    assert call_count == 1
    assert res_blocked.deterministic_risk is RiskLevel.HIGH
    assert res_blocked.semantic_risk is RiskLevel.LOW
    assert res_blocked.final_risk is RiskLevel.HIGH
    assert res_blocked.downgrade_blocked is True
