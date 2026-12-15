from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request, status
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from sqlalchemy import Engine, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.agents.approver import ApproverAgent
from app.agents.reviewer import ReviewerAgent
from app.agents.steward import StewardAgent
from app.api.auth import require_dashboard_scope
from app.api.dashboard import build_dashboard_router
from app.config import Settings, get_settings
from app.core.llm_router import LLMRouter
from app.core.review_pipeline import ReadOnlyReviewPipeline
from app.core.sandbox import SandboxConfig, SandboxRunner
from app.core.state_machine import TERMINAL_STATUSES, PRStateMachine, WorkspaceFactory
from app.core.workspace_factory import GitProviderWorkspaceFactory
from app.db.models import AuditLog, PRRun, PRRunStatus
from app.db.session import create_db_engine, create_session_factory, init_db
from app.logging import bind_pr_run_id, clear_log_context, configure_logging, get_logger
from app.policy.engine import PolicyEngine
from app.providers.base import GitProvider, WebhookEvent
from app.providers.github import GitHubProvider

CI_WEBHOOK_EVENTS: frozenset[str] = frozenset({"check_suite", "workflow_run"})


class HealthResponse(BaseModel):
    """Response model for service health checks."""

    status: Literal["ok"] = "ok"
    app_name: str
    provider: str
    default_mode: str


class WebhookAckResponse(BaseModel):
    """Structured response returned for incoming Git webhooks."""

    status: Literal["accepted", "duplicate", "ignored"]
    pr_run_id: str | None = None
    pr_run_ids: list[str] = Field(default_factory=list)
    repo_full_name: str | None = None
    pr_number: int | None = None
    head_sha: str | None = None
    mode: str | None = None
    reason: str | None = None


class PRRunDetailResponse(BaseModel):
    """PR run inspection response."""

    id: str
    provider: str
    repo_full_name: str
    pr_number: int
    head_sha: str
    base_branch: str
    base_sha: str | None = None
    head_branch: str
    title: str
    author: str
    mode: str
    status: str
    risk_level: str | None = None
    decision: str | None = None
    steward_retries: int = 0
    total_prompt_tokens: int
    total_completion_tokens: int
    total_cost_usd: float


def _build_default_provider(settings: Settings) -> GitProvider:
    if settings.git_provider == "github":
        return GitHubProvider(
            token=settings.github_token,
            webhook_secret=settings.github_webhook_secret,
            api_base_url=settings.github_api_base_url,
        )
    raise NotImplementedError(
        f"Provider '{settings.git_provider}' is not implemented yet (GitHub is active)."
    )


def _find_by_delivery(session: Session, delivery_id: str | None) -> PRRun | None:
    if not delivery_id:
        return None
    return session.scalar(select(PRRun).where(PRRun.delivery_id == delivery_id))


def _find_by_commit(session: Session, event: WebhookEvent) -> PRRun | None:
    return session.scalar(
        select(PRRun).where(
            PRRun.provider == event.provider,
            PRRun.repo_full_name == event.repo_full_name,
            PRRun.pr_number == event.pr_number,
            PRRun.head_sha == event.head_sha,
        )
    )


def _ci_delivery_already_audited(session: Session, pr_run_id: str, delivery_id: str | None) -> bool:
    if not delivery_id:
        return False
    audits = session.scalars(
        select(AuditLog).where(
            AuditLog.pr_run_id == pr_run_id,
            AuditLog.action.in_(("ci_event_received", "pr_received")),
        )
    ).all()
    return any((a.details or {}).get("delivery_id") == delivery_id for a in audits)


def _was_deferred_for_incomplete_ci(session: Session, run: PRRun) -> bool:
    """Return True if an ESCALATE_TO_HUMAN run was deferred solely because remote CI was pending/unknown."""
    if run.status != PRRunStatus.ESCALATE_TO_HUMAN.value:
        return False
    if run.risk_level == "HIGH":
        return False

    audits = session.scalars(
        select(AuditLog)
        .where(AuditLog.pr_run_id == run.id)
        .order_by(AuditLog.created_at.asc())
    ).all()
    blocking_actions = {
        "steward_escalated",
        "steward_escalated_terminal",
        "guardrail_blocked",
        "token_budget_exceeded",
    }
    if any(a.action in blocking_actions for a in audits):
        return False

    ci_audits = [a for a in audits if a.action == "ci_status_fetched" and a.details]
    if not ci_audits:
        return False
    last_ci_state = str(ci_audits[-1].details.get("state", "")).lower()
    return last_ci_state in {"pending", "unknown"}


def create_app(
    *,
    settings: Settings | None = None,
    engine: Engine | None = None,
    git_provider: GitProvider | None = None,
    llm_router: LLMRouter | None = None,
    policy_engine: PolicyEngine | None = None,
    reviewer_agent: ReviewerAgent | None = None,
    approver_agent: ApproverAgent | None = None,
    sandbox_runner: SandboxRunner | None = None,
    steward_agent: StewardAgent | None = None,
    workspace_factory: WorkspaceFactory | None = None,
    auto_run_pipeline: bool = True,
    use_semantic_classifier: bool = True,
    use_approver_llm: bool = True,
    orchestrator_mode: Literal["state_machine", "read_only"] = "state_machine",
) -> FastAPI:
    """Create and wire the MergeGate FastAPI application with full default Steward wiring."""
    app_settings = settings or get_settings()
    configure_logging(app_settings.log_level)

    db_engine = engine or create_db_engine(app_settings.database_url)
    session_factory: sessionmaker[Session] = create_session_factory(db_engine)
    provider = git_provider or _build_default_provider(app_settings)
    router = llm_router or LLMRouter.from_settings(app_settings)
    p_engine = policy_engine or PolicyEngine(llm_router=router)
    reviewer = reviewer_agent or ReviewerAgent(llm_router=router)
    approver = approver_agent or ApproverAgent(llm_router=router)
    sandbox = sandbox_runner or SandboxRunner(config=SandboxConfig())
    steward = steward_agent or StewardAgent(
        llm_router=router,
        sandbox_runner=sandbox,
        enforce_forbid_test_deletion=app_settings.enforce_forbid_test_deletion,
        max_steps_per_attempt=app_settings.steward_max_steps_per_attempt,
    )
    ws_factory: WorkspaceFactory = workspace_factory or GitProviderWorkspaceFactory(
        git_provider=provider,
        max_patch_bytes=app_settings.steward_max_patch_bytes,
    )

    review_pipeline = ReadOnlyReviewPipeline(
        session_factory=session_factory,
        git_provider=provider,
        policy_engine=p_engine,
        reviewer_agent=reviewer,
        use_semantic_classifier=use_semantic_classifier,
    )
    state_machine = PRStateMachine(
        session_factory=session_factory,
        git_provider=provider,
        policy_engine=p_engine,
        reviewer_agent=reviewer,
        approver_agent=approver,
        steward_agent=steward,
        workspace_factory=ws_factory,
        use_semantic_classifier=use_semantic_classifier,
        use_approver_llm=use_approver_llm,
    )

    @asynccontextmanager
    async def lifespan(_app_instance: FastAPI) -> AsyncGenerator[None, None]:
        init_db(db_engine)
        yield
        await provider.aclose()

    app = FastAPI(
        title=app_settings.app_name,
        version="0.5.0",
        lifespan=lifespan,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=app_settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.include_router(build_dashboard_router())
    app.state.settings = app_settings
    app.state.engine = db_engine
    app.state.session_factory = session_factory
    app.state.git_provider = provider
    app.state.llm_router = router
    app.state.policy_engine = p_engine
    app.state.reviewer_agent = reviewer
    app.state.approver_agent = approver
    app.state.sandbox_runner = sandbox
    app.state.steward_agent = steward
    app.state.workspace_factory = ws_factory
    app.state.review_pipeline = review_pipeline
    app.state.state_machine = state_machine

    def _schedule_run(background_tasks: BackgroundTasks, run_id: str) -> None:
        if not auto_run_pipeline:
            return
        if orchestrator_mode == "read_only":
            background_tasks.add_task(review_pipeline.execute, run_id)
        else:
            background_tasks.add_task(state_machine.execute, run_id)

    def _ingest_single_event(
        event: WebhookEvent,
        background_tasks: BackgroundTasks,
        *,
        allow_shared_delivery_id: bool,
    ) -> WebhookAckResponse:
        scoped_delivery = (
            f"{event.delivery_id}#pr{event.pr_number}"
            if (allow_shared_delivery_id and event.delivery_id)
            else event.delivery_id
        )

        with session_factory() as session:
            by_delivery = _find_by_delivery(session, scoped_delivery)
            if by_delivery is not None:
                bind_pr_run_id(by_delivery.id)
                return WebhookAckResponse(
                    status="duplicate",
                    pr_run_id=by_delivery.id,
                    pr_run_ids=[by_delivery.id],
                    repo_full_name=by_delivery.repo_full_name,
                    pr_number=by_delivery.pr_number,
                    head_sha=by_delivery.head_sha,
                    mode=by_delivery.mode,
                )

            existing = _find_by_commit(session, event)
            if existing is not None:
                bind_pr_run_id(existing.id)
                logger = get_logger("mergegate.webhook", pr_run_id=existing.id)

                if event.event_type in CI_WEBHOOK_EVENTS:
                    if _ci_delivery_already_audited(session, existing.id, event.delivery_id):
                        return WebhookAckResponse(
                            status="duplicate",
                            pr_run_id=existing.id,
                            pr_run_ids=[existing.id],
                            repo_full_name=existing.repo_full_name,
                            pr_number=existing.pr_number,
                            head_sha=existing.head_sha,
                            mode=existing.mode,
                        )
                    can_recheck_ci = (
                        existing.status not in TERMINAL_STATUSES
                        or _was_deferred_for_incomplete_ci(session, existing)
                    )
                    if existing.status in TERMINAL_STATUSES and can_recheck_ci:
                        existing.status = PRRunStatus.RECEIVED.value
                    session.add(
                        AuditLog(
                            pr_run_id=existing.id,
                            actor="webhook",
                            action="ci_event_received",
                            mode=existing.mode,
                            risk_level=existing.risk_level,
                            details={
                                "event_type": event.event_type,
                                "ci_conclusion": event.ci_conclusion,
                                "delivery_id": event.delivery_id,
                                "head_sha": event.head_sha,
                                "recheck_triggered": can_recheck_ci,
                            },
                        )
                    )
                    session.commit()
                    logger.info(
                        "webhook_ci_event_recorded",
                        event_type=event.event_type,
                        ci_conclusion=event.ci_conclusion,
                        existing_status=existing.status,
                    )
                    if can_recheck_ci:
                        _schedule_run(background_tasks, existing.id)
                        return WebhookAckResponse(
                            status="accepted",
                            pr_run_id=existing.id,
                            pr_run_ids=[existing.id],
                            repo_full_name=existing.repo_full_name,
                            pr_number=existing.pr_number,
                            head_sha=existing.head_sha,
                            mode=existing.mode,
                        )
                    return WebhookAckResponse(
                        status="duplicate",
                        pr_run_id=existing.id,
                        pr_run_ids=[existing.id],
                        repo_full_name=existing.repo_full_name,
                        pr_number=existing.pr_number,
                        head_sha=existing.head_sha,
                        mode=existing.mode,
                        reason="run_already_terminal",
                    )

                logger.info(
                    "webhook_duplicate_ignored",
                    repo=event.repo_full_name,
                    pr_number=event.pr_number,
                    head_sha=event.head_sha,
                    delivery_id=event.delivery_id,
                )
                return WebhookAckResponse(
                    status="duplicate",
                    pr_run_id=existing.id,
                    pr_run_ids=[existing.id],
                    repo_full_name=existing.repo_full_name,
                    pr_number=existing.pr_number,
                    head_sha=existing.head_sha,
                    mode=existing.mode,
                )

            pr_run = PRRun(
                provider=event.provider,
                repo_full_name=event.repo_full_name,
                pr_number=event.pr_number,
                head_sha=event.head_sha,
                base_branch=event.base_branch,
                base_sha=event.base_sha,
                head_branch=event.head_branch,
                title=event.title,
                author=event.author,
                delivery_id=scoped_delivery,
                mode=app_settings.default_mode,
                status=PRRunStatus.RECEIVED.value,
            )
            session.add(pr_run)
            try:
                session.flush()
            except IntegrityError:
                session.rollback()
                concurrent = _find_by_delivery(session, scoped_delivery) or _find_by_commit(
                    session, event
                )
                if concurrent is not None:
                    bind_pr_run_id(concurrent.id)
                    return WebhookAckResponse(
                        status="duplicate",
                        pr_run_id=concurrent.id,
                        pr_run_ids=[concurrent.id],
                        repo_full_name=concurrent.repo_full_name,
                        pr_number=concurrent.pr_number,
                        head_sha=concurrent.head_sha,
                        mode=concurrent.mode,
                    )
                raise

            session.add(
                AuditLog(
                    pr_run_id=pr_run.id,
                    actor="webhook",
                    action="pr_received",
                    mode=pr_run.mode,
                    details={
                        "event_type": event.event_type,
                        "webhook_action": event.action,
                        "ci_conclusion": event.ci_conclusion,
                        "delivery_id": event.delivery_id,
                        "head_sha": event.head_sha,
                    },
                )
            )
            session.commit()

            pr_run_id = pr_run.id
            bind_pr_run_id(pr_run_id)
            logger = get_logger("mergegate.webhook", pr_run_id=pr_run_id)
            logger.info(
                "webhook_pr_run_created",
                repo=pr_run.repo_full_name,
                pr_number=pr_run.pr_number,
                head_sha=pr_run.head_sha,
                mode=pr_run.mode,
                event_type=event.event_type,
            )

        _schedule_run(background_tasks, pr_run_id)
        return WebhookAckResponse(
            status="accepted",
            pr_run_id=pr_run_id,
            pr_run_ids=[pr_run_id],
            repo_full_name=event.repo_full_name,
            pr_number=event.pr_number,
            head_sha=event.head_sha,
            mode=app_settings.default_mode,
        )

    @app.get("/health", response_model=HealthResponse)
    async def health() -> HealthResponse:
        return HealthResponse(
            app_name=app_settings.app_name,
            provider=provider.provider_name,
            default_mode=app_settings.default_mode,
        )

    @app.post(
        "/webhooks/github",
        response_model=WebhookAckResponse,
        status_code=status.HTTP_202_ACCEPTED,
    )
    async def github_webhook(
        request: Request,
        background_tasks: BackgroundTasks,
    ) -> WebhookAckResponse:
        clear_log_context()
        raw_body = await request.body()
        headers = dict(request.headers.items())

        if not provider.verify_webhook_signature(raw_body, headers):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid webhook signature",
            )

        try:
            events = provider.parse_webhook_events(raw_body, headers)
        except (ValueError, TypeError, KeyError) as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc

        if not events:
            return WebhookAckResponse(
                status="ignored",
                reason="unsupported_event_or_action",
            )

        multi = len(events) > 1
        acks = [
            _ingest_single_event(ev, background_tasks, allow_shared_delivery_id=multi)
            for ev in events
        ]
        if len(acks) == 1:
            return acks[0]

        accepted_ids = [a.pr_run_id for a in acks if a.status == "accepted" and a.pr_run_id]
        all_ids = [a.pr_run_id for a in acks if a.pr_run_id]
        overall_status: Literal["accepted", "duplicate", "ignored"] = (
            "accepted" if accepted_ids else "duplicate"
        )
        first = acks[0]
        return WebhookAckResponse(
            status=overall_status,
            pr_run_id=all_ids[0] if all_ids else None,
            pr_run_ids=all_ids,
            repo_full_name=first.repo_full_name,
            pr_number=first.pr_number,
            head_sha=first.head_sha,
            mode=first.mode,
            reason=first.reason if overall_status == "duplicate" else None,
        )

    @app.get(
        "/api/v1/runs/{pr_run_id}",
        response_model=PRRunDetailResponse,
        dependencies=[require_dashboard_scope("read")],
    )
    async def get_pr_run(pr_run_id: str) -> PRRunDetailResponse:
        with session_factory() as session:
            run = session.get(PRRun, pr_run_id)
            if run is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"PR run '{pr_run_id}' not found",
                )
            return PRRunDetailResponse(
                id=run.id,
                provider=run.provider,
                repo_full_name=run.repo_full_name,
                pr_number=run.pr_number,
                head_sha=run.head_sha,
                base_branch=run.base_branch,
                base_sha=run.base_sha,
                head_branch=run.head_branch,
                title=run.title,
                author=run.author,
                mode=run.mode,
                status=run.status,
                risk_level=run.risk_level,
                decision=run.decision,
                steward_retries=run.steward_retries,
                total_prompt_tokens=run.total_prompt_tokens,
                total_completion_tokens=run.total_completion_tokens,
                total_cost_usd=run.total_cost_usd,
            )

    return app


app = create_app()
