from __future__ import annotations

import json
from typing import Literal

from pydantic import BaseModel, Field

from app.agents.base import BaseAgent
from app.agents.reviewer import ReviewReport
from app.agents.steward import StewardOutcome
from app.core.llm_router import (
    LLMMessage,
    LLMResponse,
    LLMRouter,
    ModelTier,
    TokenBudgetExceededError,
)
from app.db.models import RiskLevel
from app.logging import get_logger
from app.policy.engine import PolicyEvaluationResult
from app.policy.schema import PRPolicy
from app.providers.base import CIStatus, PRDiff

ApprovalAction = Literal["AUTO_APPROVE", "REQUEST_CHANGES", "ESCALATE_TO_HUMAN"]


class HumanChecklistItem(BaseModel):
    """Actionable verification item prepared for human reviewers on HIGH-risk or escalated PRs."""

    area: str
    question: str
    risk_reason: str
    files: list[str] = Field(default_factory=list)


class ApprovalDecision(BaseModel):
    """Structured final governance decision produced by the read-only ApproverAgent."""

    decision: ApprovalAction
    risk_level: RiskLevel
    summary: str
    reasons: list[str] = Field(default_factory=list)
    human_review_checklist: list[HumanChecklistItem] = Field(default_factory=list)
    recommended_labels: list[str] = Field(default_factory=list)
    used_llm: bool = False


class _HighRiskChecklistLLMOutput(BaseModel):
    summary: str
    human_review_checklist: list[HumanChecklistItem] = Field(default_factory=list)


class _BoundaryDecisionLLMOutput(BaseModel):
    decision: ApprovalAction
    summary: str
    reasons: list[str] = Field(default_factory=list)
    human_review_checklist: list[HumanChecklistItem] = Field(default_factory=list)


class ApproverResult(BaseModel):
    """Wrapper bundling ApprovalDecision with optional LLM telemetry."""

    decision: ApprovalDecision
    llm_response: LLMResponse | None = None


def _build_deterministic_checklist(
    *,
    diff: PRDiff,
    policy_result: PolicyEvaluationResult,
    review_report: ReviewReport,
    steward_outcome: StewardOutcome | None,
) -> list[HumanChecklistItem]:
    """Generate baseline deterministic human checklist items even without LLM availability."""
    items: list[HumanChecklistItem] = []

    if policy_result.matched_high_risk_paths:
        items.append(
            HumanChecklistItem(
                area="High-Risk Paths & Core Architecture",
                question=(
                    "Verify backward compatibility, rollback safety, and authorization boundaries "
                    "for changes in protected paths."
                ),
                risk_reason=(
                    f"Matched high-risk paths: {', '.join(policy_result.matched_high_risk_paths)}"
                ),
                files=list(policy_result.matched_high_risk_paths),
            )
        )

    if policy_result.matched_keywords:
        items.append(
            HumanChecklistItem(
                area="Business-Critical Logic & Data Integrity",
                question=(
                    "Confirm idempotency, financial/state-transition correctness, and audit logging "
                    "for sensitive business operations."
                ),
                risk_reason=f"Matched sensitive keywords: {', '.join(policy_result.matched_keywords)}",
                files=[f.filename for f in diff.files[:5]],
            )
        )

    if review_report.blocking_issues:
        items.append(
            HumanChecklistItem(
                area="Blocking Review Findings",
                question="Confirm all high/critical issues identified by ReviewerAgent are resolved.",
                risk_reason=f"{review_report.blocking_issues_count} blocking finding(s) reported",
                files=sorted({i.file for i in review_report.blocking_issues}),
            )
        )

    if steward_outcome is not None and steward_outcome.status == "ESCALATE_TO_HUMAN":
        items.append(
            HumanChecklistItem(
                area="Steward Escalation / Safety Guardrail",
                question=(
                    "Inspect why automated fixing escalated to human review and verify no tests "
                    "or safety invariants were bypassed."
                ),
                risk_reason=f"Steward escalation reason: {steward_outcome.escalation_reason}",
                files=(
                    steward_outcome.guardrail_result.checked_files
                    if steward_outcome.guardrail_result
                    else []
                ),
            )
        )

    if not items:
        items.append(
            HumanChecklistItem(
                area="Manual Sign-Off",
                question="Review the full diff, side effects, and test coverage before merging.",
                risk_reason="; ".join(policy_result.reasons) or "Requires human approval per policy",
                files=[f.filename for f in diff.files[:5]],
            )
        )

    return items


class ApproverAgent(BaseAgent):
    """Read-only Approval Gatekeeper (strictly forbidden from editing or pushing code)."""

    agent_name: str = "approver"

    def __init__(self, llm_router: LLMRouter | None = None) -> None:
        self._optional_router = llm_router
        if llm_router is not None:
            super().__init__(llm_router=llm_router)

    async def decide(
        self,
        *,
        diff: PRDiff,
        policy: PRPolicy,
        policy_result: PolicyEvaluationResult,
        review_report: ReviewReport,
        ci_status: CIStatus,
        steward_outcome: StewardOutcome | None = None,
        pr_run_id: str | None = None,
        used_tokens: int = 0,
        use_llm: bool = True,
    ) -> ApproverResult:
        """Produce a final approval decision prioritizing deterministic safety gates."""
        logger = get_logger("mergegate.agents.approver", pr_run_id=pr_run_id)
        risk = policy_result.final_risk
        reasons: list[str] = []

        # Gate 1: Steward escalation always escalates to human
        if steward_outcome is not None and steward_outcome.status == "ESCALATE_TO_HUMAN":
            reasons.append(
                f"PR Steward escalated to human ({steward_outcome.escalation_reason}): "
                f"{steward_outcome.summary}"
            )
            checklist = _build_deterministic_checklist(
                diff=diff,
                policy_result=policy_result,
                review_report=review_report,
                steward_outcome=steward_outcome,
            )
            decision = ApprovalDecision(
                decision="ESCALATE_TO_HUMAN",
                risk_level=risk,
                summary="Automated fix escalated to human review; manual verification required.",
                reasons=reasons,
                human_review_checklist=checklist,
                recommended_labels=["mergegate:needs-human-review", f"risk:{risk.value.lower()}"],
                used_llm=False,
            )
            logger.info("approver_decision_made", decision=decision.decision, risk=risk.value)
            return ApproverResult(decision=decision)

        # Gate 2: HIGH risk PRs NEVER auto-approve when require_human_on_high_risk is enabled
        if risk is RiskLevel.HIGH and policy.approvals.require_human_on_high_risk:
            return await self._escalate_high_risk(
                diff=diff,
                policy=policy,
                policy_result=policy_result,
                review_report=review_report,
                ci_status=ci_status,
                steward_outcome=steward_outcome,
                pr_run_id=pr_run_id,
                used_tokens=used_tokens,
                use_llm=use_llm,
                lead_reason="HIGH-risk PR requires mandatory human deep review.",
            )

        # Gate 3: Blocking review findings -> REQUEST_CHANGES
        if review_report.blocking_issues_count > 0:
            reasons.append(
                f"Reviewer reported {review_report.blocking_issues_count} blocking (high/critical) issue(s)."
            )
            decision = ApprovalDecision(
                decision="REQUEST_CHANGES",
                risk_level=risk,
                summary="Blocking issues must be addressed before approval.",
                reasons=reasons,
                recommended_labels=["mergegate:changes-requested", f"risk:{risk.value.lower()}"],
                used_llm=False,
            )
            logger.info("approver_decision_made", decision=decision.decision, risk=risk.value)
            return ApproverResult(decision=decision)

        # Gate 4: CI requirement for auto-approval
        if policy.approvals.require_ci_pass_for_auto_approve and ci_status.state != "success":
            if ci_status.state == "failure":
                reasons.append(
                    f"Remote CI failed ({ci_status.failed_checks}/{ci_status.total_checks} failing check(s))."
                )
                decision = ApprovalDecision(
                    decision="REQUEST_CHANGES",
                    risk_level=risk,
                    summary="Remote CI checks failed; changes requested before approval.",
                    reasons=reasons,
                    recommended_labels=["mergegate:changes-requested", f"risk:{risk.value.lower()}"],
                    used_llm=False,
                )
            else:
                reasons.append(
                    f"Remote CI status is '{ci_status.state}'; auto-approval requires green CI."
                )
                decision = ApprovalDecision(
                    decision="ESCALATE_TO_HUMAN",
                    risk_level=risk,
                    summary="CI checks have not completed cleanly; deferring approval to human review.",
                    reasons=reasons,
                    human_review_checklist=_build_deterministic_checklist(
                        diff=diff,
                        policy_result=policy_result,
                        review_report=review_report,
                        steward_outcome=steward_outcome,
                    ),
                    recommended_labels=["mergegate:needs-human-review", f"risk:{risk.value.lower()}"],
                    used_llm=False,
                )
            logger.info("approver_decision_made", decision=decision.decision, risk=risk.value)
            return ApproverResult(decision=decision)

        # Gate 5: LOW-risk auto-approve check
        if risk is RiskLevel.LOW:
            if (
                policy.approvals.auto_approve_low_risk
                and diff.total_changed_lines <= policy.limits.auto_approve_max_lines
            ):
                reasons.append("LOW-risk PR within auto_approve_max_lines with clean review and CI.")
                decision = ApprovalDecision(
                    decision="AUTO_APPROVE",
                    risk_level=risk,
                    summary="Low-risk change passed all checks and is eligible for auto-approval.",
                    reasons=reasons,
                    recommended_labels=["mergegate:approved", "risk:low"],
                    used_llm=False,
                )
            else:
                reasons.append(
                    "Policy disables low-risk auto-approval or diff exceeds auto_approve_max_lines."
                )
                decision = ApprovalDecision(
                    decision="ESCALATE_TO_HUMAN",
                    risk_level=risk,
                    summary="Low-risk auto-approval not permitted by policy; escalating to human.",
                    reasons=reasons,
                    human_review_checklist=_build_deterministic_checklist(
                        diff=diff,
                        policy_result=policy_result,
                        review_report=review_report,
                        steward_outcome=steward_outcome,
                    ),
                    recommended_labels=["mergegate:needs-human-review", "risk:low"],
                    used_llm=False,
                )
            logger.info("approver_decision_made", decision=decision.decision, risk=risk.value)
            return ApproverResult(decision=decision)

        # Gate 5b: HIGH-risk PRs must never fall through to MEDIUM auto-approve
        if risk is RiskLevel.HIGH:
            return await self._escalate_high_risk(
                diff=diff,
                policy=policy,
                policy_result=policy_result,
                review_report=review_report,
                ci_status=ci_status,
                steward_outcome=steward_outcome,
                pr_run_id=pr_run_id,
                used_tokens=used_tokens,
                use_llm=use_llm,
                lead_reason=(
                    "HIGH-risk PR is never eligible for automated approval "
                    "(auto-approve only applies to LOW/MEDIUM risk); escalating to human review."
                ),
            )

        # Gate 6: MEDIUM-risk auto-approve (clean deterministic path vs boundary LLM adjudication)
        if not policy.approvals.auto_approve_medium_risk:
            reasons.append("Repository policy disables auto-approval for MEDIUM-risk PRs.")
            decision = ApprovalDecision(
                decision="ESCALATE_TO_HUMAN",
                risk_level=risk,
                summary="Medium-risk auto-approval is disabled; escalating for human review.",
                reasons=reasons,
                human_review_checklist=_build_deterministic_checklist(
                    diff=diff,
                    policy_result=policy_result,
                    review_report=review_report,
                    steward_outcome=steward_outcome,
                ),
                recommended_labels=["mergegate:needs-human-review", f"risk:{risk.value.lower()}"],
                used_llm=False,
            )
            logger.info("approver_decision_made", decision=decision.decision, risk=risk.value)
            return ApproverResult(decision=decision)

        medium_issues = [i for i in review_report.issues if i.severity == "medium"]
        if not medium_issues:
            reasons.append(
                "MEDIUM-risk non-critical module change passed CI with no medium/high/critical findings."
            )
            decision = ApprovalDecision(
                decision="AUTO_APPROVE",
                risk_level=risk,
                summary="Medium-risk change verified cleanly with green CI; eligible for auto-approval.",
                reasons=reasons,
                recommended_labels=["mergegate:approved", f"risk:{risk.value.lower()}"],
                used_llm=False,
            )
            logger.info("approver_decision_made", decision=decision.decision, risk=risk.value)
            return ApproverResult(decision=decision)

        # Boundary case: MEDIUM risk with non-blocking medium-severity findings -> reasoning LLM
        if use_llm and self._optional_router is not None:
            try:
                agent_res = await self._invoke_structured(
                    tier=ModelTier.REASONING,
                    messages=self._build_boundary_messages(
                        diff=diff,
                        policy_result=policy_result,
                        review_report=review_report,
                        ci_status=ci_status,
                    ),
                    response_model=_BoundaryDecisionLLMOutput,
                    pr_run_id=pr_run_id,
                    used_tokens=used_tokens,
                    token_budget=policy.limits.max_tokens_per_pr,
                )
                out = agent_res.output
                label = {
                    "AUTO_APPROVE": "mergegate:approved",
                    "REQUEST_CHANGES": "mergegate:changes-requested",
                    "ESCALATE_TO_HUMAN": "mergegate:needs-human-review",
                }[out.decision]
                decision = ApprovalDecision(
                    decision=out.decision,
                    risk_level=risk,
                    summary=out.summary,
                    reasons=out.reasons or ["Boundary adjudication by reasoning ApproverAgent."],
                    human_review_checklist=out.human_review_checklist,
                    recommended_labels=[label, f"risk:{risk.value.lower()}"],
                    used_llm=True,
                )
                logger.info(
                    "approver_decision_made",
                    decision=decision.decision,
                    risk=risk.value,
                    used_llm=True,
                )
                return ApproverResult(decision=decision, llm_response=agent_res.llm_response)
            except TokenBudgetExceededError:
                reasons.append("Token budget exhausted during boundary adjudication; escalating.")

        reasons.append(
            f"MEDIUM-risk PR has {len(medium_issues)} unresolved medium-severity finding(s); "
            "escalating conservatively to human review."
        )
        decision = ApprovalDecision(
            decision="ESCALATE_TO_HUMAN",
            risk_level=risk,
            summary="Medium-risk change has medium-severity findings requiring human confirmation.",
            reasons=reasons,
            human_review_checklist=_build_deterministic_checklist(
                diff=diff,
                policy_result=policy_result,
                review_report=review_report,
                steward_outcome=steward_outcome,
            ),
            recommended_labels=["mergegate:needs-human-review", f"risk:{risk.value.lower()}"],
            used_llm=False,
        )
        logger.info("approver_decision_made", decision=decision.decision, risk=risk.value)
        return ApproverResult(decision=decision)

    async def _escalate_high_risk(
        self,
        *,
        diff: PRDiff,
        policy: PRPolicy,
        policy_result: PolicyEvaluationResult,
        review_report: ReviewReport,
        ci_status: CIStatus,
        steward_outcome: StewardOutcome | None,
        pr_run_id: str | None,
        used_tokens: int,
        use_llm: bool,
        lead_reason: str,
    ) -> ApproverResult:
        """Escalate a HIGH-risk PR to human review with a targeted checklist (never auto-approve)."""
        logger = get_logger("mergegate.agents.approver", pr_run_id=pr_run_id)
        risk = policy_result.final_risk
        reasons: list[str] = [lead_reason]
        reasons.extend(policy_result.reasons)
        if review_report.blocking_issues_count > 0:
            reasons.append(
                f"Reviewer reported {review_report.blocking_issues_count} blocking issue(s)."
            )
        if ci_status.state != "success":
            reasons.append(f"Remote CI status is '{ci_status.state}'.")

        checklist = _build_deterministic_checklist(
            diff=diff,
            policy_result=policy_result,
            review_report=review_report,
            steward_outcome=steward_outcome,
        )
        summary = (
            "High-risk change pre-reviewed by MergeGate. Auto-approval is forbidden; "
            "escalating to @CodeOwner with a targeted human review checklist."
        )
        llm_resp: LLMResponse | None = None
        used_llm_flag = False

        if use_llm and self._optional_router is not None:
            try:
                agent_res = await self._invoke_structured(
                    tier=ModelTier.REASONING,
                    messages=self._build_high_risk_checklist_messages(
                        diff=diff,
                        policy_result=policy_result,
                        review_report=review_report,
                        ci_status=ci_status,
                    ),
                    response_model=_HighRiskChecklistLLMOutput,
                    pr_run_id=pr_run_id,
                    used_tokens=used_tokens,
                    token_budget=policy.limits.max_tokens_per_pr,
                )
                llm_resp = agent_res.llm_response
                used_llm_flag = True
                if agent_res.output.summary.strip():
                    summary = agent_res.output.summary.strip()
                if agent_res.output.human_review_checklist:
                    checklist = agent_res.output.human_review_checklist
            except TokenBudgetExceededError:
                reasons.append(
                    "Token budget exhausted before reasoning checklist; using deterministic checklist."
                )

        decision = ApprovalDecision(
            decision="ESCALATE_TO_HUMAN",
            risk_level=risk,
            summary=summary,
            reasons=reasons,
            human_review_checklist=checklist,
            recommended_labels=["mergegate:needs-human-review", "risk:high"],
            used_llm=used_llm_flag,
        )
        logger.info(
            "approver_decision_made",
            decision=decision.decision,
            risk=risk.value,
            used_llm=used_llm_flag,
        )
        return ApproverResult(decision=decision, llm_response=llm_resp)

    @staticmethod
    def _build_high_risk_checklist_messages(
        *,
        diff: PRDiff,
        policy_result: PolicyEvaluationResult,
        review_report: ReviewReport,
        ci_status: CIStatus,
    ) -> list[LLMMessage]:
        system_prompt = (
            "You are MergeGate's read-only Approval Gatekeeper preparing a deep human review "
            "checklist for a HIGH-risk PR. You MUST NOT auto-approve this PR.\n"
            "Return ONLY a JSON object:\n"
            '{"summary": "<concise executive pre-review summary>", '
            '"human_review_checklist": [{'
            '"area": "<domain area>", '
            '"question": "<specific verification question for human reviewer>", '
            '"risk_reason": "<why this is risky>", '
            '"files": ["<path>"]'
            "}]}"
        )
        user_prompt = (
            f"PR: {diff.repo_full_name}#{diff.pr_number}\n"
            f"Risk Reasons: {json.dumps(policy_result.reasons)}\n"
            f"CI Status: {ci_status.state} ({ci_status.passed_checks}/{ci_status.total_checks} passed)\n"
            f"Reviewer Report: {review_report.model_dump_json()}\n"
            f"Diff (truncated to 8000 chars):\n```diff\n{diff.raw_diff[:8000]}\n```"
        )
        return [
            LLMMessage(role="system", content=system_prompt),
            LLMMessage(role="user", content=user_prompt),
        ]

    @staticmethod
    def _build_boundary_messages(
        *,
        diff: PRDiff,
        policy_result: PolicyEvaluationResult,
        review_report: ReviewReport,
        ci_status: CIStatus,
    ) -> list[LLMMessage]:
        system_prompt = (
            "You are MergeGate's read-only Approval Gatekeeper adjudicating a boundary MEDIUM-risk PR "
            "that passed CI and has no blocking (high/critical) findings, but has medium-severity "
            "review findings.\n"
            "Decide AUTO_APPROVE, REQUEST_CHANGES, or ESCALATE_TO_HUMAN conservatively.\n"
            "Return ONLY a JSON object:\n"
            '{"decision": "AUTO_APPROVE" | "REQUEST_CHANGES" | "ESCALATE_TO_HUMAN", '
            '"summary": "<concise summary>", '
            '"reasons": ["<reason>"], '
            '"human_review_checklist": []}'
        )
        user_prompt = (
            f"PR: {diff.repo_full_name}#{diff.pr_number}\n"
            f"Risk Reasons: {json.dumps(policy_result.reasons)}\n"
            f"CI Status: {ci_status.state}\n"
            f"Reviewer Report: {review_report.model_dump_json()}\n"
        )
        return [
            LLMMessage(role="system", content=system_prompt),
            LLMMessage(role="user", content=user_prompt),
        ]


def render_decision_markdown(
    *,
    policy_result: PolicyEvaluationResult,
    review_report: ReviewReport,
    ci_status: CIStatus,
    decision: ApprovalDecision,
    pr_run_id: str,
    mode: str,
    total_tokens: int,
    total_cost_usd: float,
    steward_outcome: StewardOutcome | None = None,
) -> str:
    """Render a complete MergeGate governance summary comment for GitHub/GitLab."""
    mode_note = (
        " *(observe-only: decision logged for audit, no approve/block enforced)*"
        if mode == "observe"
        else " *(enforce: governance action applied)*"
    )
    lines: list[str] = [
        "## MergeGate Governance Decision",
        "",
        f"- **Decision:** `{decision.decision}`",
        f"- **Mode:** `{mode}`{mode_note}",
        f"- **Risk Level:** `{policy_result.final_risk.value}` (Review Depth: `{review_report.review_depth}`)",
        f"- **Remote CI:** `{ci_status.state}` ({ci_status.passed_checks}/{ci_status.total_checks} passed)",
        f"- **Findings:** `{review_report.blocking_issues_count}` blocking / `{len(review_report.issues)}` total",
        "",
        "### Decision Summary",
        decision.summary,
        "",
        "### Decision Reasons",
    ]
    for reason in decision.reasons:
        lines.append(f"- {reason}")

    if steward_outcome is not None:
        lines.extend(
            [
                "",
                "### PR Steward Auto-Fix",
                f"- **Status:** `{steward_outcome.status}` (Attempts: `{steward_outcome.attempts_used}`)",
                f"- **Summary:** {steward_outcome.summary}",
            ]
        )

    if decision.human_review_checklist:
        lines.extend(
            [
                "",
                "### Human Deep Review Checklist (@CodeOwner)",
            ]
        )
        for item in decision.human_review_checklist:
            files_str = f" ({', '.join(f'`{f}`' for f in item.files)})" if item.files else ""
            lines.append(
                f"- [ ] **{item.area}**{files_str}: {item.question} *({item.risk_reason})*"
            )

    lines.extend(
        [
            "",
            "---",
            (
                f"*Run ID: `{pr_run_id}` | Total Tokens: `{total_tokens}` | "
                f"Est. Cost: `${total_cost_usd:.6f}`*"
            ),
        ]
    )
    return "\n".join(lines)
