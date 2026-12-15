from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request, status
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import case, func, select
from sqlalchemy.orm import Session, sessionmaker

from app.api.auth import require_dashboard_scope
from app.config import Settings
from app.db.models import AgentTrace, AuditLog, PRRun, PRRunStatus
from app.policy.engine import IMMUTABLE_HIGH_RISK_PATHS
from app.policy.schema import PRPolicy, load_policy_yaml
from evals.runner import EvalSummaryReport, load_dataset, run_offline_eval

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_EXAMPLE_POLICY_PATH = PROJECT_ROOT / ".pr-policy.example.yaml"
DEFAULT_EVAL_REPORT_PATH = PROJECT_ROOT / "evals" / "latest_report.json"
DEFAULT_EVAL_DATASET_PATH = PROJECT_ROOT / "evals" / "sample_prs.json"


class RepoStatusSummary(BaseModel):
    """Per-repository governance summary shown on the Dashboard."""

    repo_full_name: str
    latest_mode: str
    total_runs: int
    auto_approved: int
    escalated: int
    changes_requested: int
    last_run_at: datetime


class DashboardSummaryResponse(BaseModel):
    """Aggregate KPIs, distributions, and token/cost telemetry computed via SQL aggregations."""

    window_days: int | None = None
    total_runs: int
    completed_runs: int
    escalated_runs: int
    failed_runs: int
    in_progress_runs: int
    risk_distribution: dict[str, int]
    decision_distribution: dict[str, int]
    mode_distribution: dict[str, int]
    auto_approve_rate: float
    human_escalation_rate: float
    total_prompt_tokens: int
    total_completion_tokens: int
    total_tokens: int
    total_cost_usd: float
    avg_tokens_per_run: float
    avg_cost_usd_per_run: float
    repositories: list[RepoStatusSummary] = Field(default_factory=list)


class PRRunListItem(BaseModel):
    """Summary row for PR run table and selector."""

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
    total_prompt_tokens: int = 0
    total_completion_tokens: int = 0
    total_tokens: int = 0
    total_cost_usd: float = 0.0
    created_at: datetime
    updated_at: datetime


class PRRunListResponse(BaseModel):
    """Paginated PR runs response."""

    total: int
    limit: int
    offset: int
    items: list[PRRunListItem] = Field(default_factory=list)


class AgentTraceItem(BaseModel):
    """Serialized AgentTrace step for trajectory replay."""

    id: str
    agent_name: str
    stage: str
    model_tier: str | None = None
    model_name: str | None = None
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    cost_usd: float
    latency_ms: float
    status: str
    output_payload: dict[str, Any] | None = None
    error_message: str | None = None
    created_at: datetime


class AuditLogItem(BaseModel):
    """Serialized immutable AuditLog event for trajectory replay."""

    id: str
    actor: str
    action: str
    mode: str
    risk_level: str | None = None
    decision: str | None = None
    details: dict[str, Any] | None = None
    created_at: datetime


class PRRunTimelineResponse(BaseModel):
    """Complete single-PR governance trajectory, traces, guardrail violations, and checklist."""

    run: PRRunListItem
    traces: list[AgentTraceItem] = Field(default_factory=list)
    audit_logs: list[AuditLogItem] = Field(default_factory=list)
    policy_reasons: list[str] = Field(default_factory=list)
    human_review_checklist: list[dict[str, Any]] = Field(default_factory=list)
    guardrail_violations: list[dict[str, Any]] = Field(default_factory=list)
    discarded_diff_snapshot: str | None = None
    ci_status: dict[str, Any] | None = None


class PolicyValidateRequest(BaseModel):
    """Request body for validating .pr-policy.yaml content."""

    raw_yaml: str


class PolicyValidateResponse(BaseModel):
    """Validation result including server-enforced security floors and warnings."""

    valid: bool
    policy: PRPolicy | None = None
    warnings: list[str] = Field(default_factory=list)
    immutable_high_risk_paths: list[str] = Field(
        default_factory=lambda: list(IMMUTABLE_HIGH_RISK_PATHS)
    )
    server_enforce_forbid_test_deletion: bool = True
    error: str | None = None


class PolicyExampleResponse(BaseModel):
    """Local example repository policy template and parsed schema (sandbox only)."""

    source: Literal["example_template"] = "example_template"
    source_label: str = ".pr-policy.example.yaml (local example template)"
    raw_yaml: str
    policy: PRPolicy
    immutable_high_risk_paths: list[str]
    server_enforce_forbid_test_deletion: bool


class PolicyEvalRunRequest(BaseModel):
    """Optional custom .pr-policy.yaml payload for shadow backtest execution."""

    raw_yaml: str | None = None


def _to_run_item(run: PRRun) -> PRRunListItem:
    return PRRunListItem(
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
        total_tokens=run.total_prompt_tokens + run.total_completion_tokens,
        total_cost_usd=run.total_cost_usd,
        created_at=run.created_at,
        updated_at=run.updated_at,
    )


def build_dashboard_router(
    *,
    example_policy_path: Path | None = None,
    eval_report_path: Path | None = None,
    eval_dataset_path: Path | None = None,
) -> APIRouter:
    """Create the authenticated MergeGate governance console API router."""
    router = APIRouter(prefix="/api/v1", tags=["dashboard"])
    policy_file = example_policy_path or DEFAULT_EXAMPLE_POLICY_PATH
    report_file = eval_report_path or DEFAULT_EVAL_REPORT_PATH
    dataset_file = eval_dataset_path or DEFAULT_EVAL_DATASET_PATH

    def _get_session_factory(request: Request) -> sessionmaker[Session]:
        return request.app.state.session_factory  # type: ignore[no-any-return]

    def _get_settings(request: Request) -> Settings:
        return request.app.state.settings  # type: ignore[no-any-return]

    @router.get(
        "/dashboard/summary",
        response_model=DashboardSummaryResponse,
        dependencies=[require_dashboard_scope("read")],
    )
    async def get_dashboard_summary(
        request: Request,
        days: int | None = Query(default=None, ge=1, le=365),
        repo_limit: int = Query(default=50, ge=1, le=200),
    ) -> DashboardSummaryResponse:
        session_factory = _get_session_factory(request)
        cutoff = datetime.now(UTC) - timedelta(days=days) if days is not None else None
        time_filters = [PRRun.created_at >= cutoff] if cutoff is not None else []

        with session_factory() as session:
            # 1. Overall totals & token/cost sums computed in SQL
            totals_row = session.execute(
                select(
                    func.count(PRRun.id),
                    func.coalesce(func.sum(PRRun.total_prompt_tokens), 0),
                    func.coalesce(func.sum(PRRun.total_completion_tokens), 0),
                    func.coalesce(func.sum(PRRun.total_cost_usd), 0.0),
                ).where(*time_filters)
            ).one()

            total_runs = int(totals_row[0] or 0)
            total_prompt = int(totals_row[1] or 0)
            total_completion = int(totals_row[2] or 0)
            total_cost = float(totals_row[3] or 0.0)

            # 2. Status breakdown in SQL
            status_rows = session.execute(
                select(PRRun.status, func.count(PRRun.id))
                .where(*time_filters)
                .group_by(PRRun.status)
            ).all()
            status_counts = {str(s): int(c) for s, c in status_rows}
            completed_runs = status_counts.get(PRRunStatus.COMPLETED.value, 0)
            escalated_runs = status_counts.get(PRRunStatus.ESCALATE_TO_HUMAN.value, 0)
            failed_runs = status_counts.get(PRRunStatus.FAILED.value, 0)
            in_progress_runs = max(0, total_runs - completed_runs - escalated_runs - failed_runs)

            # 3. Risk distribution in SQL
            risk_dist = {"LOW": 0, "MEDIUM": 0, "HIGH": 0, "UNCLASSIFIED": 0}
            risk_rows = session.execute(
                select(PRRun.risk_level, func.count(PRRun.id))
                .where(*time_filters)
                .group_by(PRRun.risk_level)
            ).all()
            for r_level, count in risk_rows:
                key = str(r_level) if r_level in risk_dist else "UNCLASSIFIED"
                risk_dist[key] += int(count)

            # 4. Decision distribution in SQL
            decision_dist = {
                "AUTO_APPROVE": 0,
                "REQUEST_CHANGES": 0,
                "ESCALATE_TO_HUMAN": 0,
                "PENDING": 0,
            }
            dec_rows = session.execute(
                select(PRRun.decision, func.count(PRRun.id))
                .where(*time_filters)
                .group_by(PRRun.decision)
            ).all()
            for dec_val, count in dec_rows:
                key = str(dec_val) if dec_val in decision_dist else "PENDING"
                decision_dist[key] += int(count)

            # 5. Mode distribution in SQL
            mode_dist = {"observe": 0, "enforce": 0}
            mode_rows = session.execute(
                select(PRRun.mode, func.count(PRRun.id))
                .where(*time_filters)
                .group_by(PRRun.mode)
            ).all()
            for mode_val, count in mode_rows:
                key = str(mode_val) if mode_val in mode_dist else "observe"
                mode_dist[key] += int(count)

            # 6. Bounded per-repository summary in SQL (no full-table scan into Python memory)
            repo_rows = session.execute(
                select(
                    PRRun.repo_full_name,
                    func.count(PRRun.id),
                    func.coalesce(
                        func.sum(case((PRRun.decision == "AUTO_APPROVE", 1), else_=0)), 0
                    ),
                    func.coalesce(
                        func.sum(case((PRRun.decision == "ESCALATE_TO_HUMAN", 1), else_=0)), 0
                    ),
                    func.coalesce(
                        func.sum(case((PRRun.decision == "REQUEST_CHANGES", 1), else_=0)), 0
                    ),
                    func.max(PRRun.created_at),
                )
                .where(*time_filters)
                .group_by(PRRun.repo_full_name)
                .order_by(func.max(PRRun.created_at).desc())
                .limit(repo_limit)
            ).all()

            repositories: list[RepoStatusSummary] = []
            for repo_name, r_total, r_auto, r_esc, r_req, last_dt in repo_rows:
                latest_mode = session.scalar(
                    select(PRRun.mode)
                    .where(PRRun.repo_full_name == repo_name, *time_filters)
                    .order_by(PRRun.created_at.desc())
                    .limit(1)
                )
                repositories.append(
                    RepoStatusSummary(
                        repo_full_name=str(repo_name),
                        latest_mode=str(latest_mode or "observe"),
                        total_runs=int(r_total or 0),
                        auto_approved=int(r_auto or 0),
                        escalated=int(r_esc or 0),
                        changes_requested=int(r_req or 0),
                        last_run_at=last_dt,
                    )
                )

        total_tokens = total_prompt + total_completion
        auto_approve_rate = (
            round(decision_dist["AUTO_APPROVE"] / total_runs, 4) if total_runs else 0.0
        )
        human_escalation_rate = (
            round(decision_dist["ESCALATE_TO_HUMAN"] / total_runs, 4) if total_runs else 0.0
        )

        return DashboardSummaryResponse(
            window_days=days,
            total_runs=total_runs,
            completed_runs=completed_runs,
            escalated_runs=escalated_runs,
            failed_runs=failed_runs,
            in_progress_runs=in_progress_runs,
            risk_distribution=risk_dist,
            decision_distribution=decision_dist,
            mode_distribution=mode_dist,
            auto_approve_rate=auto_approve_rate,
            human_escalation_rate=human_escalation_rate,
            total_prompt_tokens=total_prompt,
            total_completion_tokens=total_completion,
            total_tokens=total_tokens,
            total_cost_usd=round(total_cost, 6),
            avg_tokens_per_run=round(total_tokens / total_runs, 1) if total_runs else 0.0,
            avg_cost_usd_per_run=round(total_cost / total_runs, 6) if total_runs else 0.0,
            repositories=repositories,
        )

    @router.get(
        "/runs",
        response_model=PRRunListResponse,
        dependencies=[require_dashboard_scope("read")],
    )
    async def list_pr_runs(
        request: Request,
        risk_level: str | None = Query(default=None),
        status_filter: str | None = Query(default=None, alias="status"),
        decision: str | None = Query(default=None),
        mode: str | None = Query(default=None),
        repo: str | None = Query(default=None),
        days: int | None = Query(default=None, ge=1, le=365),
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> PRRunListResponse:
        session_factory = _get_session_factory(request)
        stmt = select(PRRun)
        count_stmt = select(func.count(PRRun.id))

        if risk_level:
            stmt = stmt.where(PRRun.risk_level == risk_level.upper())
            count_stmt = count_stmt.where(PRRun.risk_level == risk_level.upper())
        if status_filter:
            stmt = stmt.where(PRRun.status == status_filter.upper())
            count_stmt = count_stmt.where(PRRun.status == status_filter.upper())
        if decision:
            stmt = stmt.where(PRRun.decision == decision.upper())
            count_stmt = count_stmt.where(PRRun.decision == decision.upper())
        if mode:
            stmt = stmt.where(PRRun.mode == mode.lower())
            count_stmt = count_stmt.where(PRRun.mode == mode.lower())
        if repo:
            stmt = stmt.where(PRRun.repo_full_name == repo)
            count_stmt = count_stmt.where(PRRun.repo_full_name == repo)
        if days is not None:
            cutoff = datetime.now(UTC) - timedelta(days=days)
            stmt = stmt.where(PRRun.created_at >= cutoff)
            count_stmt = count_stmt.where(PRRun.created_at >= cutoff)

        stmt = stmt.order_by(PRRun.created_at.desc()).offset(offset).limit(limit)

        with session_factory() as session:
            total = int(session.scalar(count_stmt) or 0)
            runs = session.scalars(stmt).all()

        return PRRunListResponse(
            total=total,
            limit=limit,
            offset=offset,
            items=[_to_run_item(r) for r in runs],
        )

    @router.get(
        "/runs/{pr_run_id}/timeline",
        response_model=PRRunTimelineResponse,
        dependencies=[require_dashboard_scope("read")],
    )
    async def get_pr_run_timeline(
        request: Request,
        pr_run_id: str,
    ) -> PRRunTimelineResponse:
        session_factory = _get_session_factory(request)
        with session_factory() as session:
            run = session.get(PRRun, pr_run_id)
            if run is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"PR run '{pr_run_id}' not found",
                )
            traces = session.scalars(
                select(AgentTrace)
                .where(AgentTrace.pr_run_id == pr_run_id)
                .order_by(AgentTrace.created_at.asc())
            ).all()
            audits = session.scalars(
                select(AuditLog)
                .where(AuditLog.pr_run_id == pr_run_id)
                .order_by(AuditLog.created_at.asc())
            ).all()

        policy_reasons: list[str] = []
        checklist: list[dict[str, Any]] = []
        guardrail_violations: list[dict[str, Any]] = []
        discarded_diff: str | None = None
        ci_status: dict[str, Any] | None = None

        for audit in audits:
            details = audit.details or {}
            if audit.action == "policy_evaluated" and isinstance(details.get("reasons"), list):
                policy_reasons = [str(r) for r in details["reasons"]]
            elif audit.action == "ci_status_fetched":
                ci_status = details
            elif audit.action == "decision_made":
                payload = details.get("decision_payload") or details
                if isinstance(payload, dict) and isinstance(
                    payload.get("human_review_checklist"), list
                ):
                    checklist = list(payload["human_review_checklist"])
            elif audit.action == "guardrail_blocked":
                if isinstance(details.get("violations"), list):
                    guardrail_violations = list(details["violations"])
                if isinstance(details.get("diff_snapshot"), str) and details["diff_snapshot"]:
                    discarded_diff = details["diff_snapshot"]
            elif audit.action == "escalated_to_human":
                if not guardrail_violations and isinstance(details.get("violations"), list):
                    guardrail_violations = list(details["violations"])
                if not discarded_diff and isinstance(details.get("discarded_diff_snapshot"), str):
                    discarded_diff = details["discarded_diff_snapshot"]

        return PRRunTimelineResponse(
            run=_to_run_item(run),
            traces=[
                AgentTraceItem(
                    id=t.id,
                    agent_name=t.agent_name,
                    stage=t.stage,
                    model_tier=t.model_tier,
                    model_name=t.model_name,
                    prompt_tokens=t.prompt_tokens,
                    completion_tokens=t.completion_tokens,
                    total_tokens=t.total_tokens,
                    cost_usd=t.cost_usd,
                    latency_ms=t.latency_ms,
                    status=t.status,
                    output_payload=t.output_payload,
                    error_message=t.error_message,
                    created_at=t.created_at,
                )
                for t in traces
            ],
            audit_logs=[
                AuditLogItem(
                    id=a.id,
                    actor=a.actor,
                    action=a.action,
                    mode=a.mode,
                    risk_level=a.risk_level,
                    decision=a.decision,
                    details=a.details,
                    created_at=a.created_at,
                )
                for a in audits
            ],
            policy_reasons=policy_reasons,
            human_review_checklist=checklist,
            guardrail_violations=guardrail_violations,
            discarded_diff_snapshot=discarded_diff,
            ci_status=ci_status,
        )

    @router.get(
        "/policy/example",
        response_model=PolicyExampleResponse,
        dependencies=[require_dashboard_scope("read")],
    )
    async def get_policy_example(request: Request) -> PolicyExampleResponse:
        settings = _get_settings(request)
        raw_yaml = (
            policy_file.read_text(encoding="utf-8")
            if policy_file.exists()
            else "version: '1.0'\nmode: 'observe'\n"
        )
        parsed = load_policy_yaml(raw_yaml)
        return PolicyExampleResponse(
            source="example_template",
            source_label=".pr-policy.example.yaml (local example template)",
            raw_yaml=raw_yaml,
            policy=parsed,
            immutable_high_risk_paths=list(IMMUTABLE_HIGH_RISK_PATHS),
            server_enforce_forbid_test_deletion=settings.enforce_forbid_test_deletion,
        )

    @router.post(
        "/policy/validate",
        response_model=PolicyValidateResponse,
        dependencies=[require_dashboard_scope("read")],
    )
    async def validate_policy(
        request: Request,
        body: PolicyValidateRequest,
    ) -> PolicyValidateResponse:
        settings = _get_settings(request)
        try:
            policy = load_policy_yaml(body.raw_yaml)
        except (ValueError, TypeError, ValidationError) as exc:
            return PolicyValidateResponse(
                valid=False,
                policy=None,
                server_enforce_forbid_test_deletion=settings.enforce_forbid_test_deletion,
                error=str(exc),
            )

        warnings: list[str] = []
        if settings.enforce_forbid_test_deletion and not policy.steward.forbid_test_deletion:
            warnings.append(
                "Repository sets forbid_test_deletion=false, but server security floor "
                "enforces forbid_test_deletion=true."
            )
        if policy.mode == "enforce":
            warnings.append(
                "Mode is set to 'enforce': automated APPROVE / REQUEST_CHANGES actions will be "
                "applied directly to PRs."
            )
        if not policy.approvals.require_human_on_high_risk:
            warnings.append(
                "require_human_on_high_risk is disabled; strongly recommended to keep true in production."
            )

        return PolicyValidateResponse(
            valid=True,
            policy=policy,
            warnings=warnings,
            server_enforce_forbid_test_deletion=settings.enforce_forbid_test_deletion,
        )

    @router.get(
        "/evals/latest",
        response_model=EvalSummaryReport,
        dependencies=[require_dashboard_scope("read")],
    )
    async def get_latest_eval_report() -> EvalSummaryReport:
        if not report_file.exists():
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="No offline evaluation report found. Run evals/runner.py or POST /api/v1/evals/run.",
            )
        raw = json.loads(report_file.read_text(encoding="utf-8"))
        return EvalSummaryReport.model_validate(raw)

    @router.post(
        "/evals/run",
        response_model=EvalSummaryReport,
        dependencies=[require_dashboard_scope("eval")],
    )
    async def run_shadow_eval(body: PolicyEvalRunRequest) -> EvalSummaryReport:
        if not dataset_file.exists():
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Evaluation dataset not found at '{dataset_file}'",
            )
        try:
            policy = load_policy_yaml(body.raw_yaml) if body.raw_yaml else PRPolicy()
        except (ValueError, TypeError, ValidationError) as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"Invalid policy YAML: {exc}",
            ) from exc

        cases = load_dataset(dataset_file)
        return await run_offline_eval(
            cases,
            dataset_name=dataset_file.stem,
            policy=policy,
        )

    return router
