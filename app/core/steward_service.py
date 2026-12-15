from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from app.agents.reviewer import ReviewIssue
from app.agents.steward import IsolatedWorkspace, StewardAgent, StewardOutcome
from app.db.models import AgentTrace, AuditLog, PRRun, PRRunStatus
from app.logging import bind_pr_run_id, get_logger
from app.policy.schema import PRPolicy


class StewardRunService:
    """Persists Steward execution state transitions, step traces, and guardrail audit records."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        steward_agent: StewardAgent,
    ) -> None:
        self._session_factory = session_factory
        self._steward_agent = steward_agent

    async def execute_for_run(
        self,
        *,
        pr_run_id: str,
        workspace: IsolatedWorkspace,
        policy: PRPolicy,
        issues: list[ReviewIssue],
        verify_commands: list[list[str]],
    ) -> StewardOutcome:
        """Run StewardAgent for a PRRun and persist traces, audits, and state transition."""
        bind_pr_run_id(pr_run_id)
        logger = get_logger("mergegate.steward_service", pr_run_id=pr_run_id)

        with self._session_factory() as session:
            run = session.get(PRRun, pr_run_id)
            if run is None:
                raise LookupError(f"PRRun '{pr_run_id}' not found")
            if run.status == PRRunStatus.ESCALATE_TO_HUMAN.value:
                logger.info(
                    "steward_skipped_already_escalated",
                    repo=run.repo_full_name,
                    pr_number=run.pr_number,
                )
                return StewardOutcome(
                    status="ESCALATE_TO_HUMAN",
                    summary="PR run is already escalated to human; automatic Steward retry skipped.",
                    attempts_used=run.steward_retries,
                    exported_patch=None,
                    escalation_reason="already_escalated_to_human",
                )
            initial_used_tokens = run.total_prompt_tokens + run.total_completion_tokens
            run.status = PRRunStatus.STEWARD_FIXING.value
            session.add(
                AuditLog(
                    pr_run_id=pr_run_id,
                    actor="steward",
                    action="steward_started",
                    mode=run.mode,
                    risk_level=run.risk_level,
                    details={
                        "issues_count": len(issues),
                        "verify_commands": verify_commands,
                        "max_steward_retries": policy.limits.max_steward_retries,
                    },
                )
            )
            session.commit()

        sandbox_events: list[tuple[str, dict[str, Any]]] = []

        def _capture_sandbox_audit(event_name: str, payload: dict[str, Any]) -> None:
            sandbox_events.append((event_name, payload))

        outcome = await self._steward_agent.fix(
            workspace=workspace,
            policy=policy,
            issues=issues,
            verify_commands=verify_commands,
            pr_run_id=pr_run_id,
            initial_used_tokens=initial_used_tokens,
            audit_callback=_capture_sandbox_audit,
        )

        with self._session_factory() as session:
            run = session.get(PRRun, pr_run_id)
            assert run is not None

            run.steward_retries = outcome.attempts_used
            run.total_prompt_tokens += outcome.total_prompt_tokens
            run.total_completion_tokens += outcome.total_completion_tokens
            run.total_cost_usd = round(run.total_cost_usd + outcome.total_cost_usd, 8)

            for step_trace in outcome.step_traces:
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
                        output_payload={
                            "attempt": step_trace.attempt,
                            "step": step_trace.step,
                            "action": step_trace.action,
                            "observation_summary": step_trace.observation_summary,
                        },
                    )
                )

            for event_name, payload in sandbox_events:
                session.add(
                    AuditLog(
                        pr_run_id=pr_run_id,
                        actor="sandbox",
                        action=event_name,
                        mode=run.mode,
                        risk_level=run.risk_level,
                        details=payload,
                    )
                )

            if outcome.guardrail_result is not None:
                session.add(
                    AuditLog(
                        pr_run_id=pr_run_id,
                        actor="guardrail",
                        action=(
                            "guardrail_passed"
                            if outcome.guardrail_result.passed
                            else "guardrail_blocked"
                        ),
                        mode=run.mode,
                        risk_level=run.risk_level,
                        details=outcome.guardrail_result.model_dump(),
                    )
                )

            if outcome.status == "FIXED":
                run.status = PRRunStatus.REVIEWING.value
                session.add(
                    AuditLog(
                        pr_run_id=pr_run_id,
                        actor="steward",
                        action="steward_patch_verified",
                        mode=run.mode,
                        risk_level=run.risk_level,
                        details={
                            "attempts_used": outcome.attempts_used,
                            "summary": outcome.summary,
                            "patch_bytes": len((outcome.exported_patch or "").encode("utf-8")),
                        },
                    )
                )
            else:
                run.status = PRRunStatus.ESCALATE_TO_HUMAN.value
                run.decision = PRRunStatus.ESCALATE_TO_HUMAN.value
                session.add(
                    AuditLog(
                        pr_run_id=pr_run_id,
                        actor="steward",
                        action="escalated_to_human",
                        mode=run.mode,
                        risk_level=run.risk_level,
                        decision=PRRunStatus.ESCALATE_TO_HUMAN.value,
                        details={
                            "attempts_used": outcome.attempts_used,
                            "escalation_reason": outcome.escalation_reason,
                            "summary": outcome.summary,
                            "violations": (
                                [v.model_dump() for v in outcome.guardrail_result.violations]
                                if outcome.guardrail_result is not None
                                else []
                            ),
                            "discarded_diff_snapshot": (
                                outcome.guardrail_result.diff_snapshot
                                if outcome.guardrail_result is not None
                                and not outcome.guardrail_result.passed
                                else None
                            ),
                        },
                    )
                )

            session.commit()

        logger.info(
            "steward_run_finished",
            status=outcome.status,
            attempts_used=outcome.attempts_used,
            escalation_reason=outcome.escalation_reason,
        )
        return outcome
