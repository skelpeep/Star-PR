from __future__ import annotations

import json
from pathlib import Path

from evals.runner import load_dataset, main, render_eval_markdown, run_offline_eval


async def test_offline_eval_sample_dataset_metrics() -> None:
    dataset_path = Path(__file__).resolve().parent.parent / "evals" / "sample_prs.json"
    cases = load_dataset(dataset_path)
    assert len(cases) == 8

    report = await run_offline_eval(cases, dataset_name="sample_prs")
    assert report.total_prs == 8
    assert report.risk_accuracy == 1.0
    assert report.decision_accuracy == 1.0
    assert report.high_risk_recall == 1.0
    assert report.false_positive_rate == 0.0
    assert report.auto_approve_rate == 3 / 8
    assert report.total_tokens > 0
    assert report.avg_tokens_per_pr > 0
    assert report.total_cost_usd > 0

    md = render_eval_markdown(report)
    assert "MergeGate Offline Evaluation Report" in md
    assert "100.0%" in md


def test_eval_cli_writes_json_report(workspace_dir: Path) -> None:
    dataset_path = Path(__file__).resolve().parent.parent / "evals" / "sample_prs.json"
    out_path = workspace_dir / "eval_report.json"

    exit_code = main(["--dataset", str(dataset_path), "--output", str(out_path)])
    assert exit_code == 0
    assert out_path.exists()

    parsed = json.loads(out_path.read_text(encoding="utf-8"))
    assert parsed["total_prs"] == 8
    assert parsed["high_risk_recall"] == 1.0


async def test_offline_eval_with_semantic_classifier_and_approver_llm_mock() -> None:
    from app.policy.schema import PolicyLimits, PRPolicy

    dataset_path = Path(__file__).resolve().parent.parent / "evals" / "sample_prs.json"
    cases = load_dataset(dataset_path)

    report = await run_offline_eval(
        cases,
        dataset_name="sample_prs",
        use_semantic_classifier=True,
        use_approver_llm=True,
    )
    assert report.total_prs == 8
    assert report.risk_accuracy == 1.0
    assert report.decision_accuracy == 1.0

    # Token budget threshold is respected during shadow eval
    tiny_budget_policy = PRPolicy(limits=PolicyLimits(max_tokens_per_pr=1))
    budget_report = await run_offline_eval(
        cases[:2],
        dataset_name="budget_check",
        policy=tiny_budget_policy,
        use_semantic_classifier=True,
    )
    assert all(c.predicted_decision == "ESCALATE_TO_HUMAN" for c in budget_report.cases)
