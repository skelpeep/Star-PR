from __future__ import annotations

import asyncio
import inspect
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic import BaseModel
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.agents.approver import (
    ApprovalDecision,
    ApproverAgent,
    render_decision_markdown,
)
from app.agents.reviewer import ReviewerAgent, ReviewReport
from app.agents.steward import IsolatedWorkspace, StewardAgent, StewardOutcome
from app.core.llm_router import ModelTier, TokenBudgetExceededError
from app.db.models import AgentTrace, AuditLog, ExternalAction, PRRun, PRRunStatus
from app.logging import bind_pr_run_id, get_logger
from app.policy.engine import PolicyEngine, PolicyEvaluationResult
from app.policy.schema import load_policy_yaml
from app.providers.base import CIStatus, GitProvider, PRDiff

POLICY_FILE_PATH = ".pr-policy.yaml"
TERMINAL_STATUSES: frozenset[str] = frozenset(
    {PRRunStatus.COMPLETED.value, PRRunStatus.ESCALATE_TO_HUMAN.value}
)

WorkspaceFactory = Callable[
    [str, int, str], IsolatedWorkspace | Awaitable[IsolatedWorkspace]
]


class ExternalActionInProgressError(RuntimeError):
    """Raised when another worker holds an active DB claim on the same external action_key."""

    def __init__(self, action_key: str) -> None:
        super().__init__(
            f"External action '{action_key}' is currently in progress on another worker"
        )
        self.action_key = action_key


class ExternalActionNeedsReconciliationError(RuntimeError):
    """Raised when a stale crashed-worker action cannot be confirmed remotely and needs human review."""

    def __init__(self, action_key: str, reason: str = "") -> None:
        msg = f"External action '{action_key}' has uncertain remote state and requires manual reconciliation"
        if reason:
            msg = f"{msg}: {reason}"
        super().__init__(msg)
        self.action_key = action_key


class StateMachineResult(BaseModel):
    """Structured final outcome of executing the full MergeGate PRStateMachine."""

    pr_run_id: str
    status: PRRunStatus
    mode: str
    skipped: bool = False
    recovered_from_failed: bool = False
    policy_result: PolicyEvaluationResult | None = None
    ci_status: CIStatus | None = None
    review_report: ReviewReport | None = None
    steward_outcome: StewardOutcome | None = None
    decision: ApprovalDecision | None = None
    comment_id: str | None = None
    review_action_id: str | None = None
    applied_labels: list[str] = []


def _render_steward_escalation_markdown(
    *,
    pr_run_id: str,
    mode: str,
    risk_level: str,
    steward_outcome: StewardOutcome,
    total_tokens: int,
    total_cost_usd: float,
) -> str:
    """Render deterministic human-escalation notification when Steward halts early."""
    lines = [
        "## MergeGate Human Escalation (PR Steward Halted)",
        "",
        "- **Decision:** `ESCALATE_TO_HUMAN`",
        f"- **Mode:** `{mode}`",
        f"- **Risk Level:** `{risk_level}`",
        f"- **Escalation Reason:** `{steward_outcome.escalation_reason or 'steward_halted'}`",
        f"- **Steward Attempts Used:** `{steward_outcome.attempts_used}`",
        "",
        "### Summary",
        steward_outcome.summary,
    ]
    if steward_outcome.guardrail_result and not steward_outcome.guardrail_result.passed:
        lines.extend(["", "### Guardrail Violations (Patch Discarded)"])
        for v in steward_outcome.guardrail_result.violations:
            lines.append(f"- `{v.category}` / `{v.rule_id}` in `{v.file}`: {v.reason}")
    lines.extend(
        [
            "",
            "### Required Action (@CodeOwner)",
            "- [ ] Review the escalation details and audit trail before approving or merging.",
            "",
            "---",
            (
                f"*Run ID: `{pr_run_id}` | Total Tokens: `{total_tokens}` | "
                f"Est. Cost: `${total_cost_usd:.6f}`*"
            ),
        ]
    )
    return "\n".join(lines)


class PRStateMachine:
    """End-to-end PR lifecycle state machine with idempotent actions, locks, and recovery.

    Flow:
        RECEIVED -> POLICY_EVAL -> REVIEWING -> [STEWARD_FIXING -> REVIEWING | ESCALATE_TO_HUMAN]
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
        action_claim_wait_seconds: float = 5.0,
        action_stale_lease_seconds: float = 120.0,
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
        self._action_claim_wait_seconds = action_claim_wait_seconds
        self._action_stale_lease_seconds = action_stale_lease_seconds
        self._run_locks: dict[str, asyncio.Lock] = {}
        self._run_lock_waiters: dict[str, int] = {}

    def _lock_for(self, pr_run_id: str) -> asyncio.Lock:
        lock = self._run_locks.get(pr_run_id)
        if lock is None:
            lock = asyncio.Lock()
            self._run_locks[pr_run_id] = lock
        return lock

    @staticmethod
    def _ensure_utc(dt: datetime) -> datetime:
        return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)

    def _try_claim_external_action(
        self,
        *,
        pr_run_id: str,
        action_key: str,
        action_type: str,
    ) -> tuple[str, dict[str, Any] | None]:
        """Atomically claim action_key via DB UNIQUE constraint / conditional UPDATE.

        Returns:
            ("claimed", None)        -> caller exclusively owns execution across all workers
            ("succeeded", payload)   -> already completed by another attempt/worker
            ("in_progress", None)    -> another worker holds a fresh active lease
        """
        now = datetime.now(UTC)
        with self._session_factory() as session:
            existing = session.scalar(
                select(ExternalAction).where(ExternalAction.action_key == action_key)
            )
            if existing is None:
                try:
                    session.add(
                        ExternalAction(
                            action_key=action_key,
                            pr_run_id=pr_run_id,
                            action_type=action_type,
                            status="IN_PROGRESS",
                            claimed_at=now,
                            updated_at=now,
                        )
                    )
                    session.commit()
                    return "claimed", None
                except IntegrityError:
                    session.rollback()
                    existing = session.scalar(
                        select(ExternalAction).where(ExternalAction.action_key == action_key)
                    )
                    if existing is None:
                        return "in_progress", None

            if existing.status == "SUCCEEDED" and existing.result_payload is not None:
                return "succeeded", dict(existing.result_payload)

            if existing.status == "NEEDS_MANUAL_RECONCILIATION":
                return "needs_reconciliation", None

            if existing.status == "FAILED":
                res = session.execute(
                    update(ExternalAction)
                    .where(
                        ExternalAction.action_key == action_key,
                        ExternalAction.status == "FAILED",
                    )
                    .values(
                        status="IN_PROGRESS",
                        claimed_at=now,
                        updated_at=now,
                        error_message=None,
                    )
                )
                session.commit()
                if res.rowcount == 1:
                    return "claimed", None
                return "in_progress", None

            # status == "IN_PROGRESS" (or "RECONCILING"): if lease expired, enter reconciliation
            # instead of blindly retrying a potentially already-applied remote side effect.
            claimed_at_utc = self._ensure_utc(existing.claimed_at)
            if existing.status == "IN_PROGRESS" and (
                now - claimed_at_utc >= timedelta(seconds=self._action_stale_lease_seconds)
            ):
                res = session.execute(
                    update(ExternalAction)
                    .where(
                        ExternalAction.action_key == action_key,
                        ExternalAction.status == "IN_PROGRESS",
                        ExternalAction.claimed_at == existing.claimed_at,
                    )
                    .values(status="RECONCILING", claimed_at=now, updated_at=now)
                )
                session.commit()
                if res.rowcount == 1:
                    return "reconcile", None

            return "in_progress", None

    async def _execute_idempotent_action(
        self,
        *,
        pr_run_id: str,
        mode: str,
        risk_level: str | None,
        decision: str | None,
        action_key: str,
        action_type: str,
        fn: Callable[[], Awaitable[dict[str, Any]]],
        reconcile_fn: Callable[[], Awaitable[dict[str, Any] | None]] | None = None,
    ) -> dict[str, Any]:
        """Run a remote Git provider side effect safely across processes, crashes, and retries."""
        deadline = time.monotonic() + self._action_claim_wait_seconds

        while True:
            claim_state, cached_payload = self._try_claim_external_action(
                pr_run_id=pr_run_id,
                action_key=action_key,
                action_type=action_type,
            )
            if claim_state == "succeeded" and cached_payload is not None:
                return cached_payload
            if claim_state == "needs_reconciliation":
                raise ExternalActionNeedsReconciliationError(action_key)
            if claim_state == "reconcile":
                return await self._reconcile_stale_action(
                    pr_run_id=pr_run_id,
                    mode=mode,
                    risk_level=risk_level,
                    decision=decision,
                    action_key=action_key,
                    action_type=action_type,
                    reconcile_fn=reconcile_fn,
                )
            if claim_state == "claimed":
                break
            if time.monotonic() >= deadline:
                raise ExternalActionInProgressError(action_key)
            await asyncio.sleep(0.02)

        with self._session_factory() as session:
            session.add(
                AuditLog(
                    pr_run_id=pr_run_id,
                    actor="state_machine",
                    action="external_action_started",
                    mode=mode,
                    risk_level=risk_level,
                    decision=decision,
                    details={"action_key": action_key, "action_type": action_type},
                )
            )
            session.commit()

        try:
            result_payload = await fn()
        except Exception as exc:
            now = datetime.now(UTC)
            with self._session_factory() as session:
                session.execute(
                    update(ExternalAction)
                    .where(ExternalAction.action_key == action_key)
                    .values(status="FAILED", error_message=str(exc), updated_at=now)
                )
                session.commit()
            raise

        succeeded_details = {
            "action_key": action_key,
            "action_type": action_type,
            **result_payload,
        }
        remote_id_val = str(result_payload.get("remote_id", "")) or None
        now = datetime.now(UTC)
        with self._session_factory() as session:
            session.execute(
                update(ExternalAction)
                .where(ExternalAction.action_key == action_key)
                .values(
                    status="SUCCEEDED",
                    remote_id=remote_id_val,
                    result_payload=succeeded_details,
                    error_message=None,
                    updated_at=now,
                )
            )
            session.add(
                AuditLog(
                    pr_run_id=pr_run_id,
                    actor="state_machine",
                    action="external_action_succeeded",
                    mode=mode,
                    risk_level=risk_level,
                    decision=decision,
                    details=succeeded_details,
                )
            )
            session.commit()
        return succeeded_details

    async def _reconcile_stale_action(
        self,
        *,
        pr_run_id: str,
        mode: str,
        risk_level: str | None,
        decision: str | None,
        action_key: str,
        action_type: str,
        reconcile_fn: Callable[[], Awaitable[dict[str, Any] | None]] | None,
    ) -> dict[str, Any]:
        """Reconcile a crashed worker's expired IN_PROGRESS action against remote markers.

        If the remote marker is found, mark SUCCEEDED without duplicating.
        If remote state cannot be confirmed, mark NEEDS_MANUAL_RECONCILIATION instead of retrying.
        """
        reconciled: dict[str, Any] | None = None
        reconcile_error: str = ""
        if reconcile_fn is not None:
            try:
                reconciled = await reconcile_fn()
            except Exception as exc:  # noqa: BLE001
                reconcile_error = str(exc)

        now = datetime.now(UTC)
        if reconciled is not None:
            details = {
                "action_key": action_key,
                "action_type": action_type,
                "reconciled": True,
                **reconciled,
            }
            remote_id_val = str(reconciled.get("remote_id", "")) or None
            with self._session_factory() as session:
                session.execute(
                    update(ExternalAction)
                    .where(ExternalAction.action_key == action_key)
                    .values(
                        status="SUCCEEDED",
                        remote_id=remote_id_val,
                        result_payload=details,
                        error_message=None,
                        updated_at=now,
                    )
                )
                session.add(
                    AuditLog(
                        pr_run_id=pr_run_id,
                        actor="state_machine",
                        action="external_action_reconciled",
                        mode=mode,
                        risk_level=risk_level,
                        decision=decision,
                        details=details,
                    )
                )
                session.commit()
            return details

        reason = reconcile_error or "Remote idempotency marker not confirmed after worker crash"
        with self._session_factory() as session:
            session.execute(
                update(ExternalAction)
                .where(ExternalAction.action_key == action_key)
                .values(
                    status="NEEDS_MANUAL_RECONCILIATION",
                    error_message=reason,
                    updated_at=now,
                )
            )
            session.add(
                AuditLog(
                    pr_run_id=pr_run_id,
                    actor="state_machine",
                    action="external_action_needs_reconciliation",
                    mode=mode,
                    risk_level=risk_level,
                    decision="ESCALATE_TO_HUMAN",
                    details={
                        "action_key": action_key,
                        "action_type": action_type,
                        "reason": reason,
                    },
                )
            )
            session.commit()
        raise ExternalActionNeedsReconciliationError(action_key, reason=reason)

    async def _find_comment_dict(
        self, repo_full_name: str, pr_number: int, marker: str
    ) -> dict[str, Any] | None:
        found = await self._git_provider.find_comment_by_marker(repo_full_name, pr_number, marker)
        if found is None:
            return None
        return {"remote_id": found.id, "url": found.url}

    async def _find_review_dict(
        self, repo_full_name: str, pr_number: int, marker: str
    ) -> dict[str, Any] | None:
        found = await self._git_provider.find_review_by_marker(repo_full_name, pr_number, marker)
        if found is None:
            return None
        return {"remote_id": found.id, "state": found.state, "url": found.url}

    async def _dispatch_decision_actions(
        self,
        *,
        pr_run_id: str,
        repo_full_name: str,
        pr_number: int,
        mode: str,
        risk_level: str,
        decision: ApprovalDecision,
        summary_markdown: str,
    ) -> tuple[str | None, str | None, list[str], str]:
        """Apply observe/enforce GitHub actions idempotently and return remote IDs."""
        comment_id: str | None = None
        review_action_id: str | None = None
        applied_labels: list[str] = []

        if mode == "observe":
            key = f"{pr_run_id}:observe_comment:{decision.decision}"
            marker = f"<!-- mergegate:idempotency-key:{key} -->"
            body = f"{summary_markdown}\n{marker}"
            res = await self._execute_idempotent_action(
                pr_run_id=pr_run_id,
                mode=mode,
                risk_level=risk_level,
                decision=decision.decision,
                action_key=key,
                action_type="post_comment",
                fn=lambda: self._post_comment_dict(repo_full_name, pr_number, body),
                reconcile_fn=lambda: self._find_comment_dict(repo_full_name, pr_number, marker),
            )
            comment_id = str(res.get("remote_id", "")) or None
            action_audit = "observe_comment_posted"
        else:
            if decision.decision == "AUTO_APPROVE":
                key = f"{pr_run_id}:enforce_approve"
                marker = f"<!-- mergegate:idempotency-key:{key} -->"
                body = f"{summary_markdown}\n{marker}"
                res = await self._execute_idempotent_action(
                    pr_run_id=pr_run_id,
                    mode=mode,
                    risk_level=risk_level,
                    decision=decision.decision,
                    action_key=key,
                    action_type="approve_pr",
                    fn=lambda: self._approve_pr_dict(repo_full_name, pr_number, body),
                    reconcile_fn=lambda: self._find_review_dict(repo_full_name, pr_number, marker),
                )
                review_action_id = str(res.get("remote_id", "")) or None
                action_audit = "enforce_pr_approved"
            elif decision.decision == "REQUEST_CHANGES":
                key = f"{pr_run_id}:enforce_request_changes"
                marker = f"<!-- mergegate:idempotency-key:{key} -->"
                body = f"{summary_markdown}\n{marker}"
                res = await self._execute_idempotent_action(
                    pr_run_id=pr_run_id,
                    mode=mode,
                    risk_level=risk_level,
                    decision=decision.decision,
                    action_key=key,
                    action_type="request_changes",
                    fn=lambda: self._request_changes_dict(repo_full_name, pr_number, body),
                    reconcile_fn=lambda: self._find_review_dict(repo_full_name, pr_number, marker),
                )
                review_action_id = str(res.get("remote_id", "")) or None
                action_audit = "enforce_changes_requested"
            else:
                key = f"{pr_run_id}:enforce_escalate_comment"
                marker = f"<!-- mergegate:idempotency-key:{key} -->"
                body = f"{summary_markdown}\n{marker}"
                res = await self._execute_idempotent_action(
                    pr_run_id=pr_run_id,
                    mode=mode,
                    risk_level=risk_level,
                    decision=decision.decision,
                    action_key=key,
                    action_type="post_comment",
                    fn=lambda: self._post_comment_dict(repo_full_name, pr_number, body),
                    reconcile_fn=lambda: self._find_comment_dict(repo_full_name, pr_number, marker),
                )
                comment_id = str(res.get("remote_id", "")) or None
                action_audit = "enforce_escalated_to_human"

            if decision.recommended_labels:
                label_key = f"{pr_run_id}:labels:{','.join(sorted(decision.recommended_labels))}"
                lbl_res = await self._execute_idempotent_action(
                    pr_run_id=pr_run_id,
                    mode=mode,
                    risk_level=risk_level,
                    decision=decision.decision,
                    action_key=label_key,
                    action_type="add_labels",
                    fn=lambda: self._add_labels_dict(
                        repo_full_name, pr_number, decision.recommended_labels
                    ),
                )
                applied_labels = list(lbl_res.get("labels", decision.recommended_labels))

        return comment_id, review_action_id, applied_labels, action_audit

    async def _post_comment_dict(
        self, repo_full_name: str, pr_number: int, body: str
    ) -> dict[str, Any]:
        c = await self._git_provider.post_comment(repo_full_name, pr_number, body)
        return {"remote_id": c.id, "url": c.url}

    async def _approve_pr_dict(
        self, repo_full_name: str, pr_number: int, body: str
    ) -> dict[str, Any]:
        r = await self._git_provider.approve_pr(repo_full_name, pr_number, body)
        return {"remote_id": r.id, "state": r.state, "url": r.url}

    async def _request_changes_dict(
        self, repo_full_name: str, pr_number: int, body: str
    ) -> dict[str, Any]:
        r = await self._git_provider.request_changes(repo_full_name, pr_number, body)
        return {"remote_id": r.id, "state": r.state, "url": r.url}

    async def _add_labels_dict(
        self, repo_full_name: str, pr_number: int, labels: list[str]
    ) -> dict[str, Any]:
        applied = await self._git_provider.add_labels(repo_full_name, pr_number, labels)
        return {"labels": applied}

    def _load_persisted_decision_for_recovery(
        self, pr_run_id: str
    ) -> tuple[ApprovalDecision, str] | None:
        """If a FAILED run already completed DECIDING, recover the decision & markdown."""
        with self._session_factory() as session:
            audits = session.scalars(
                select(AuditLog)
                .where(
                    AuditLog.pr_run_id == pr_run_id,
                    AuditLog.action == "decision_made",
                )
                .order_by(AuditLog.created_at.desc())
            ).all()
            if not audits or not audits[0].details:
                return None
            details = audits[0].details
            decision = ApprovalDecision.model_validate(details["decision_payload"])
            summary_md = str(details.get("summary_markdown") or decision.summary)
            return decision, summary_md

    def _load_persisted_steward_escalation_for_recovery(
        self, pr_run_id: str
    ) -> tuple[str, str | None] | None:
        """If a FAILED run halted during Steward escalation dispatch, recover its markdown."""
        with self._session_factory() as session:
            audits = session.scalars(
                select(AuditLog)
                .where(
                    AuditLog.pr_run_id == pr_run_id,
                    AuditLog.action == "steward_escalated",
                )
                .order_by(AuditLog.created_at.desc())
            ).all()
            if not audits or not audits[0].details:
                return None
            details = audits[0].details
            esc_md = details.get("escalation_markdown")
            if not isinstance(esc_md, str) or not esc_md.strip():
                return None
            reason = details.get("escalation_reason")
            return esc_md, (str(reason) if reason is not None else None)

    async def execute(self, pr_run_id: str) -> StateMachineResult:
        """Execute (or recover) the full governance state machine under a per-run execution lock."""
        lock = self._lock_for(pr_run_id)
        self._run_lock_waiters[pr_run_id] = self._run_lock_waiters.get(pr_run_id, 0) + 1
        try:
            async with lock:
                return await self._execute_locked(pr_run_id)
        finally:
            remaining = self._run_lock_waiters.get(pr_run_id, 1) - 1
            if remaining <= 0:
                self._run_lock_waiters.pop(pr_run_id, None)
                self._run_locks.pop(pr_run_id, None)
            else:
                self._run_lock_waiters[pr_run_id] = remaining

    async def _execute_locked(self, pr_run_id: str) -> StateMachineResult:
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

            was_failed = run.status == PRRunStatus.FAILED.value
            repo_full_name = run.repo_full_name
            pr_number = run.pr_number
            head_sha = run.head_sha
            trusted_policy_ref = run.base_sha or run.base_branch
            pr_title = run.title
            persisted_mode = run.mode
            persisted_risk = run.risk_level or "HIGH"
            persisted_used_tokens = run.total_prompt_tokens + run.total_completion_tokens

        # Recovery-oriented retry: if FAILED occurred after DECIDING or Steward escalation,
        # resume only pending external actions without re-running LLM stages.
        if was_failed:
            recovered = self._load_persisted_decision_for_recovery(pr_run_id)
            if recovered is not None:
                decision, summary_md = recovered
                logger.info(
                    "state_machine_recovering_from_failed_decision",
                    decision=decision.decision,
                    mode=persisted_mode,
                )
                try:
                    comment_id, review_action_id, applied_labels, action_audit = (
                        await self._dispatch_decision_actions(
                            pr_run_id=pr_run_id,
                            repo_full_name=repo_full_name,
                            pr_number=pr_number,
                            mode=persisted_mode,
                            risk_level=persisted_risk,
                            decision=decision,
                            summary_markdown=summary_md,
                        )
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
                                mode=persisted_mode,
                                risk_level=persisted_risk,
                                decision=decision.decision,
                                details={
                                    "recovered_from_failed": True,
                                    "comment_id": comment_id,
                                    "review_action_id": review_action_id,
                                    "applied_labels": applied_labels,
                                    "final_status": final_status.value,
                                },
                            )
                        )
                        session.commit()
                    return StateMachineResult(
                        pr_run_id=pr_run_id,
                        status=final_status,
                        mode=persisted_mode,
                        recovered_from_failed=True,
                        decision=decision,
                        comment_id=comment_id,
                        review_action_id=review_action_id,
                        applied_labels=applied_labels,
                    )
                except ExternalActionNeedsReconciliationError:
                    with self._session_factory() as session:
                        run = session.get(PRRun, pr_run_id)
                        if run is not None:
                            run.status = PRRunStatus.ESCALATE_TO_HUMAN.value
                            run.decision = PRRunStatus.ESCALATE_TO_HUMAN.value
                            session.commit()
                    return StateMachineResult(
                        pr_run_id=pr_run_id,
                        status=PRRunStatus.ESCALATE_TO_HUMAN,
                        mode=persisted_mode,
                        recovered_from_failed=True,
                    )
                except Exception as exc:
                    self._mark_failed(pr_run_id, str(exc))
                    raise

            recovered_steward = self._load_persisted_steward_escalation_for_recovery(pr_run_id)
            if recovered_steward is not None:
                esc_md, esc_reason = recovered_steward
                logger.info(
                    "state_machine_recovering_from_failed_steward_escalation",
                    reason=esc_reason,
                    mode=persisted_mode,
                )
                try:
                    esc_comment_id, esc_labels = await self._dispatch_steward_escalation_actions(
                        pr_run_id=pr_run_id,
                        repo_full_name=repo_full_name,
                        pr_number=pr_number,
                        mode=persisted_mode,
                        risk_level=persisted_risk,
                        escalation_markdown=esc_md,
                    )
                    with self._session_factory() as session:
                        run = session.get(PRRun, pr_run_id)
                        assert run is not None
                        run.status = PRRunStatus.ESCALATE_TO_HUMAN.value
                        run.decision = PRRunStatus.ESCALATE_TO_HUMAN.value
                        session.add(
                            AuditLog(
                                pr_run_id=pr_run_id,
                                actor="steward",
                                action="steward_escalated_terminal",
                                mode=persisted_mode,
                                risk_level=persisted_risk,
                                decision=PRRunStatus.ESCALATE_TO_HUMAN.value,
                                details={
                                    "recovered_from_failed": True,
                                    "escalation_reason": esc_reason,
                                    "comment_id": esc_comment_id,
                                    "applied_labels": esc_labels,
                                },
                            )
                        )
                        session.commit()
                    return StateMachineResult(
                        pr_run_id=pr_run_id,
                        status=PRRunStatus.ESCALATE_TO_HUMAN,
                        mode=persisted_mode,
                        recovered_from_failed=True,
                        comment_id=esc_comment_id,
                        applied_labels=esc_labels,
                    )
                except ExternalActionNeedsReconciliationError:
                    with self._session_factory() as session:
                        run = session.get(PRRun, pr_run_id)
                        if run is not None:
                            run.status = PRRunStatus.ESCALATE_TO_HUMAN.value
                            run.decision = PRRunStatus.ESCALATE_TO_HUMAN.value
                            session.commit()
                    return StateMachineResult(
                        pr_run_id=pr_run_id,
                        status=PRRunStatus.ESCALATE_TO_HUMAN,
                        mode=persisted_mode,
                        recovered_from_failed=True,
                    )
                except Exception as exc:
                    self._mark_failed(pr_run_id, str(exc))
                    raise

        with self._session_factory() as session:
            run = session.get(PRRun, pr_run_id)
            assert run is not None
            run.status = PRRunStatus.POLICY_EVAL.value
            session.commit()

        used_tokens = persisted_used_tokens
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
            effective_diff = diff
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
                ws_maybe = self._workspace_factory(repo_full_name, pr_number, head_sha)
                workspace = (
                    await ws_maybe if inspect.isawaitable(ws_maybe) else ws_maybe
                )
                try:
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
                finally:
                    cleanup_fn = getattr(workspace, "cleanup", None)
                    if callable(cleanup_fn):
                        cleanup_fn()

                used_tokens += (
                    steward_outcome.total_prompt_tokens + steward_outcome.total_completion_tokens
                )

                esc_md_persisted: str | None = None
                total_tokens_after_steward, total_cost_after_steward, esc_md_persisted = (
                    self._persist_steward_results(
                        pr_run_id=pr_run_id,
                        mode=policy.mode,
                        risk_level=policy_result.final_risk.value,
                        steward_outcome=steward_outcome,
                        sandbox_events=sandbox_events,
                    )
                )

                # Immediate termination on Steward escalation: DO NOT enter DECIDING / ApproverAgent
                if steward_outcome.status == "ESCALATE_TO_HUMAN":
                    esc_md = esc_md_persisted or _render_steward_escalation_markdown(
                        pr_run_id=pr_run_id,
                        mode=policy.mode,
                        risk_level=policy_result.final_risk.value,
                        steward_outcome=steward_outcome,
                        total_tokens=total_tokens_after_steward,
                        total_cost_usd=total_cost_after_steward,
                    )
                    esc_comment_id, esc_labels = await self._dispatch_steward_escalation_actions(
                        pr_run_id=pr_run_id,
                        repo_full_name=repo_full_name,
                        pr_number=pr_number,
                        mode=policy.mode,
                        risk_level=policy_result.final_risk.value,
                        escalation_markdown=esc_md,
                    )

                    with self._session_factory() as session:
                        run = session.get(PRRun, pr_run_id)
                        assert run is not None
                        run.status = PRRunStatus.ESCALATE_TO_HUMAN.value
                        run.decision = PRRunStatus.ESCALATE_TO_HUMAN.value
                        session.add(
                            AuditLog(
                                pr_run_id=pr_run_id,
                                actor="steward",
                                action="steward_escalated_terminal",
                                mode=policy.mode,
                                risk_level=policy_result.final_risk.value,
                                decision=PRRunStatus.ESCALATE_TO_HUMAN.value,
                                details={
                                    "escalation_reason": steward_outcome.escalation_reason,
                                    "comment_id": esc_comment_id,
                                    "applied_labels": esc_labels,
                                },
                            )
                        )
                        session.commit()

                    logger.warning(
                        "state_machine_terminated_by_steward_escalation",
                        reason=steward_outcome.escalation_reason,
                    )
                    return StateMachineResult(
                        pr_run_id=pr_run_id,
                        status=PRRunStatus.ESCALATE_TO_HUMAN,
                        mode=policy.mode,
                        policy_result=policy_result,
                        ci_status=ci_status,
                        review_report=review_report,
                        steward_outcome=steward_outcome,
                        comment_id=esc_comment_id,
                        applied_labels=esc_labels,
                    )

                # If Steward produced a verified patch, re-review updated diff before DECIDING
                if steward_outcome.status == "FIXED" and steward_outcome.exported_patch:
                    combined_diff_text = (
                        f"{diff.raw_diff}\n\n# Steward verified patch:\n{steward_outcome.exported_patch}"
                        if diff.raw_diff.strip()
                        else steward_outcome.exported_patch
                    )
                    updated_diff = PRDiff(
                        repo_full_name=diff.repo_full_name,
                        pr_number=diff.pr_number,
                        head_sha=diff.head_sha,
                        raw_diff=combined_diff_text,
                        files=diff.files,
                        total_additions=diff.total_additions,
                        total_deletions=diff.total_deletions,
                    )
                    effective_diff = updated_diff
                    review_report, used_tokens = await self._run_reviewer_stage(
                        pr_run_id=pr_run_id,
                        diff=effective_diff,
                        policy=policy,
                        policy_result=policy_result,
                        pr_title=pr_title,
                        used_tokens=used_tokens,
                    )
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
                diff=effective_diff,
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
                session.add(
                    AuditLog(
                        pr_run_id=pr_run_id,
                        actor="approver",
                        action="decision_made",
                        mode=policy.mode,
                        risk_level=policy_result.final_risk.value,
                        decision=decision.decision,
                        details={
                            "decision_payload": decision.model_dump(),
                            "summary_markdown": summary_markdown,
                        },
                    )
                )
                session.commit()

            # 5. APPLY ACTION (idempotent observe vs enforce) & FINALIZE STATUS
            comment_id, review_action_id, applied_labels, action_audit = (
                await self._dispatch_decision_actions(
                    pr_run_id=pr_run_id,
                    repo_full_name=repo_full_name,
                    pr_number=pr_number,
                    mode=policy.mode,
                    risk_level=policy_result.final_risk.value,
                    decision=decision,
                    summary_markdown=summary_markdown,
                )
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

        except ExternalActionNeedsReconciliationError as exc:
            logger.warning("state_machine_action_needs_manual_reconciliation", error=str(exc))
            with self._session_factory() as session:
                run = session.get(PRRun, pr_run_id)
                if run is not None:
                    run.status = PRRunStatus.ESCALATE_TO_HUMAN.value
                    run.decision = PRRunStatus.ESCALATE_TO_HUMAN.value
                    session.commit()
                    mode_val = run.mode
                else:
                    mode_val = "observe"
            return StateMachineResult(
                pr_run_id=pr_run_id,
                status=PRRunStatus.ESCALATE_TO_HUMAN,
                mode=mode_val,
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
            self._mark_failed(pr_run_id, str(exc))
            raise

    def _mark_failed(self, pr_run_id: str, error_text: str) -> None:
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
                        details={"error": error_text},
                    )
                )
                session.commit()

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

    async def _dispatch_steward_escalation_actions(
        self,
        *,
        pr_run_id: str,
        repo_full_name: str,
        pr_number: int,
        mode: str,
        risk_level: str,
        escalation_markdown: str,
    ) -> tuple[str | None, list[str]]:
        esc_key = f"{pr_run_id}:steward_escalation_comment"
        esc_marker = f"<!-- mergegate:idempotency-key:{esc_key} -->"
        esc_res = await self._execute_idempotent_action(
            pr_run_id=pr_run_id,
            mode=mode,
            risk_level=risk_level,
            decision="ESCALATE_TO_HUMAN",
            action_key=esc_key,
            action_type="post_comment",
            fn=lambda: self._post_comment_dict(
                repo_full_name,
                pr_number,
                f"{escalation_markdown}\n{esc_marker}",
            ),
            reconcile_fn=lambda: self._find_comment_dict(repo_full_name, pr_number, esc_marker),
        )
        esc_labels: list[str] = []
        if mode == "enforce":
            desired = [
                "mergegate:needs-human-review",
                f"risk:{risk_level.lower()}",
            ]
            lbl_key = f"{pr_run_id}:labels:{','.join(sorted(desired))}"
            lbl_res = await self._execute_idempotent_action(
                pr_run_id=pr_run_id,
                mode=mode,
                risk_level=risk_level,
                decision="ESCALATE_TO_HUMAN",
                action_key=lbl_key,
                action_type="add_labels",
                fn=lambda: self._add_labels_dict(repo_full_name, pr_number, desired),
            )
            esc_labels = list(lbl_res.get("labels", desired))
        return str(esc_res.get("remote_id", "")) or None, esc_labels

    def _persist_steward_results(
        self,
        *,
        pr_run_id: str,
        mode: str,
        risk_level: str,
        steward_outcome: StewardOutcome,
        sandbox_events: list[tuple[str, dict[str, Any]]],
    ) -> tuple[int, float, str | None]:
        with self._session_factory() as session:
            run = session.get(PRRun, pr_run_id)
            assert run is not None
            run.steward_retries = steward_outcome.attempts_used
            run.total_prompt_tokens += steward_outcome.total_prompt_tokens
            run.total_completion_tokens += steward_outcome.total_completion_tokens
            run.total_cost_usd = round(run.total_cost_usd + steward_outcome.total_cost_usd, 8)
            total_tokens_all = run.total_prompt_tokens + run.total_completion_tokens
            total_cost_all = run.total_cost_usd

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

            esc_md: str | None = None
            if steward_outcome.status == "ESCALATE_TO_HUMAN":
                esc_md = _render_steward_escalation_markdown(
                    pr_run_id=pr_run_id,
                    mode=mode,
                    risk_level=risk_level,
                    steward_outcome=steward_outcome,
                    total_tokens=total_tokens_all,
                    total_cost_usd=total_cost_all,
                )

            steward_details: dict[str, Any] = {
                "attempts_used": steward_outcome.attempts_used,
                "status": steward_outcome.status,
                "escalation_reason": steward_outcome.escalation_reason,
                "summary": steward_outcome.summary,
            }
            if esc_md is not None:
                steward_details["escalation_markdown"] = esc_md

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
                    details=steward_details,
                )
            )
            session.commit()
            return total_tokens_all, total_cost_all, esc_md
