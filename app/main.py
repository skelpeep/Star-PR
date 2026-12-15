from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request, status
from pydantic import BaseModel
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session, sessionmaker

from app.agents.reviewer import ReviewerAgent
from app.config import Settings, get_settings
from app.core.llm_router import LLMRouter
from app.core.review_pipeline import ReadOnlyReviewPipeline
from app.db.models import AuditLog, PRRun, PRRunStatus
from app.db.session import create_db_engine, create_session_factory, init_db
from app.logging import bind_pr_run_id, clear_log_context, configure_logging, get_logger
from app.policy.engine import PolicyEngine
from app.providers.base import GitProvider, WebhookEvent
from app.providers.github import GitHubProvider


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
    head_branch: str
    title: str
    author: str
    mode: str
    status: str
    risk_level: str | None = None
    decision: str | None = None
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


def _find_existing_run(session: Session, event: WebhookEvent) -> PRRun | None:
    """Check idempotency by delivery_id or (provider, repo, pr_number, head_sha)."""
    if event.delivery_id:
        by_delivery = session.scalar(
            select(PRRun).where(PRRun.delivery_id == event.delivery_id)
        )
        if by_delivery is not None:
            return by_delivery

    return session.scalar(
        select(PRRun).where(
            PRRun.provider == event.provider,
            PRRun.repo_full_name == event.repo_full_name,
            PRRun.pr_number == event.pr_number,
            PRRun.head_sha == event.head_sha,
        )
    )


def create_app(
    *,
    settings: Settings | None = None,
    engine: Engine | None = None,
    git_provider: GitProvider | None = None,
    llm_router: LLMRouter | None = None,
    policy_engine: PolicyEngine | None = None,
    reviewer_agent: ReviewerAgent | None = None,
    auto_run_pipeline: bool = True,
    use_semantic_classifier: bool = True,
) -> FastAPI:
    """Create and wire the MergeGate FastAPI application with injectable dependencies."""
    app_settings = settings or get_settings()
    configure_logging(app_settings.log_level)

    db_engine = engine or create_db_engine(app_settings.database_url)
    session_factory: sessionmaker[Session] = create_session_factory(db_engine)
    provider = git_provider or _build_default_provider(app_settings)
    router = llm_router or LLMRouter.from_settings(app_settings)
    p_engine = policy_engine or PolicyEngine(llm_router=router)
    reviewer = reviewer_agent or ReviewerAgent(llm_router=router)
    review_pipeline = ReadOnlyReviewPipeline(
        session_factory=session_factory,
        git_provider=provider,
        policy_engine=p_engine,
        reviewer_agent=reviewer,
        use_semantic_classifier=use_semantic_classifier,
    )

    @asynccontextmanager
    async def lifespan(_app_instance: FastAPI) -> AsyncGenerator[None, None]:
        init_db(db_engine)
        yield
        await provider.aclose()

    app = FastAPI(
        title=app_settings.app_name,
        version="0.2.0",
        lifespan=lifespan,
    )
    app.state.settings = app_settings
    app.state.engine = db_engine
    app.state.session_factory = session_factory
    app.state.git_provider = provider
    app.state.llm_router = router
    app.state.policy_engine = p_engine
    app.state.reviewer_agent = reviewer
    app.state.review_pipeline = review_pipeline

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
            event = provider.parse_webhook_event(raw_body, headers)
        except (ValueError, TypeError, KeyError) as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc

        if event is None:
            return WebhookAckResponse(
                status="ignored",
                reason="unsupported_event_or_action",
            )

        with session_factory() as session:
            existing = _find_existing_run(session, event)
            if existing is not None:
                bind_pr_run_id(existing.id)
                logger = get_logger("mergegate.webhook", pr_run_id=existing.id)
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
                delivery_id=event.delivery_id,
                mode=app_settings.default_mode,
                status=PRRunStatus.RECEIVED.value,
            )
            session.add(pr_run)
            session.flush()

            audit = AuditLog(
                pr_run_id=pr_run.id,
                actor="webhook",
                action="pr_received",
                mode=pr_run.mode,
                details={
                    "event_type": event.event_type,
                    "webhook_action": event.action,
                    "delivery_id": event.delivery_id,
                    "head_sha": event.head_sha,
                },
            )
            session.add(audit)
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
            )

        if auto_run_pipeline:
            background_tasks.add_task(review_pipeline.execute, pr_run_id)

        return WebhookAckResponse(
            status="accepted",
            pr_run_id=pr_run_id,
            repo_full_name=event.repo_full_name,
            pr_number=event.pr_number,
            head_sha=event.head_sha,
            mode=app_settings.default_mode,
        )

    @app.get("/api/v1/runs/{pr_run_id}", response_model=PRRunDetailResponse)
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
                head_branch=run.head_branch,
                title=run.title,
                author=run.author,
                mode=run.mode,
                status=run.status,
                risk_level=run.risk_level,
                decision=run.decision,
                total_prompt_tokens=run.total_prompt_tokens,
                total_completion_tokens=run.total_completion_tokens,
                total_cost_usd=run.total_cost_usd,
            )

    return app


app = create_app()
