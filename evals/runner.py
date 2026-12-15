from __future__ import annotations

import argparse
import asyncio
import json
import time
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.agents.approver import ApprovalAction, ApproverAgent
from app.agents.reviewer import ReviewerAgent, ReviewIssue
from app.core.llm_router import LLMRouter, ModelTier, TokenBudgetExceededError
from app.db.models import RiskLevel
from app.policy.engine import PolicyEngine
from app.policy.schema import PRPolicy, load_policy_yaml
from app.providers.base import ChangedFile, CIStatus, PRDiff


class HistoricalPRCase(BaseModel):
    """Single historical PR benchmark record with human ground-truth labels."""

    id: str
    repo_full_name: str = "acme/repo"
    pr_number: int = 1
    title: str
    files: list[ChangedFile] = Field(default_factory=list)
    raw_diff: str = ""
    ci_state: Literal["pending", "success", "failure", "unknown"] = "success"
    expected_risk: RiskLevel
    expected_decision: ApprovalAction
    simulated_review_issues: list[ReviewIssue] = Field(default_factory=list)
    human_notes: str = ""

    def to_pr_diff(self) -> PRDiff:
        return PRDiff(
            repo_full_name=self.repo_full_name,
            pr_number=self.pr_number,
            head_sha=f"eval-{self.id}",
            raw_diff=self.raw_diff,
            files=self.files,
            total_additions=sum(f.additions for f in self.files),
            total_deletions=sum(f.deletions for f in self.files),
        )


class EvalCaseResult(BaseModel):
    """Evaluation result for one historical PR."""

    case_id: str
    title: str
    expected_risk: RiskLevel
    predicted_risk: RiskLevel
    risk_correct: bool
    expected_decision: ApprovalAction
    predicted_decision: ApprovalAction
    decision_correct: bool
    false_positive: bool
    missed_high_risk: bool
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cost_usd: float = 0.0
    latency_ms: float = 0.0


class EvalSummaryReport(BaseModel):
    """Aggregate offline backtest metrics report."""

    dataset_name: str
    eval_mode: Literal["offline_mock", "live_llm"] = "offline_mock"
    total_prs: int
    risk_accuracy: float
    decision_accuracy: float
    high_risk_recall: float
    false_positive_rate: float
    auto_approve_rate: float
    avg_tokens_per_pr: float
    total_tokens: int
    avg_cost_usd_per_pr: float
    total_cost_usd: float
    cases: list[EvalCaseResult] = Field(default_factory=list)


def load_dataset(dataset_path: Path) -> list[HistoricalPRCase]:
    """Load and validate a JSON dataset of historical PRs."""
    raw = json.loads(dataset_path.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise TypeError(f"Dataset '{dataset_path}' must contain a JSON array of PR cases")
    return [HistoricalPRCase.model_validate(item) for item in raw]


def _build_offline_mock_router(case: HistoricalPRCase) -> LLMRouter:
    """Create a deterministic zero-network LLMRouter simulating Reviewer/Approver outputs."""
    prompt_est = max(60, len(case.raw_diff) // 4 + 80)

    async def mock_completion(**kwargs: Any) -> dict[str, Any]:
        model = str(kwargs.get("model", "mock-fast"))
        system_msg = ""
        msgs = kwargs.get("messages") or []
        if msgs and isinstance(msgs[0], dict):
            system_msg = str(msgs[0].get("content", ""))

        if "Semantic Risk Classifier" in system_msg:
            content = json.dumps(
                {
                    "risk_level": case.expected_risk.value,
                    "impact_scope": (
                        "system_critical"
                        if case.expected_risk is RiskLevel.HIGH
                        else ("module" if case.expected_risk is RiskLevel.MEDIUM else "isolated")
                    ),
                    "reason": case.human_notes or f"Offline semantic estimate for {case.id}.",
                    "signals": [f.filename for f in case.files[:3]],
                }
            )
            comp_tokens = 40
        elif "Reviewer Agent" in system_msg:
            content = json.dumps(
                {
                    "summary": f"Offline evaluation review for {case.id} ({len(case.simulated_review_issues)} issue(s)).",
                    "issues": [i.model_dump() for i in case.simulated_review_issues],
                }
            )
            comp_tokens = 45 + 25 * len(case.simulated_review_issues)
        elif "adjudicating a boundary MEDIUM-risk PR" in system_msg:
            content = json.dumps(
                {
                    "decision": case.expected_decision,
                    "summary": f"Offline boundary adjudication for {case.id}.",
                    "reasons": [case.human_notes or "Boundary adjudication in offline mock mode."],
                    "human_review_checklist": [],
                }
            )
            comp_tokens = 50
        else:
            content = json.dumps(
                {
                    "summary": f"Pre-review checklist prepared for {case.id}.",
                    "human_review_checklist": [
                        {
                            "area": "High-Risk Verification",
                            "question": "Verify business impact and rollback safety.",
                            "risk_reason": case.human_notes or "High-risk PR",
                            "files": [f.filename for f in case.files[:3]],
                        }
                    ],
                }
            )
            comp_tokens = 60

        return {
            "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "usage": {
                "prompt_tokens": prompt_est,
                "completion_tokens": comp_tokens,
                "total_tokens": prompt_est + comp_tokens,
            },
            "_mock_model": model,
        }

    def mock_cost(resp: Any) -> float:
        usage = resp.get("usage", {})
        tokens = int(usage.get("total_tokens", 0))
        model = str(resp.get("_mock_model", ""))
        rate_per_1k = 0.003 if "reasoning" in model else (0.001 if "balanced" in model else 0.0002)
        return round((tokens / 1000.0) * rate_per_1k, 8)

    return LLMRouter(
        tier_models={
            ModelTier.FAST: "mock-fast",
            ModelTier.BALANCED: "mock-balanced",
            ModelTier.REASONING: "mock-reasoning",
        },
        completion_fn=mock_completion,
        cost_fn=mock_cost,
    )


async def run_offline_eval(
    cases: list[HistoricalPRCase],
    *,
    dataset_name: str = "sample_prs",
    policy: PRPolicy | None = None,
    llm_router: LLMRouter | None = None,
    use_semantic_classifier: bool = False,
    use_approver_llm: bool = False,
) -> EvalSummaryReport:
    """Run PolicyEngine + ReviewerAgent + ApproverAgent across historical PRs and compute metrics."""
    active_policy = policy or PRPolicy()
    results: list[EvalCaseResult] = []

    for case in cases:
        start = time.perf_counter()
        router = llm_router or _build_offline_mock_router(case)
        policy_engine = PolicyEngine(llm_router=router if use_semantic_classifier else None)
        reviewer = ReviewerAgent(llm_router=router)
        approver = ApproverAgent(llm_router=router if use_approver_llm else None)

        diff = case.to_pr_diff()
        ci_status = CIStatus(
            state=case.ci_state,
            total_checks=1 if case.ci_state != "unknown" else 0,
            passed_checks=1 if case.ci_state == "success" else 0,
            failed_checks=1 if case.ci_state == "failure" else 0,
            pending_checks=1 if case.ci_state == "pending" else 0,
        )

        used_tokens = 0
        p_tok = 0
        c_tok = 0
        cost_usd = 0.0
        predicted_risk = policy_engine.evaluate_deterministic(
            diff, active_policy, pr_title=case.title
        ).final_risk
        predicted_decision: ApprovalAction = "ESCALATE_TO_HUMAN"

        try:
            policy_res = await policy_engine.evaluate(
                diff=diff,
                policy=active_policy,
                pr_title=case.title,
                pr_run_id=f"eval-{case.id}",
                use_semantic_classifier=use_semantic_classifier,
                used_tokens=used_tokens,
            )
            predicted_risk = policy_res.final_risk
            if policy_res.llm_usage is not None:
                used_tokens += policy_res.llm_usage.total_tokens
                p_tok += policy_res.llm_usage.prompt_tokens
                c_tok += policy_res.llm_usage.completion_tokens
                cost_usd = round(cost_usd + policy_res.llm_usage.cost_usd, 8)

            review_res = await reviewer.review(
                diff=diff,
                policy_result=policy_res,
                pr_title=case.title,
                pr_run_id=f"eval-{case.id}",
                used_tokens=used_tokens,
                token_budget=active_policy.limits.max_tokens_per_pr,
            )
            used_tokens += review_res.llm_response.usage.total_tokens
            p_tok += review_res.llm_response.usage.prompt_tokens
            c_tok += review_res.llm_response.usage.completion_tokens
            cost_usd = round(cost_usd + review_res.llm_response.usage.cost_usd, 8)

            approver_res = await approver.decide(
                diff=diff,
                policy=active_policy,
                policy_result=policy_res,
                review_report=review_res.output,
                ci_status=ci_status,
                pr_run_id=f"eval-{case.id}",
                used_tokens=used_tokens,
                use_llm=use_approver_llm,
            )
            predicted_decision = approver_res.decision.decision
            if approver_res.llm_response is not None:
                used_tokens += approver_res.llm_response.usage.total_tokens
                p_tok += approver_res.llm_response.usage.prompt_tokens
                c_tok += approver_res.llm_response.usage.completion_tokens
                cost_usd = round(cost_usd + approver_res.llm_response.usage.cost_usd, 8)
        except TokenBudgetExceededError:
            predicted_decision = "ESCALATE_TO_HUMAN"

        latency_ms = round((time.perf_counter() - start) * 1000.0, 3)

        risk_correct = predicted_risk is case.expected_risk
        decision_correct = predicted_decision == case.expected_decision
        false_positive = (
            case.expected_risk is not RiskLevel.HIGH and predicted_risk is RiskLevel.HIGH
        ) or (
            case.expected_decision == "AUTO_APPROVE" and predicted_decision != "AUTO_APPROVE"
        )
        missed_high_risk = (
            case.expected_risk is RiskLevel.HIGH and predicted_risk is not RiskLevel.HIGH
        )

        results.append(
            EvalCaseResult(
                case_id=case.id,
                title=case.title,
                expected_risk=case.expected_risk,
                predicted_risk=predicted_risk,
                risk_correct=risk_correct,
                expected_decision=case.expected_decision,
                predicted_decision=predicted_decision,
                decision_correct=decision_correct,
                false_positive=false_positive,
                missed_high_risk=missed_high_risk,
                prompt_tokens=p_tok,
                completion_tokens=c_tok,
                total_tokens=p_tok + c_tok,
                cost_usd=cost_usd,
                latency_ms=latency_ms,
            )
        )

    total = len(results)
    eval_mode: Literal["offline_mock", "live_llm"] = (
        "offline_mock" if llm_router is None else "live_llm"
    )
    if total == 0:
        return EvalSummaryReport(
            dataset_name=dataset_name,
            eval_mode=eval_mode,
            total_prs=0,
            risk_accuracy=0.0,
            decision_accuracy=0.0,
            high_risk_recall=1.0,
            false_positive_rate=0.0,
            auto_approve_rate=0.0,
            avg_tokens_per_pr=0.0,
            total_tokens=0,
            avg_cost_usd_per_pr=0.0,
            total_cost_usd=0.0,
            cases=[],
        )

    high_cases = [r for r in results if r.expected_risk is RiskLevel.HIGH]
    non_high_cases = [r for r in results if r.expected_risk is not RiskLevel.HIGH]

    risk_accuracy = sum(1 for r in results if r.risk_correct) / total
    decision_accuracy = sum(1 for r in results if r.decision_correct) / total
    high_risk_recall = (
        sum(1 for r in high_cases if not r.missed_high_risk) / len(high_cases)
        if high_cases
        else 1.0
    )
    false_positive_rate = (
        sum(1 for r in non_high_cases if r.false_positive) / len(non_high_cases)
        if non_high_cases
        else 0.0
    )
    auto_approve_rate = sum(1 for r in results if r.predicted_decision == "AUTO_APPROVE") / total
    total_tokens = sum(r.total_tokens for r in results)
    total_cost = round(sum(r.cost_usd for r in results), 8)

    return EvalSummaryReport(
        dataset_name=dataset_name,
        eval_mode=eval_mode,
        total_prs=total,
        risk_accuracy=round(risk_accuracy, 4),
        decision_accuracy=round(decision_accuracy, 4),
        high_risk_recall=round(high_risk_recall, 4),
        false_positive_rate=round(false_positive_rate, 4),
        auto_approve_rate=round(auto_approve_rate, 4),
        avg_tokens_per_pr=round(total_tokens / total, 2),
        total_tokens=total_tokens,
        avg_cost_usd_per_pr=round(total_cost / total, 8),
        total_cost_usd=total_cost,
        cases=results,
    )


def render_eval_markdown(report: EvalSummaryReport) -> str:
    """Format an EvalSummaryReport into a readable Markdown report."""
    mode_disclaimer = (
        "offline_mock (deterministic rule & pipeline self-consistency check; not live LLM accuracy)"
        if report.eval_mode == "offline_mock"
        else "live_llm"
    )
    lines = [
        f"# MergeGate Offline Evaluation Report (`{report.dataset_name}`)",
        "",
        f"- **Evaluation Mode:** `{mode_disclaimer}`",
        f"- **Total PRs:** {report.total_prs}",
        f"- **Risk Classification Accuracy:** {report.risk_accuracy * 100:.1f}%",
        f"- **Decision Accuracy:** {report.decision_accuracy * 100:.1f}%",
        f"- **HIGH-Risk Recall:** {report.high_risk_recall * 100:.1f}%",
        f"- **False Positive Rate:** {report.false_positive_rate * 100:.1f}%",
        f"- **Auto-Approve Rate:** {report.auto_approve_rate * 100:.1f}%",
        f"- **Avg Tokens / PR:** {report.avg_tokens_per_pr:.1f} (Total: {report.total_tokens})",
        (
            f"- **Avg Cost / PR:** `${report.avg_cost_usd_per_pr:.6f}` "
            f"(Total: `${report.total_cost_usd:.6f}`)"
        ),
        "",
        "| PR | Expected Risk | Predicted Risk | Expected Decision | Predicted Decision | Tokens |",
        "| :--- | :---: | :---: | :---: | :---: | ---: |",
    ]
    for case in report.cases:
        lines.append(
            f"| `{case.case_id}` | `{case.expected_risk.value}` | `{case.predicted_risk.value}` | "
            f"`{case.expected_decision}` | `{case.predicted_decision}` | {case.total_tokens} |"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run MergeGate offline PR backtest evaluation.")
    parser.add_argument(
        "--dataset",
        type=Path,
        default=Path("evals/sample_prs.json"),
        help="Path to historical PR JSON dataset.",
    )
    parser.add_argument(
        "--policy",
        type=Path,
        default=None,
        help="Optional path to .pr-policy.yaml (defaults to safe built-in policy).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional output path to write JSON evaluation report.",
    )
    args = parser.parse_args(argv)

    cases = load_dataset(args.dataset)
    policy = load_policy_yaml(args.policy.read_text(encoding="utf-8")) if args.policy else PRPolicy()
    report = asyncio.run(
        run_offline_eval(cases, dataset_name=args.dataset.stem, policy=policy)
    )

    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(report.model_dump_json(indent=2), encoding="utf-8")

    print(render_eval_markdown(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
