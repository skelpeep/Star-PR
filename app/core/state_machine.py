from __future__ import annotations

from collections.abc import Callable
from typing import Any

from pydantic import BaseModel
from sqlalchemy.orm import Session, sessionmaker

from app.agents.approver import (
    ApprovalDecision,
    ApproverAgent,
    render_decision_markdown,
)
from app.agents.reviewer import ReviewerAgent, ReviewReport
from app.agents.steward import IsolatedWorkspace, StewardAgent, StewardOutcome
from app.core.llm_router import ModelTier, TokenBudgetExceededError
from app.db.models import AgentTrace, AuditLog, PRRun, PRRunStatus
from app.logging import bind_pr_run_id, get_logger
from app.policy.engine import PolicyEngine, PolicyEvaluationResult
from app.policy.schema import load_policy_yaml
from app.providers.base import CIStatus, GitProvider, PRDiff

POLICY_FILE_PATH = ".pr-policy.yaml"
TERMINAL_STATUSES: frozenset[str] = frozenset(
    {PRRunStatus.COMPLETED.value, PRRunStatus.ESCALATE_TO_HUMAN.value}
)

WorkspaceFactory = Callable[[str, int, str], IsolatedWorkspace]


class StateMachineResult(BaseModel):
    """Structured final outcome of executing the full MergeGate PRStateMachine."""

    pr_run_id: str
    status: PRRunStatus
    mode: str
    skipped: bool = False
    policy_result: PolicyEvaluationResult | None = None
    ci_status: CIStatus | None = None
    review_report: ReviewReport | None = None
    steward_outcome: StewardOutcome | None = None
    decision: ApprovalDecision | None = None
    comment_id: str | None = None
    review_action_id: str | None = None
    applied_labels: list[str] = []


class PRStateMachine:
    """End-to-end PR lifecycle state machine with strict separation of duties & circuit breakers.

    Flow:
        RECEIVED -> POLICY_EVAL -> REVIEWING -> [STEWARD_FIXING -> REVIEWING]
        -> DECIDING -> COMPLETED | ESCALATE_TO_HUMAN | FAILED
    """

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        git_provider: GitProvider,
        policy_engine: PolicyEngine,
        reviewer_agent: ReviewerAgent,
        approver_agent: ApproverAgent,
        steward_agent: StewardAgent | None = None,
        workspace_factory: WorkspaceFactory | None = None,
        verify_commands: list[list[str]] | None = None,
        use_semantic_classifier: bool = True,
        use_approver_llm: bool = True,
    ) -> None:
        self._session_factory = session_factory
        self._git_provider = git_provider
        self._policy_engine = policy_engine
        self._reviewer = reviewer_agent
        self._approver = approver_agent
        self._steward = steward_agent
        self._workspace_factory = workspace_factory
        self._verify_commands = verify_commands or [["pytest", "-q"]]
        self._use_semantic_classifier = use_semantic_classifier
        self._use_approver_llm = use_approver_llm

    async def execute(self, pr_run_id: str) -> StateMachineResult:
        """Execute the full governance state machine for a persisted PRRun."""
        bind_pr_run_id(pr_run_id)
        logger = get_logger("mergegate.state_machine", pr_run_id=pr_run_id)

        with self._session_factory() as session:
            run = session.get(PRRun, pr_run_id)
            if run is None:
                raise LookupError(f"PRRun '{pr_run_id}' not found")
            if run.status in TERMINAL_STATUSES:
                logger.info("state_machine_skipped_terminal", status=run.status)
                return StateMachineResult(
                    pr_run_id=pr_run_id,
                    status=PRRunStatus(run.status),
                    mode=run.mode,
                    skipped=True,
                )

            repo_full_name = run.repo_full_name
            pr_number = run.pr_number
            head_sha = run.head_sha
            trusted_policy_ref = run.base_sha or run.base_branch
            pr_title = run.title
            run.status = PRRunStatus.POLICY_EVAL.value
            session.commit()

        used_tokens = 0
        try:
            # 1. POLICY_EVAL: Fetch diff, trusted policy (base_sha/base_branch), and remote CI
            diff = await self._git_provider.get_pr_diff(repo_full_name, pr_number)
            raw_policy = await self._git_provider.get_file_content(
                repo_full_name,
                POLICY_FILE_PATH,
                ref=trusted_policy_ref,
            )
            policy = load_policy_yaml(raw_policy)
            ci_status = await self._git_provider.get_ci_status(repo_full_name, head_sha)

            policy_result = await self._policy_engine.evaluate(
                diff=diff,
                policy=policy,
                pr_title=pr_title,
                pr_run_id=pr_run_id,
                use_semantic_classifier=self._use_semantic_classifier,
                used_tokens=used_tokens,
            )

            with self._session_factory() as session:
                run = session.get(PRRun, pr_run_id)
                assert run is not None
                run.mode = policy.mode
                run.risk_level = policy_result.final_risk.value
                run.status = PRRunStatus.REVIEWING.value

                if policy_result.llm_usage is not None:
                    usage = policy_result.llm_usage
                    used_tokens += usage.total_tokens
                    run.total_prompt_tokens += usage.prompt_tokens
                    run.total_completion_tokens += usage.completion_tokens
                    run.total_cost_usd = round(run.total_cost_usd + usage.cost_usd, 8)
                    session.add(
                        AgentTrace(
                            pr_run_id=pr_run_id,
                            agent_name="policy_semantic_classifier",
                            stage=PRRunStatus.POLICY_EVAL.value,
                            model_tier=ModelTier.FAST.value,
                            model_name=policy_result.llm_model,
                            prompt_tokens=usage.prompt_tokens,
                            completion_tokens=usage.completion_tokens,
                            total_tokens=usage.total_tokens,
                            cost_usd=usage.cost_usd,
                            latency_ms=usage.latency_ms,
                            status="success",
                            output_payload=(
                                policy_result.semantic_assessment.model_dump()
                                if policy_result.semantic_assessment
                                else None
                            ),
                        )
                    )

                session.add(
                    AuditLog(
                        pr_run_id=pr_run_id,
                        actor="policy_engine",
                        action="policy_evaluated",
                        mode=policy.mode,
                        risk_level=policy_result.final_risk.value,
                        details={
                            "trusted_policy_ref": trusted_policy_ref,
                            "deterministic_risk": policy_result.deterministic_risk.value,
                            "semantic_risk": (
                                policy_result.semantic_risk.value
                                if policy_result.semantic_risk
                                else None
                            ),
                            "escalated_by_semantic": policy_result.escalated_by_semantic,
                            "downgrade_blocked": policy_result.downgrade_blocked,
                            "review_depth": policy_result.review_depth,
                            "reasons": policy_result.reasons,
                        },
                    )
                )
                session.add(
                    AuditLog(
                        pr_run_id=pr_run_id,
                        actor="state_machine",
                        action="ci_status_fetched",
                        mode=policy.mode,
                        risk_level=policy_result.final_risk.value,
                        details=ci_status.model_dump(),
                    )
                )
                session.commit()

            # 2. REVIEWING: Read-only ReviewerAgent
            review_report, used_tokens = await self._run_reviewer_stage(
                pr_run_id=pr_run_id,
                diff=diff,
                policy=policy,
                policy_result=policy_result,
                pr_title=pr_title,
                used_tokens=used_tokens,
            )

            # 3. STEWARD_FIXING (conditional): auto-fixable issues or CI failure
            steward_outcome: StewardOutcome | None = None
            should_invoke_steward = (
                policy.steward.enabled
                and self._steward is not None
                and self._workspace_factory is not None
                and (review_report.has_auto_fixable_issues or ci_status.state == "failure")
            )

            if should_invoke_steward:
                assert self._steward is not None
                assert self._workspace_factory is not None

                with self._session_factory() as session:
                    run = session.get(PRRun, pr_run_id)
                    assert run is not None
                    run.status = PRRunStatus.STEWARD_FIXING.value
                    session.commit()

                sandbox_events: list[tuple[str, dict[str, Any]]] = []
                workspace = self._workspace_factory(repo_full_name, pr_number, head_sha)
                fixable_issues = [i for i in review_report.issues if i.auto_fixable]
                steward_outcome = await self._steward.fix(
                    workspace=workspace,
                    policy=policy,
                    issues=fixable_issues,
                    verify_commands=self._verify_commands,
                    pr_run_id=pr_run_id,
                    initial_used_tokens=used_tokens,
                    audit_callback=lambda name, payload: sandbox_events.append((name, payload)),
                )
                used_tokens += (
                    steward_outcome.total_prompt_tokens + steward_outcome.total_completion_tokens
                )

                self._persist_steward_results(
                    pr_run_id=pr_run_id,
                    mode=policy.mode,
                    risk_level=policy_result.final_risk.value,
                    steward_outcome=steward_outcome,
                    sandbox_events=sandbox_events,
                )

                # If Steward produced a verified patch, re-review updated diff before DECIDING
                if steward_outcome.status == "FIXED" and steward_outcome.exported_patch:
                    updated_diff = PRDiff(
                        repo_full_name=diff.repo_full_name,
                        pr_number=diff.pr_number,
                        head_sha=diff.head_sha,
                        raw_diff=steward_outcome.exported_patch,
                        files=diff.files,
                        total_additions=diff.total_additions,
                        total_deletions=diff.total_deletions,
                    )
                    review_report, used_tokens = await self._run_reviewer_stage(
                        pr_run_id=pr_run_id,
                        diff=updated_diff,
                        policy=policy,
                        policy_result=policy_result,
                        pr_title=pr_title,
                        used_tokens=used_tokens,
                    )
                    # Local sandbox verification succeeded after Steward patch
                    if ci_status.state == "failure":
                        ci_status = CIStatus(
                            state="success",
                            total_checks=len(steward_outcome.verification_results),
                            passed_checks=len(steward_outcome.verification_results),
                        )

            # 4. DECIDING: Read-only ApproverAgent
            with self._session_factory() as session:
                run = session.get(PRRun, pr_run_id)
                assert run is not None
                run.status = PRRunStatus.DECIDING.value
                session.commit()

            approver_res = await self._approver.decide(
                diff=diff,
                policy=policy,
                policy_result=policy_result,
                review_report=review_report,
                ci_status=ci_status,
                steward_outcome=steward_outcome,
                pr_run_id=pr_run_id,
                used_tokens=used_tokens,
                use_llm=self._use_approver_llm,
            )
            decision = approver_res.decision

            with self._session_factory() as session:
                run = session.get(PRRun, pr_run_id)
                assert run is not None
                run.decision = decision.decision
                if approver_res.llm_response is not None:
                    a_usage = approver_res.llm_response.usage
                    used_tokens += a_usage.total_tokens
                    run.total_prompt_tokens += a_usage.prompt_tokens
                    run.total_completion_tokens += a_usage.completion_tokens
                    run.total_cost_usd = round(run.total_cost_usd + a_usage.cost_usd, 8)
                    session.add(
                        AgentTrace(
                            pr_run_id=pr_run_id,
                            agent_name="approver",
                            stage=PRRunStatus.DECIDING.value,
                            model_tier=approver_res.llm_response.tier.value,
                            model_name=approver_res.llm_response.model,
                            prompt_tokens=a_usage.prompt_tokens,
                            completion_tokens=a_usage.completion_tokens,
                            total_tokens=a_usage.total_tokens,
                            cost_usd=a_usage.cost_usd,
                            latency_ms=a_usage.latency_ms,
                            status="success",
                            output_payload=decision.model_dump(),
                        )
                    )
                total_tokens_all = run.total_prompt_tokens + run.total_completion_tokens
                total_cost_all = run.total_cost_usd
                session.add(
                    AuditLog(
                        pr_run_id=pr_run_id,
                        actor="approver",
                        action="decision_made",
                        mode=policy.mode,
                        risk_level=policy_result.final_risk.value,
                        decision=decision.decision,
                        details=decision.model_dump(),
                    )
                )
                session.commit()

            # 5. APPLY ACTION (observe vs enforce) & FINALIZE STATUS
            summary_markdown = render_decision_markdown(
                policy_result=policy_result,
                review_report=review_report,
                ci_status=ci_status,
                decision=decision,
                pr_run_id=pr_run_id,
                mode=policy.mode,
                total_tokens=total_tokens_all,
                total_cost_usd=total_cost_all,
                steward_outcome=steward_outcome,
            )

            comment_id: str | None = None
            review_action_id: str | None = None
            applied_labels: list[str] = []

            if policy.mode == "observe":
                comment = await self._git_provider.post_comment(
                    repo_full_name, pr_number, summary_markdown
                )
                comment_id = comment.id
                action_audit = "observe_comment_posted"
            else:
                if decision.decision == "AUTO_APPROVE":
                    review_action = await self._git_provider.approve_pr(
                        repo_full_name, pr_number, summary_markdown
                    )
                    review_action_id = review_action.id
                    action_audit = "enforce_pr_approved"
                elif decision.decision == "REQUEST_CHANGES":
                    review_action = await self._git_provider.request_changes(
                        repo_full_name, pr_number, summary_markdown
                    )
                    review_action_id = review_action.id
                    action_audit = "enforce_changes_requested"
                else:
                    comment = await self._git_provider.post_comment(
                        repo_full_name, pr_number, summary_markdown
                    )
                    comment_id = comment.id
                    action_audit = "enforce_escalated_to_human"

                if decision.recommended_labels:
                    applied_labels = await self._git_provider.add_labels(
                        repo_full_name, pr_number, decision.recommended_labels
                    )

            final_status = (
                PRRunStatus.ESCALATE_TO_HUMAN
                if decision.decision == "ESCALATE_TO_HUMAN"
                else PRRunStatus.COMPLETED
            )

            with self._session_factory() as session:
                run = session.get(PRRun, pr_run_id)
                assert run is not None
                run.status = final_status.value
                session.add(
                    AuditLog(
                        pr_run_id=pr_run_id,
                        actor="state_machine",
                        action=action_audit,
                        mode=policy.mode,
                        risk_level=policy_result.final_risk.value,
                        decision=decision.decision,
                        details={
                            "comment_id": comment_id,
                            "review_action_id": review_action_id,
                            "applied_labels": applied_labels,
                            "final_status": final_status.value,
                        },
                    )
                )
                session.commit()

            logger.info(
                "state_machine_finished",
                mode=policy.mode,
                risk_level=policy_result.final_risk.value,
                decision=decision.decision,
                final_status=final_status.value,
            )
            return StateMachineResult(
                pr_run_id=pr_run_id,
                status=final_status,
                mode=policy.mode,
                policy_result=policy_result,
                ci_status=ci_status,
                review_report=review_report,
                steward_outcome=steward_outcome,
                decision=decision,
                comment_id=comment_id,
                review_action_id=review_action_id,
                applied_labels=applied_labels,
            )

        except TokenBudgetExceededError as exc:
            logger.warning("state_machine_token_budget_exceeded", error=str(exc))
            with self._session_factory() as session:
                run = session.get(PRRun, pr_run_id)
                if run is not None:
                    run.status = PRRunStatus.ESCALATE_TO_HUMAN.value
                    run.decision = PRRunStatus.ESCALATE_TO_HUMAN.value
                    session.add(
                        AuditLog(
                            pr_run_id=pr_run_id,
                            actor="state_machine",
                            action="token_budget_exceeded",
                            mode=run.mode,
                            risk_level=run.risk_level,
                            decision=PRRunStatus.ESCALATE_TO_HUMAN.value,
                            details={"error": str(exc)},
                        )
                    )
                    session.commit()
                    mode_val = run.mode
                else:
                    mode_val = "observe"
            return StateMachineResult(
                pr_run_id=pr_run_id,
                status=PRRunStatus.ESCALATE_TO_HUMAN,
                mode=mode_val,
            )

        except Exception as exc:
            logger.exception("state_machine_failed", error=str(exc))
            with self._session_factory() as session:
                run = session.get(PRRun, pr_run_id)
                if run is not None:
                    run.status = PRRunStatus.FAILED.value
                    session.add(
                        AuditLog(
                            pr_run_id=pr_run_id,
                            actor="state_machine",
                            action="state_machine_failed",
                            mode=run.mode,
                            risk_level=run.risk_level,
                            details={"error": str(exc)},
                        )
                    )
                    session.commit()
            raise

    async def _run_reviewer_stage(
        self,
        *,
        pr_run_id: str,
        diff: PRDiff,
        policy: Any,
        policy_result: PolicyEvaluationResult,
        pr_title: str,
        used_tokens: int,
    ) -> tuple[ReviewReport, int]:
        review_res = await self._reviewer.review(
            diff=diff,
            policy_result=policy_result,
            pr_title=pr_title,
            pr_run_id=pr_run_id,
            used_tokens=used_tokens,
            token_budget=policy.limits.max_tokens_per_pr,
        )
        report = review_res.output
        llm = review_res.llm_response
        updated_used = used_tokens + llm.usage.total_tokens

        with self._session_factory() as session:
            run = session.get(PRRun, pr_run_id)
            assert run is not None
            run.status = PRRunStatus.REVIEWING.value
            run.total_prompt_tokens += llm.usage.prompt_tokens
            run.total_completion_tokens += llm.usage.completion_tokens
            run.total_cost_usd = round(run.total_cost_usd + llm.usage.cost_usd, 8)
            session.add(
                AgentTrace(
                    pr_run_id=pr_run_id,
                    agent_name="reviewer",
                    stage=PRRunStatus.REVIEWING.value,
                    model_tier=llm.tier.value,
                    model_name=llm.model,
                    prompt_tokens=llm.usage.prompt_tokens,
                    completion_tokens=llm.usage.completion_tokens,
                    total_tokens=llm.usage.total_tokens,
                    cost_usd=llm.usage.cost_usd,
                    latency_ms=llm.usage.latency_ms,
                    status="success",
                    output_payload=report.model_dump(),
                )
            )
            session.add(
                AuditLog(
                    pr_run_id=pr_run_id,
                    actor="reviewer",
                    action="review_completed",
                    mode=policy.mode,
                    risk_level=policy_result.final_risk.value,
                    details={
                        "review_depth": report.review_depth,
                        "issues_count": len(report.issues),
                        "blocking_issues_count": report.blocking_issues_count,
                        "has_auto_fixable_issues": report.has_auto_fixable_issues,
                    },
                )
            )
            session.commit()

        return report, updated_used

    def _persist_steward_results(
        self,
        *,
        pr_run_id: str,
        mode: str,
        risk_level: str,
        steward_outcome: StewardOutcome,
        sandbox_events: list[tuple[str, dict[str, Any]]],
    ) -> None:
        with self._session_factory() as session:
            run = session.get(PRRun, pr_run_id)
            assert run is not None
            run.steward_retries = steward_outcome.attempts_used
            run.total_prompt_tokens += steward_outcome.total_prompt_tokens
            run.total_completion_tokens += steward_outcome.total_completion_tokens
            run.total_cost_usd = round(run.total_cost_usd + steward_outcome.total_cost_usd, 8)

            for step_trace in steward_outcome.step_traces:
                session.add(
                    AgentTrace(
                        pr_run_id=pr_run_id,
                        agent_name="steward",
                        stage=PRRunStatus.STEWARD_FIXING.value,
                        model_tier=step_trace.tier,
                        model_name=step_trace.model,
                        prompt_tokens=step_trace.prompt_tokens,
                        completion_tokens=step_trace.completion_tokens,
                        total_tokens=step_trace.total_tokens,
                        cost_usd=step_trace.cost_usd,
                        latency_ms=step_trace.latency_ms,
                        status="success",
                        output_payload=step_trace.model_dump(),
                    )
                )

            for event_name, payload in sandbox_events:
                session.add(
                    AuditLog(
                        pr_run_id=pr_run_id,
                        actor="sandbox",
                        action=event_name,
                        mode=mode,
                        risk_level=risk_level,
                        details=payload,
                    )
                )

            if steward_outcome.guardrail_result is not None:
                session.add(
                    AuditLog(
                        pr_run_id=pr_run_id,
                        actor="guardrail",
                        action=(
                            "guardrail_passed"
                            if steward_outcome.guardrail_result.passed
                            else "guardrail_blocked"
                        ),
                        mode=mode,
                        risk_level=risk_level,
                        details=steward_outcome.guardrail_result.model_dump(),
                    )
                )

            session.add(
                AuditLog(
                    pr_run_id=pr_run_id,
                    actor="steward",
                    action=(
                        "steward_patch_verified"
                        if steward_outcome.status == "FIXED"
                        else "steward_escalated"
                    ),
                    mode=mode,
                    risk_level=risk_level,
                    details={
                        "attempts_used": steward_outcome.attempts_used,
                        "status": steward_outcome.status,
                        "escalation_reason": steward_outcome.escalation_reason,
                        "summary": steward_outcome.summary,
                    },
                )
            )
            session.commit()
