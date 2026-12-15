from __future__ import annotations

from pydantic import BaseModel
from sqlalchemy.orm import Session, sessionmaker

from app.agents.reviewer import ReviewerAgent, ReviewReport, render_review_markdown
from app.core.llm_router import ModelTier
from app.db.models import AgentTrace, AuditLog, PRRun, PRRunStatus
from app.logging import bind_pr_run_id, get_logger
from app.policy.engine import PolicyEngine, PolicyEvaluationResult
from app.policy.schema import load_policy_yaml
from app.providers.base import GitProvider, PRComment

POLICY_FILE_PATH = ".pr-policy.yaml"


class ReviewPipelineResult(BaseModel):
    """Structured outcome of executing the Phase 2 read-only review loop."""

    pr_run_id: str
    status: PRRunStatus
    mode: str
    policy_result: PolicyEvaluationResult
    review_report: ReviewReport
    comment: PRComment


class ReadOnlyReviewPipeline:
    """Executes Webhook -> PolicyEngine -> ReviewerAgent -> Markdown Comment (observe-first)."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        git_provider: GitProvider,
        policy_engine: PolicyEngine,
        reviewer_agent: ReviewerAgent,
        use_semantic_classifier: bool = True,
    ) -> None:
        self._session_factory = session_factory
        self._git_provider = git_provider
        self._policy_engine = policy_engine
        self._reviewer_agent = reviewer_agent
        self._use_semantic_classifier = use_semantic_classifier

    async def execute(self, pr_run_id: str) -> ReviewPipelineResult:
        """Run the complete read-only governance pipeline for a persisted PRRun."""
        bind_pr_run_id(pr_run_id)
        logger = get_logger("mergegate.review_pipeline", pr_run_id=pr_run_id)

        with self._session_factory() as session:
            run = session.get(PRRun, pr_run_id)
            if run is None:
                raise LookupError(f"PRRun '{pr_run_id}' not found")
            repo_full_name = run.repo_full_name
            pr_number = run.pr_number
            trusted_policy_ref = run.base_sha or run.base_branch
            pr_title = run.title
            run.status = PRRunStatus.POLICY_EVAL.value
            session.commit()

        try:
            diff = await self._git_provider.get_pr_diff(repo_full_name, pr_number)
            # Security invariant: always load .pr-policy.yaml from the trusted immutable base_sha
            # (falling back to base_branch only if base_sha is unavailable), never from head_sha.
            raw_policy = await self._git_provider.get_file_content(
                repo_full_name,
                POLICY_FILE_PATH,
                ref=trusted_policy_ref,
            )
            policy = load_policy_yaml(raw_policy)

            policy_result = await self._policy_engine.evaluate(
                diff=diff,
                policy=policy,
                pr_title=pr_title,
                pr_run_id=pr_run_id,
                use_semantic_classifier=self._use_semantic_classifier,
                used_tokens=0,
            )

            used_tokens = 0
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
                session.commit()

            review_agent_result = await self._reviewer_agent.review(
                diff=diff,
                policy_result=policy_result,
                pr_title=pr_title,
                pr_run_id=pr_run_id,
                used_tokens=used_tokens,
                token_budget=policy.limits.max_tokens_per_pr,
            )
            review_report = review_agent_result.output
            review_llm = review_agent_result.llm_response

            with self._session_factory() as session:
                run = session.get(PRRun, pr_run_id)
                assert run is not None
                run.total_prompt_tokens += review_llm.usage.prompt_tokens
                run.total_completion_tokens += review_llm.usage.completion_tokens
                run.total_cost_usd = round(run.total_cost_usd + review_llm.usage.cost_usd, 8)
                total_tokens_all = run.total_prompt_tokens + run.total_completion_tokens
                total_cost_all = run.total_cost_usd

                session.add(
                    AgentTrace(
                        pr_run_id=pr_run_id,
                        agent_name="reviewer",
                        stage=PRRunStatus.REVIEWING.value,
                        model_tier=review_llm.tier.value,
                        model_name=review_llm.model,
                        prompt_tokens=review_llm.usage.prompt_tokens,
                        completion_tokens=review_llm.usage.completion_tokens,
                        total_tokens=review_llm.usage.total_tokens,
                        cost_usd=review_llm.usage.cost_usd,
                        latency_ms=review_llm.usage.latency_ms,
                        status="success",
                        output_payload=review_report.model_dump(),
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
                            "review_depth": review_report.review_depth,
                            "issues_count": len(review_report.issues),
                            "blocking_issues_count": review_report.blocking_issues_count,
                            "has_auto_fixable_issues": review_report.has_auto_fixable_issues,
                        },
                    )
                )
                session.commit()

            markdown = render_review_markdown(
                policy_result=policy_result,
                review_report=review_report,
                pr_run_id=pr_run_id,
                mode=policy.mode,
                model_name=review_llm.model,
                total_tokens=total_tokens_all,
                total_cost_usd=total_cost_all,
            )
            comment = await self._git_provider.post_comment(repo_full_name, pr_number, markdown)

            with self._session_factory() as session:
                run = session.get(PRRun, pr_run_id)
                assert run is not None
                run.status = PRRunStatus.COMPLETED.value
                session.add(
                    AuditLog(
                        pr_run_id=pr_run_id,
                        actor="reviewer",
                        action="comment_posted",
                        mode=policy.mode,
                        risk_level=policy_result.final_risk.value,
                        details={
                            "comment_id": comment.id,
                            "comment_url": comment.url,
                        },
                    )
                )
                session.commit()

            logger.info(
                "read_only_review_pipeline_completed",
                repo=repo_full_name,
                pr_number=pr_number,
                risk_level=policy_result.final_risk.value,
                comment_id=comment.id,
            )
            return ReviewPipelineResult(
                pr_run_id=pr_run_id,
                status=PRRunStatus.COMPLETED,
                mode=policy.mode,
                policy_result=policy_result,
                review_report=review_report,
                comment=comment,
            )

        except Exception as exc:
            logger.exception("read_only_review_pipeline_failed", error=str(exc))
            with self._session_factory() as session:
                run = session.get(PRRun, pr_run_id)
                if run is not None:
                    run.status = PRRunStatus.FAILED.value
                    session.add(
                        AuditLog(
                            pr_run_id=pr_run_id,
                            actor="review_pipeline",
                            action="pipeline_failed",
                            mode=run.mode,
                            risk_level=run.risk_level,
                            details={"error": str(exc)},
                        )
                    )
                    session.commit()
            raise
