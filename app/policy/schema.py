from __future__ import annotations

from typing import Literal

import yaml
from pydantic import BaseModel, Field


class PolicyLimits(BaseModel):
    """Execution, budget, and size limits enforced per PR run."""

    max_steward_retries: int = Field(default=3, ge=0)
    max_tokens_per_pr: int = Field(default=150_000, gt=0)
    auto_approve_max_lines: int = Field(default=100, ge=0)
    medium_risk_max_lines: int = Field(default=400, ge=0)
    medium_risk_max_files: int = Field(default=10, ge=1)


class RiskRules(BaseModel):
    """Deterministic path and keyword rules for risk classification."""

    high_risk_paths: list[str] = Field(
        default_factory=lambda: [
            "auth/**",
            "payment/**",
            "order/**",
            "billing/**",
            "migrations/**",
            "**/security/**",
            ".github/workflows/**",
        ]
    )
    low_risk_paths: list[str] = Field(
        default_factory=lambda: [
            "docs/**",
            "*.md",
            "tests/**",
        ]
    )
    high_risk_keywords: list[str] = Field(
        default_factory=lambda: [
            "payment",
            "refund",
            "order_status",
            "balance",
            "DROP TABLE",
            "ALTER TABLE",
        ]
    )


class StewardPolicy(BaseModel):
    """Guardrails for the sandboxed PR Steward auto-fix agent."""

    enabled: bool = True
    allowed_fixes: list[str] = Field(default_factory=lambda: ["lint", "typecheck", "unit_test"])
    forbid_test_deletion: bool = True


class ApprovalPolicy(BaseModel):
    """Approval automation rules per risk tier."""

    auto_approve_low_risk: bool = True
    auto_approve_medium_risk: bool = True
    require_ci_pass_for_auto_approve: bool = True
    require_human_on_high_risk: bool = True


class PRPolicy(BaseModel):
    """Repository-level governance policy parsed from .pr-policy.yaml."""

    version: str = "1.0"
    mode: Literal["observe", "enforce"] = "observe"
    limits: PolicyLimits = Field(default_factory=PolicyLimits)
    risk_rules: RiskRules = Field(default_factory=RiskRules)
    steward: StewardPolicy = Field(default_factory=StewardPolicy)
    approvals: ApprovalPolicy = Field(default_factory=ApprovalPolicy)


def load_policy_yaml(raw_yaml: str | None) -> PRPolicy:
    """Parse and validate .pr-policy.yaml, falling back to safe defaults if missing/empty."""
    if raw_yaml is None or not raw_yaml.strip():
        return PRPolicy()

    try:
        parsed = yaml.safe_load(raw_yaml)
    except yaml.YAMLError as exc:
        raise ValueError(f"Invalid .pr-policy.yaml syntax: {exc}") from exc

    if parsed is None:
        return PRPolicy()
    if not isinstance(parsed, dict):
        raise TypeError("Invalid .pr-policy.yaml: root document must be a YAML mapping")

    return PRPolicy.model_validate(parsed)
