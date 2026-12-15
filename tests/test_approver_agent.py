from __future__ import annotations

import json
from typing import Any

from app.agents.approver import ApproverAgent, render_decision_markdown
from app.agents.reviewer import ReviewIssue, ReviewReport
from app.agents.steward import StewardOutcome
from app.config import Settings
from app.core.llm_router import LLMRouter
from app.db.models import RiskLevel
from app.policy.engine import PolicyEvaluationResult
from app.policy.schema import PRPolicy
from app.providers.base import ChangedFile, CIStatus, PRDiff


def _sample_diff(filename: str = "README.md", lines: int = 4) -> PRDiff:
    return PRDiff(
        repo_full_name="acme/shop",
        pr_number=10,
        head_sha="sha-10",
        raw_diff=f"diff --git a/{filename} b/{filename}\n+change\n",
        files=[ChangedFile(filename=filename, additions=lines, deletions=0, changes=lines)],
        total_additions=lines,
        total_deletions=0,
    )


async def test_approver_deterministic_low_and_medium_auto_approve() -> None:
    approver = ApproverAgent(llm_router=None)
    policy = PRPolicy()
    green_ci = CIStatus(state="success", total_checks=2, passed_checks=2)

    # LOW risk -> AUTO_APPROVE
    low_policy_res = PolicyEvaluationResult(
        final_risk=RiskLevel.LOW,
        deterministic_risk=RiskLevel.LOW,
        review_depth="quick",
        reasons=["Docs only"],
    )
    low_report = ReviewReport(
        summary="Clean docs update.",
        risk_level=RiskLevel.LOW,
        review_depth="quick",
        issues=[],
    )
    low_res = await approver.decide(
        diff=_sample_diff("README.md", 5),
        policy=policy,
        policy_result=low_policy_res,
        review_report=low_report,
        ci_status=green_ci,
    )
    assert low_res.decision.decision == "AUTO_APPROVE"
    assert low_res.decision.used_llm is False

    # MEDIUM risk with green CI and no blocking/medium issues -> AUTO_APPROVE
    med_policy_res = PolicyEvaluationResult(
        final_risk=RiskLevel.MEDIUM,
        deterministic_risk=RiskLevel.MEDIUM,
        review_depth="standard",
        reasons=["Non-core module optimization"],
    )
    med_report = ReviewReport(
        summary="Clean cache refactor.",
        risk_level=RiskLevel.MEDIUM,
        review_depth="standard",
        issues=[],
    )
    med_res = await approver.decide(
        diff=_sample_diff("app/services/cache.py", 20),
        policy=policy,
        policy_result=med_policy_res,
        review_report=med_report,
        ci_status=green_ci,
    )
    assert med_res.decision.decision == "AUTO_APPROVE"

    # MEDIUM risk with failed CI -> REQUEST_CHANGES
    fail_ci = CIStatus(state="failure", total_checks=2, passed_checks=1, failed_checks=1)
    med_fail = await approver.decide(
        diff=_sample_diff("app/services/cache.py", 20),
        policy=policy,
        policy_result=med_policy_res,
        review_report=med_report,
        ci_status=fail_ci,
    )
    assert med_fail.decision.decision == "REQUEST_CHANGES"

    # MEDIUM risk with pending CI -> ESCALATE_TO_HUMAN
    pending_ci = CIStatus(state="pending", total_checks=1, pending_checks=1)
    med_pending = await approver.decide(
        diff=_sample_diff("app/services/cache.py", 20),
        policy=policy,
        policy_result=med_policy_res,
        review_report=med_report,
        ci_status=pending_ci,
    )
    assert med_pending.decision.decision == "ESCALATE_TO_HUMAN"


async def test_approver_high_risk_generates_checklist_and_never_auto_approves(
    test_settings: Settings,
) -> None:
    called_models: list[str] = []

    async def fake_reasoning(**kwargs: Any) -> dict[str, Any]:
        called_models.append(kwargs["model"])
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "summary": "Payment retry window changed; verify idempotency keys.",
                                "human_review_checklist": [
                                    {
                                        "area": "Payment Idempotency",
                                        "question": "Are Stripe idempotency keys preserved across retries?",
                                        "risk_reason": "Duplicate charges if retry key regenerates",
                                        "files": ["payment/stripe_client.py"],
                                    }
                                ],
                            }
                        )
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 180, "completion_tokens": 70, "total_tokens": 250},
        }

    router = LLMRouter.from_settings(
        test_settings,
        completion_fn=fake_reasoning,
        cost_fn=lambda _r: 0.002,
    )
    approver = ApproverAgent(llm_router=router)
    policy_res = PolicyEvaluationResult(
        final_risk=RiskLevel.HIGH,
        deterministic_risk=RiskLevel.HIGH,
        review_depth="deep",
        matched_high_risk_paths=["payment/stripe_client.py"],
        reasons=["Matched high-risk paths: payment/stripe_client.py"],
    )
    report = ReviewReport(
        summary="Deep review complete.",
        risk_level=RiskLevel.HIGH,
        review_depth="deep",
        issues=[],
    )

    res = await approver.decide(
        diff=_sample_diff("payment/stripe_client.py", 15),
        policy=PRPolicy(),
        policy_result=policy_res,
        review_report=report,
        ci_status=CIStatus(state="success", total_checks=1, passed_checks=1),
        pr_run_id="run-high-1",
    )

    assert called_models == [test_settings.llm_model_reasoning]
    assert res.decision.decision == "ESCALATE_TO_HUMAN"
    assert res.decision.used_llm is True
    assert len(res.decision.human_review_checklist) == 1
    assert res.decision.human_review_checklist[0].area == "Payment Idempotency"

    md = render_decision_markdown(
        policy_result=policy_res,
        review_report=report,
        ci_status=CIStatus(state="success", total_checks=1, passed_checks=1),
        decision=res.decision,
        pr_run_id="run-high-1",
        mode="observe",
        total_tokens=250,
        total_cost_usd=0.002,
    )
    assert "Human Deep Review Checklist" in md
    assert "Payment Idempotency" in md
    assert "observe-only" in md


async def test_approver_steward_escalation_and_boundary_medium(test_settings: Settings) -> None:
    # 1. Steward escalation overrides everything -> ESCALATE_TO_HUMAN
    approver_no_llm = ApproverAgent(llm_router=None)
    low_policy_res = PolicyEvaluationResult(
        final_risk=RiskLevel.LOW,
        deterministic_risk=RiskLevel.LOW,
        review_depth="quick",
    )
    steward_esc = StewardOutcome(
        status="ESCALATE_TO_HUMAN",
        summary="Guardrail blocked skip marker",
        attempts_used=1,
        escalation_reason="guardrail_violation",
    )
    res_esc = await approver_no_llm.decide(
        diff=_sample_diff(),
        policy=PRPolicy(),
        policy_result=low_policy_res,
        review_report=ReviewReport(
            summary="ok", risk_level=RiskLevel.LOW, review_depth="quick", issues=[]
        ),
        ci_status=CIStatus(state="success", total_checks=1, passed_checks=1),
        steward_outcome=steward_esc,
    )
    assert res_esc.decision.decision == "ESCALATE_TO_HUMAN"

    # 2. Boundary MEDIUM with medium-severity finding invokes REASONING tier
    async def boundary_llm(**kwargs: Any) -> dict[str, Any]:
        assert kwargs["model"] == test_settings.llm_model_reasoning
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "decision": "REQUEST_CHANGES",
                                "summary": "Medium complexity issue should be simplified first.",
                                "reasons": ["Unbounded cache growth"],
                                "human_review_checklist": [],
                            }
                        )
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 120, "completion_tokens": 40, "total_tokens": 160},
        }

    router = LLMRouter.from_settings(
        test_settings,
        completion_fn=boundary_llm,
        cost_fn=lambda _r: 0.001,
    )
    approver_llm = ApproverAgent(llm_router=router)
    med_policy_res = PolicyEvaluationResult(
        final_risk=RiskLevel.MEDIUM,
        deterministic_risk=RiskLevel.MEDIUM,
        review_depth="standard",
    )
    med_report_with_finding = ReviewReport(
        summary="One medium issue.",
        risk_level=RiskLevel.MEDIUM,
        review_depth="standard",
        issues=[
            ReviewIssue(
                severity="medium",
                file="app/cache.py",
                line=12,
                category="performance",
                message="Unbounded dict cache",
                suggestion="Use lru_cache(maxsize=512)",
                auto_fixable=False,
            )
        ],
    )
    res_boundary = await approver_llm.decide(
        diff=_sample_diff("app/cache.py", 10),
        policy=PRPolicy(),
        policy_result=med_policy_res,
        review_report=med_report_with_finding,
        ci_status=CIStatus(state="success", total_checks=1, passed_checks=1),
    )
    assert res_boundary.decision.decision == "REQUEST_CHANGES"
    assert res_boundary.decision.used_llm is True


async def test_approver_high_risk_never_falls_through_to_medium_when_require_human_disabled() -> (
    None
):
    from app.policy.schema import ApprovalPolicy

    approver = ApproverAgent(llm_router=None)
    policy = PRPolicy(
        approvals=ApprovalPolicy(
            require_human_on_high_risk=False,
            auto_approve_medium_risk=True,
        )
    )
    high_policy_res = PolicyEvaluationResult(
        final_risk=RiskLevel.HIGH,
        deterministic_risk=RiskLevel.HIGH,
        review_depth="deep",
        matched_high_risk_paths=["auth/login.py"],
        reasons=["Matched high-risk paths: auth/login.py"],
    )
    clean_report = ReviewReport(
        summary="No findings.",
        risk_level=RiskLevel.HIGH,
        review_depth="deep",
        issues=[],
    )

    # Clean HIGH-risk PR with green CI must STILL escalate with risk:high (never AUTO_APPROVE)
    res_clean = await approver.decide(
        diff=_sample_diff("auth/login.py", 10),
        policy=policy,
        policy_result=high_policy_res,
        review_report=clean_report,
        ci_status=CIStatus(state="success", total_checks=1, passed_checks=1),
        use_llm=False,
    )
    assert res_clean.decision.decision == "ESCALATE_TO_HUMAN"
    assert res_clean.decision.risk_level is RiskLevel.HIGH
    assert "risk:high" in res_clean.decision.recommended_labels
    assert "risk:medium" not in res_clean.decision.recommended_labels
    assert len(res_clean.decision.human_review_checklist) >= 1

    # Failing CI on HIGH-risk PR with require_human_on_high_risk=False -> REQUEST_CHANGES + risk:high
    res_fail = await approver.decide(
        diff=_sample_diff("auth/login.py", 10),
        policy=policy,
        policy_result=high_policy_res,
        review_report=clean_report,
        ci_status=CIStatus(state="failure", total_checks=1, failed_checks=1),
        use_llm=False,
    )
    assert res_fail.decision.decision == "REQUEST_CHANGES"
    assert "risk:high" in res_fail.decision.recommended_labels
