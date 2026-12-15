from __future__ import annotations

import uuid
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    JSON,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utc_now() -> datetime:
    """Return current UTC datetime."""
    return datetime.now(UTC)


def new_uuid() -> str:
    """Generate a UUID4 string."""
    return str(uuid.uuid4())


class PRRunStatus(StrEnum):
    """Lifecycle states of a PR run matching the MergeGate state machine."""

    RECEIVED = "RECEIVED"
    POLICY_EVAL = "POLICY_EVAL"
    REVIEWING = "REVIEWING"
    STEWARD_FIXING = "STEWARD_FIXING"
    ESCALATE_TO_HUMAN = "ESCALATE_TO_HUMAN"
    DECIDING = "DECIDING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


class RiskLevel(StrEnum):
    """Three-tier risk classification for pull requests."""

    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"


class Base(DeclarativeBase):
    """Base declarative class for all MergeGate ORM models."""


class PRRun(Base):
    """Represents a single governance run for a specific PR commit SHA."""

    __tablename__ = "pr_runs"
    __table_args__ = (
        UniqueConstraint(
            "provider",
            "repo_full_name",
            "pr_number",
            "head_sha",
            name="uq_pr_runs_provider_repo_pr_sha",
        ),
        Index("ix_pr_runs_repo_pr", "repo_full_name", "pr_number"),
        Index("ix_pr_runs_status", "status"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    repo_full_name: Mapped[str] = mapped_column(String(255), nullable=False)
    pr_number: Mapped[int] = mapped_column(Integer, nullable=False)
    head_sha: Mapped[str] = mapped_column(String(64), nullable=False)
    base_branch: Mapped[str] = mapped_column(String(255), nullable=False, default="main")
    base_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    head_branch: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    title: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    author: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    delivery_id: Mapped[str | None] = mapped_column(String(128), unique=True, nullable=True)

    mode: Mapped[str] = mapped_column(String(16), nullable=False, default="observe")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default=PRRunStatus.RECEIVED.value)
    risk_level: Mapped[str | None] = mapped_column(String(16), nullable=True)
    decision: Mapped[str | None] = mapped_column(String(32), nullable=True)

    total_prompt_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total_completion_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total_cost_usd: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    steward_retries: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now
    )

    traces: Mapped[list[AgentTrace]] = relationship(
        back_populates="pr_run",
        cascade="all, delete-orphan",
        order_by="AgentTrace.created_at",
    )
    audit_logs: Mapped[list[AuditLog]] = relationship(
        back_populates="pr_run",
        cascade="all, delete-orphan",
        order_by="AuditLog.created_at",
    )


class AgentTrace(Base):
    """Tracks every agent/LLM execution step, token usage, cost, and latency."""

    __tablename__ = "agent_traces"
    __table_args__ = (Index("ix_agent_traces_pr_run_id", "pr_run_id"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    pr_run_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("pr_runs.id", ondelete="CASCADE"), nullable=False
    )
    agent_name: Mapped[str] = mapped_column(String(64), nullable=False)
    stage: Mapped[str] = mapped_column(String(32), nullable=False)
    model_tier: Mapped[str | None] = mapped_column(String(32), nullable=True)
    model_name: Mapped[str | None] = mapped_column(String(128), nullable=True)

    prompt_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cost_usd: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    latency_ms: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)

    status: Mapped[str] = mapped_column(String(32), nullable=False, default="success")
    input_summary: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    output_payload: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)

    pr_run: Mapped[PRRun] = relationship(back_populates="traces")


class AuditLog(Base):
    """Immutable audit record of governance events, policy evaluations, and decisions."""

    __tablename__ = "audit_logs"
    __table_args__ = (Index("ix_audit_logs_pr_run_id", "pr_run_id"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    pr_run_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("pr_runs.id", ondelete="CASCADE"), nullable=False
    )
    actor: Mapped[str] = mapped_column(String(64), nullable=False)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    mode: Mapped[str] = mapped_column(String(16), nullable=False, default="observe")
    risk_level: Mapped[str | None] = mapped_column(String(16), nullable=True)
    decision: Mapped[str | None] = mapped_column(String(32), nullable=True)
    details: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)

    pr_run: Mapped[PRRun] = relationship(back_populates="audit_logs")


class ExternalAction(Base):
    """Cross-process atomic idempotency claim table for remote Git side effects."""

    __tablename__ = "external_actions"
    __table_args__ = (
        Index("ix_external_actions_pr_run_id", "pr_run_id"),
        Index("ix_external_actions_status", "status"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    action_key: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    pr_run_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("pr_runs.id", ondelete="CASCADE"), nullable=False
    )
    action_type: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="IN_PROGRESS")
    remote_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    result_payload: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    claimed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now
    )
