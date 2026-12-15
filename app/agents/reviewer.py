from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from app.agents.base import AgentResult, BaseAgent
from app.core.llm_router import LLMMessage, ModelTier
from app.db.models import RiskLevel
from app.policy.engine import PolicyEvaluationResult, ReviewDepth
from app.providers.base import PRDiff

ReviewSeverity = Literal["info", "low", "medium", "high", "critical"]

BLOCKING_SEVERITIES: frozenset[str] = frozenset({"high", "critical"})

RISK_TO_MODEL_TIER: dict[RiskLevel, ModelTier] = {
    RiskLevel.LOW: ModelTier.FAST,
    RiskLevel.MEDIUM: ModelTier.BALANCED,
    RiskLevel.HIGH: ModelTier.REASONING,
}


class ReviewIssue(BaseModel):
    """Single actionable review finding emitted by ReviewerAgent."""

    severity: ReviewSeverity
    file: str
    line: int | None = Field(default=None, ge=1)
    category: str
    message: str = ""
    suggestion: str
    auto_fixable: bool = False


class _ReviewerLLMOutput(BaseModel):
    """Internal LLM JSON schema parsed before attaching policy risk & depth metadata."""

    summary: str
    issues: list[ReviewIssue] = Field(default_factory=list)


class ReviewReport(BaseModel):
    """Structured code review report produced by the read-only ReviewerAgent."""

    summary: str
    risk_level: RiskLevel
    review_depth: ReviewDepth
    issues: list[ReviewIssue] = Field(default_factory=list)

    @property
    def blocking_issues(self) -> list[ReviewIssue]:
        return [issue for issue in self.issues if issue.severity in BLOCKING_SEVERITIES]

    @property
    def blocking_issues_count(self) -> int:
        return len(self.blocking_issues)

    @property
    def has_auto_fixable_issues(self) -> bool:
        return any(issue.auto_fixable for issue in self.issues)


class ReviewerAgent(BaseAgent):
    """Read-only code review agent with risk-tiered depth and model routing."""

    agent_name: str = "reviewer"

    @staticmethod
    def select_tier(risk_level: RiskLevel) -> ModelTier:
        return RISK_TO_MODEL_TIER[risk_level]

    async def review(
        self,
        *,
        diff: PRDiff,
        policy_result: PolicyEvaluationResult,
        pr_title: str = "",
        pr_run_id: str | None = None,
        used_tokens: int = 0,
        token_budget: int | None = None,
    ) -> AgentResult[ReviewReport]:
        """Run structured read-only code review tailored to the evaluated risk tier."""
        tier = self.select_tier(policy_result.final_risk)
        messages = self._build_messages(diff=diff, policy_result=policy_result, pr_title=pr_title)

        raw_result = await self._invoke_structured(
            tier=tier,
            messages=messages,
            response_model=_ReviewerLLMOutput,
            pr_run_id=pr_run_id,
            used_tokens=used_tokens,
            token_budget=token_budget,
        )

        report = ReviewReport(
            summary=raw_result.output.summary,
            risk_level=policy_result.final_risk,
            review_depth=policy_result.review_depth,
            issues=raw_result.output.issues,
        )
        return AgentResult(
            agent_name=self.agent_name,
            output=report,
            llm_response=raw_result.llm_response,
        )

    @staticmethod
    def _build_messages(
        *,
        diff: PRDiff,
        policy_result: PolicyEvaluationResult,
        pr_title: str,
    ) -> list[LLMMessage]:
        depth_instructions: dict[ReviewDepth, str] = {
            "quick": (
                "Perform a Quick review: check for obvious syntax issues, broken links/formatting, "
                "or unintended side effects. Keep feedback concise."
            ),
            "standard": (
                "Perform a Standard review: check logic correctness, edge cases, error handling, "
                "test coverage, type safety, and lint/style problems."
            ),
            "deep": (
                "Perform a Deep security & architecture review: rigorously inspect business logic "
                "(payment/order/billing/state transitions), auth/permissions, SQL/migration safety, "
                "concurrency/race conditions, and backward compatibility."
            ),
        }

        files_summary = "\n".join(
            f"- {f.filename} ({f.status}, +{f.additions}/-{f.deletions})" for f in diff.files
        )
        reasons_text = "\n".join(f"- {r}" for r in policy_result.reasons) or "- None"
        truncated_diff = diff.raw_diff[:12000]

        system_prompt = (
            "You are MergeGate's read-only Reviewer Agent. You must never approve or merge PRs; "
            "only report concrete, evidence-backed code review findings.\n"
            f"Review Mode: {policy_result.review_depth.upper()} "
            f"(Risk Level: {policy_result.final_risk.value}).\n"
            f"{depth_instructions[policy_result.review_depth]}\n\n"
            "Return ONLY a JSON object with this exact schema:\n"
            '{"summary": "<overall review summary>", '
            '"issues": [{'
            '"severity": "info" | "low" | "medium" | "high" | "critical", '
            '"file": "<repo-relative path>", '
            '"line": <integer line number or null>, '
            '"category": "<bug|security|performance|maintainability|style|test>", '
            '"message": "<what is wrong>", '
            '"suggestion": "<how to fix>", '
            '"auto_fixable": true | false'
            "}]}"
        )

        user_prompt = (
            f"PR: {diff.repo_full_name}#{diff.pr_number} (SHA: {diff.head_sha})\n"
            f"Title: {pr_title or '(untitled)'}\n"
            f"Risk Evaluation Reasons:\n{reasons_text}\n\n"
            f"Changed Files ({policy_result.changed_files_count}):\n{files_summary or '(none)'}\n\n"
            f"Unified Diff:\n```diff\n{truncated_diff}\n```"
        )
        return [
            LLMMessage(role="system", content=system_prompt),
            LLMMessage(role="user", content=user_prompt),
        ]


def render_review_markdown(
    *,
    policy_result: PolicyEvaluationResult,
    review_report: ReviewReport,
    pr_run_id: str,
    mode: str,
    model_name: str,
    total_tokens: int,
    total_cost_usd: float = 0.0,
) -> str:
    """Render a structured Markdown review comment suitable for GitHub/GitLab PRs."""
    risk_badge = {
        RiskLevel.LOW: "LOW",
        RiskLevel.MEDIUM: "MEDIUM",
        RiskLevel.HIGH: "HIGH",
    }[policy_result.final_risk]

    lines: list[str] = [
        "## MergeGate AI Code Review",
        "",
        f"- **Mode:** `{mode}`"
        + (" *(observe-only: no merge block or auto-approval applied)*" if mode == "observe" else ""),
        f"- **Risk Level:** `{risk_badge}` (Deterministic: `{policy_result.deterministic_risk.value}`"
        + (
            f", Semantic: `{policy_result.semantic_risk.value}`"
            if policy_result.semantic_risk is not None
            else ""
        )
        + ")",
        f"- **Review Depth:** `{review_report.review_depth}`",
        f"- **Blocking Issues:** `{review_report.blocking_issues_count}` / Total: `{len(review_report.issues)}`",
        "",
        "### Risk Assessment",
    ]

    for reason in policy_result.reasons:
        lines.append(f"- {reason}")

    lines.extend(
        [
            "",
            "### Review Summary",
            review_report.summary,
            "",
            "### Findings",
        ]
    )

    if not review_report.issues:
        lines.append("No issues detected.")
    else:
        lines.extend(
            [
                "| Severity | Location | Category | Issue & Suggestion | Auto-Fixable |",
                "| :--- | :--- | :--- | :--- | :---: |",
            ]
        )
        for issue in review_report.issues:
            location = f"`{issue.file}:{issue.line}`" if issue.line else f"`{issue.file}`"
            detail = (
                f"{issue.message} **Suggestion:** {issue.suggestion}"
                if issue.message
                else issue.suggestion
            ).replace("\n", " ")
            fixable = "Yes" if issue.auto_fixable else "No"
            lines.append(
                f"| `{issue.severity}` | {location} | `{issue.category}` | {detail} | {fixable} |"
            )

    lines.extend(
        [
            "",
            "---",
            (
                f"*Run ID: `{pr_run_id}` | Model: `{model_name}` | "
                f"Tokens: `{total_tokens}` | Est. Cost: `${total_cost_usd:.6f}`*"
            ),
        ]
    )
    return "\n".join(lines)
