from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, Field

from app.core.llm_router import LLMMessage, LLMRouter, LLMUsage, ModelTier
from app.db.models import RiskLevel
from app.logging import get_logger
from app.policy.schema import PRPolicy
from app.providers.base import PRDiff

ReviewDepth = Literal["quick", "standard", "deep"]
ImpactScope = Literal["isolated", "module", "cross_module", "system_critical"]

RISK_RANK: dict[RiskLevel, int] = {
    RiskLevel.LOW: 0,
    RiskLevel.MEDIUM: 1,
    RiskLevel.HIGH: 2,
}

RISK_TO_REVIEW_DEPTH: dict[RiskLevel, ReviewDepth] = {
    RiskLevel.LOW: "quick",
    RiskLevel.MEDIUM: "standard",
    RiskLevel.HIGH: "deep",
}

# Server-enforced immutable high-risk paths that repo policies cannot weaken.
IMMUTABLE_HIGH_RISK_PATHS: tuple[str, ...] = (".pr-policy.yaml",)


class SemanticRiskAssessment(BaseModel):
    """Structured output returned by the lightweight semantic risk classifier."""

    risk_level: RiskLevel
    impact_scope: ImpactScope = "module"
    reason: str
    signals: list[str] = Field(default_factory=list)


class PolicyEvaluationResult(BaseModel):
    """Full risk grading decision combining deterministic rules and semantic classification."""

    final_risk: RiskLevel
    deterministic_risk: RiskLevel
    semantic_risk: RiskLevel | None = None
    escalated_by_semantic: bool = False
    downgrade_blocked: bool = False
    review_depth: ReviewDepth
    matched_high_risk_paths: list[str] = Field(default_factory=list)
    matched_low_risk_paths: list[str] = Field(default_factory=list)
    matched_keywords: list[str] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)
    changed_files_count: int = 0
    changed_lines_count: int = 0
    semantic_assessment: SemanticRiskAssessment | None = None
    llm_usage: LLMUsage | None = None
    llm_model: str | None = None


def _normalize_posix_path(path: str) -> str:
    normalized = path.replace("\\", "/").strip()
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized.lstrip("/")


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Compile a POSIX-style glob pattern (supporting **, *, ?) to an anchored regex."""
    norm = _normalize_posix_path(pattern)
    regex_parts: list[str] = ["^"]
    idx = 0
    length = len(norm)

    while idx < length:
        if norm.startswith("/**/", idx):
            regex_parts.append("(?:/|/.+/)")
            idx += 4
        elif norm.startswith("**/", idx):
            regex_parts.append("(?:.+/)?")
            idx += 3
        elif norm.startswith("/**", idx):
            regex_parts.append("/.*")
            idx += 3
        elif norm.startswith("**", idx):
            regex_parts.append(".*")
            idx += 2
        elif norm[idx] == "*":
            regex_parts.append("[^/]*")
            idx += 1
        elif norm[idx] == "?":
            regex_parts.append("[^/]")
            idx += 1
        else:
            regex_parts.append(re.escape(norm[idx]))
            idx += 1

    regex_parts.append("$")
    return re.compile("".join(regex_parts))


def match_glob_pattern(file_path: str, pattern: str) -> bool:
    """Return True if a repository-relative file path matches a POSIX glob pattern."""
    norm_path = _normalize_posix_path(file_path)
    return _glob_to_regex(pattern).match(norm_path) is not None


def apply_escalation_only(
    deterministic_risk: RiskLevel,
    semantic_risk: RiskLevel | None,
) -> tuple[RiskLevel, bool, bool]:
    """Enforce the Escalation-Only invariant: semantic analysis may escalate, never downgrade.

    Returns:
        (final_risk, escalated_by_semantic, downgrade_blocked)
    """
    if semantic_risk is None:
        return deterministic_risk, False, False

    det_rank = RISK_RANK[deterministic_risk]
    sem_rank = RISK_RANK[semantic_risk]

    if sem_rank > det_rank:
        return semantic_risk, True, False
    if sem_rank < det_rank:
        return deterministic_risk, False, True
    return deterministic_risk, False, False


def _extract_changed_code_lines(diff: PRDiff) -> str:
    """Collect added/removed diff lines (excluding +++ / --- headers) for keyword scanning."""
    chunks: list[str] = []
    source_text = diff.raw_diff
    if not source_text and diff.files:
        source_text = "\n".join(f.patch or "" for f in diff.files)

    for line in source_text.splitlines():
        if line.startswith(("+++", "---", "diff --git", "@@")):
            continue
        if line.startswith(("+", "-")):
            chunks.append(line[1:])
    return "\n".join(chunks)


def _find_matching_keywords(text: str, keywords: list[str]) -> list[str]:
    lowered = text.lower()
    matched: list[str] = []
    for kw in keywords:
        cleaned = kw.strip()
        if cleaned and cleaned.lower() in lowered:
            matched.append(cleaned)
    return matched


class PolicyEngine:
    """Two-stage risk classification engine (Deterministic Rules + Escalation-Only Semantic LLM)."""

    def __init__(self, llm_router: LLMRouter | None = None) -> None:
        self._llm_router = llm_router

    def evaluate_deterministic(
        self,
        diff: PRDiff,
        policy: PRPolicy,
        *,
        pr_title: str = "",
    ) -> PolicyEvaluationResult:
        """Evaluate PR risk using purely deterministic path, keyword, and size rules."""
        filenames = [f.filename for f in diff.files]
        changed_files_count = len(filenames)
        changed_lines_count = diff.total_changed_lines

        matched_high_paths: list[str] = []
        matched_low_paths: list[str] = []

        effective_high_risk_paths = list(
            dict.fromkeys([*IMMUTABLE_HIGH_RISK_PATHS, *policy.risk_rules.high_risk_paths])
        )
        for changed_file in diff.files:
            candidate_paths = [changed_file.filename]
            if (
                changed_file.previous_filename
                and changed_file.previous_filename != changed_file.filename
            ):
                candidate_paths.append(changed_file.previous_filename)

            for candidate in candidate_paths:
                if (
                    any(match_glob_pattern(candidate, pat) for pat in effective_high_risk_paths)
                    and candidate not in matched_high_paths
                ):
                    matched_high_paths.append(candidate)

            if all(
                any(match_glob_pattern(candidate, pat) for pat in policy.risk_rules.low_risk_paths)
                for candidate in candidate_paths
            ):
                matched_low_paths.append(changed_file.filename)

        changed_text = _extract_changed_code_lines(diff)
        searchable = f"{pr_title}\n{changed_text}" if pr_title else changed_text
        matched_keywords = _find_matching_keywords(searchable, policy.risk_rules.high_risk_keywords)

        reasons: list[str] = []
        high_triggered = False

        if matched_high_paths:
            high_triggered = True
            reasons.append(f"Matched high-risk paths: {', '.join(matched_high_paths)}")

        if matched_keywords:
            high_triggered = True
            reasons.append(f"Matched high-risk keywords: {', '.join(matched_keywords)}")

        if changed_lines_count > policy.limits.medium_risk_max_lines:
            high_triggered = True
            reasons.append(
                f"Changed lines ({changed_lines_count}) exceed medium_risk_max_lines "
                f"({policy.limits.medium_risk_max_lines})"
            )

        if changed_files_count > policy.limits.medium_risk_max_files:
            high_triggered = True
            reasons.append(
                f"Changed files ({changed_files_count}) exceed medium_risk_max_files "
                f"({policy.limits.medium_risk_max_files})"
            )

        if high_triggered:
            det_risk = RiskLevel.HIGH
        elif changed_files_count == 0:
            det_risk = RiskLevel.LOW
            reasons.append("Empty diff classified as LOW risk")
        elif (
            len(matched_low_paths) == changed_files_count
            and changed_lines_count <= policy.limits.auto_approve_max_lines
        ):
            det_risk = RiskLevel.LOW
            reasons.append(
                f"All {changed_files_count} changed file(s) match low-risk paths within "
                f"{policy.limits.auto_approve_max_lines} changed lines"
            )
        else:
            det_risk = RiskLevel.MEDIUM
            reasons.append(
                f"Standard module change ({changed_files_count} file(s), "
                f"{changed_lines_count} changed line(s)) with no high-risk rule matches"
            )

        return PolicyEvaluationResult(
            final_risk=det_risk,
            deterministic_risk=det_risk,
            review_depth=RISK_TO_REVIEW_DEPTH[det_risk],
            matched_high_risk_paths=matched_high_paths,
            matched_low_risk_paths=matched_low_paths,
            matched_keywords=matched_keywords,
            reasons=reasons,
            changed_files_count=changed_files_count,
            changed_lines_count=changed_lines_count,
        )

    async def evaluate(
        self,
        diff: PRDiff,
        policy: PRPolicy,
        *,
        pr_title: str = "",
        pr_run_id: str | None = None,
        use_semantic_classifier: bool = True,
        force_semantic_on_high: bool = False,
        used_tokens: int = 0,
    ) -> PolicyEvaluationResult:
        """Run deterministic rules first, then optional semantic classification with escalation-only."""
        logger = get_logger("mergegate.policy_engine", pr_run_id=pr_run_id)
        base_result = self.evaluate_deterministic(diff, policy, pr_title=pr_title)

        should_run_semantic = (
            use_semantic_classifier
            and self._llm_router is not None
            and (base_result.deterministic_risk != RiskLevel.HIGH or force_semantic_on_high)
        )

        if not should_run_semantic:
            logger.info(
                "policy_evaluated_deterministic_only",
                final_risk=base_result.final_risk.value,
                review_depth=base_result.review_depth,
                reasons=base_result.reasons,
            )
            return base_result

        assert self._llm_router is not None
        messages = self._build_semantic_messages(diff, base_result, pr_title=pr_title)
        semantic_assessment, llm_resp = await self._llm_router.complete_structured(
            tier=ModelTier.FAST,
            messages=messages,
            response_model=SemanticRiskAssessment,
            pr_run_id=pr_run_id,
            used_tokens=used_tokens,
            token_budget=policy.limits.max_tokens_per_pr,
        )

        final_risk, escalated, downgrade_blocked = apply_escalation_only(
            base_result.deterministic_risk,
            semantic_assessment.risk_level,
        )

        reasons = list(base_result.reasons)
        if escalated:
            reasons.append(
                f"Semantic classifier escalated risk from {base_result.deterministic_risk.value} "
                f"to {final_risk.value} ({semantic_assessment.impact_scope}): "
                f"{semantic_assessment.reason}"
            )
        elif downgrade_blocked:
            reasons.append(
                f"Semantic classifier suggested {semantic_assessment.risk_level.value}, "
                f"but downgrade below deterministic {base_result.deterministic_risk.value} "
                f"was blocked (Escalation-Only)"
            )
        else:
            reasons.append(
                f"Semantic classifier confirmed {final_risk.value} "
                f"({semantic_assessment.impact_scope}): {semantic_assessment.reason}"
            )

        result = base_result.model_copy(
            update={
                "final_risk": final_risk,
                "semantic_risk": semantic_assessment.risk_level,
                "escalated_by_semantic": escalated,
                "downgrade_blocked": downgrade_blocked,
                "review_depth": RISK_TO_REVIEW_DEPTH[final_risk],
                "reasons": reasons,
                "semantic_assessment": semantic_assessment,
                "llm_usage": llm_resp.usage,
                "llm_model": llm_resp.model,
            }
        )

        logger.info(
            "policy_evaluated",
            deterministic_risk=result.deterministic_risk.value,
            semantic_risk=result.semantic_risk.value if result.semantic_risk else None,
            final_risk=result.final_risk.value,
            escalated_by_semantic=result.escalated_by_semantic,
            downgrade_blocked=result.downgrade_blocked,
            review_depth=result.review_depth,
        )
        return result

    @staticmethod
    def _build_semantic_messages(
        diff: PRDiff,
        det_result: PolicyEvaluationResult,
        *,
        pr_title: str = "",
    ) -> list[LLMMessage]:
        files_summary = "\n".join(
            f"- {f.filename} ({f.status}, +{f.additions}/-{f.deletions})" for f in diff.files
        )
        truncated_diff = diff.raw_diff[:6000]
        system_prompt = (
            "You are MergeGate's Semantic Risk Classifier. Analyze the PR diff and determine "
            "whether the change introduces hidden high-risk impact such as payment/order/billing "
            "logic, auth/security changes, database schema changes, concurrency hazards, or "
            "breaking public API changes.\n"
            "Return ONLY a JSON object matching schema:\n"
            '{"risk_level": "LOW" | "MEDIUM" | "HIGH", '
            '"impact_scope": "isolated" | "module" | "cross_module" | "system_critical", '
            '"reason": "<concise explanation>", '
            '"signals": ["<signal1>", ...]}'
        )
        user_prompt = (
            f"PR Title: {pr_title or '(untitled)'}\n"
            f"Deterministic Risk Baseline: {det_result.deterministic_risk.value}\n"
            f"Changed Files ({det_result.changed_files_count}):\n{files_summary or '(none)'}\n\n"
            f"Unified Diff (truncated to 6000 chars):\n```diff\n{truncated_diff}\n```"
        )
        return [
            LLMMessage(role="system", content=system_prompt),
            LLMMessage(role="user", content=user_prompt),
        ]
