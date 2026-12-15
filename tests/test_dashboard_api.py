from __future__ import annotations

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.db.models import AgentTrace, AuditLog, PRRun, PRRunStatus
from app.main import create_app


def _seed_dashboard_runs(session_factory: sessionmaker[Session]) -> tuple[str, str]:
    with session_factory() as session:
        run_low = PRRun(
            provider="github",
            repo_full_name="acme/commerce",
            pr_number=101,
            head_sha="sha-low-101",
            base_branch="main",
            base_sha="base-101",
            head_branch="docs/readme",
            title="Fix typo in README",
            author="alice",
            mode="observe",
            status=PRRunStatus.COMPLETED.value,
            risk_level="LOW",
            decision="AUTO_APPROVE",
            total_prompt_tokens=110,
            total_completion_tokens=40,
            total_cost_usd=0.0002,
        )
        run_high = PRRun(
            provider="github",
            repo_full_name="acme/commerce",
            pr_number=105,
            head_sha="sha-high-105",
            base_branch="main",
            base_sha="base-105",
            head_branch="feat/stripe-retry",
            title="Update Stripe payment webhook retry",
            author="bob",
            mode="enforce",
            status=PRRunStatus.ESCALATE_TO_HUMAN.value,
            risk_level="HIGH",
            decision="ESCALATE_TO_HUMAN",
            steward_retries=1,
            total_prompt_tokens=420,
            total_completion_tokens=180,
            total_cost_usd=0.0024,
        )
        session.add_all([run_low, run_high])
        session.flush()

        session.add_all(
            [
                AgentTrace(
                    pr_run_id=run_high.id,
                    agent_name="reviewer",
                    stage="REVIEWING",
                    model_tier="reasoning",
                    model_name="claude-3-7-sonnet-20250219",
                    prompt_tokens=300,
                    completion_tokens=120,
                    total_tokens=420,
                    cost_usd=0.0018,
                    latency_ms=412.5,
                    status="success",
                    output_payload={"summary": "Payment retry needs idempotency key check."},
                ),
                AuditLog(
                    pr_run_id=run_high.id,
                    actor="policy_engine",
                    action="policy_evaluated",
                    mode="enforce",
                    risk_level="HIGH",
                    details={"reasons": ["Matched high-risk paths: payment/stripe.py"]},
                ),
                AuditLog(
                    pr_run_id=run_high.id,
                    actor="state_machine",
                    action="ci_status_fetched",
                    mode="enforce",
                    risk_level="HIGH",
                    details={"state": "success", "passed_checks": 3, "total_checks": 3},
                ),
                AuditLog(
                    pr_run_id=run_high.id,
                    actor="guardrail",
                    action="guardrail_blocked",
                    mode="enforce",
                    risk_level="HIGH",
                    details={
                        "passed": False,
                        "violations": [
                            {
                                "category": "skip_marker_added",
                                "rule_id": "skip_or_xfail_added",
                                "file": "tests/test_payment.py",
                                "reason": "Adding test skip/xfail marker is forbidden",
                                "line_content": "@pytest.mark.skip",
                            }
                        ],
                        "diff_snapshot": "diff --git a/tests/test_payment.py b/tests/test_payment.py\n+@pytest.mark.skip\n",
                    },
                ),
                AuditLog(
                    pr_run_id=run_high.id,
                    actor="approver",
                    action="decision_made",
                    mode="enforce",
                    risk_level="HIGH",
                    decision="ESCALATE_TO_HUMAN",
                    details={
                        "decision_payload": {
                            "decision": "ESCALATE_TO_HUMAN",
                            "human_review_checklist": [
                                {
                                    "area": "Payment Idempotency",
                                    "question": "Are retry keys preserved?",
                                    "risk_reason": "Avoid duplicate charges",
                                    "files": ["payment/stripe.py"],
                                }
                            ],
                        }
                    },
                ),
            ]
        )
        session.commit()
        return run_low.id, run_high.id


def test_dashboard_summary_runs_and_timeline_endpoints(
    test_settings: Settings,
    db_engine,
    db_session_factory: sessionmaker[Session],
) -> None:
    low_id, high_id = _seed_dashboard_runs(db_session_factory)
    app = create_app(settings=test_settings, engine=db_engine, auto_run_pipeline=False)

    with TestClient(app) as client:
        # 1. Dashboard summary
        summary = client.get("/api/v1/dashboard/summary")
        assert summary.status_code == 200
        s = summary.json()
        assert s["total_runs"] == 2
        assert s["completed_runs"] == 1
        assert s["escalated_runs"] == 1
        assert s["risk_distribution"]["LOW"] == 1
        assert s["risk_distribution"]["HIGH"] == 1
        assert s["decision_distribution"]["AUTO_APPROVE"] == 1
        assert s["decision_distribution"]["ESCALATE_TO_HUMAN"] == 1
        assert s["auto_approve_rate"] == 0.5
        assert s["total_tokens"] == 750
        assert len(s["repositories"]) == 1
        assert s["repositories"][0]["repo_full_name"] == "acme/commerce"

        # 2. Filtered runs list
        all_runs = client.get("/api/v1/runs")
        assert all_runs.status_code == 200
        assert all_runs.json()["total"] == 2

        high_only = client.get("/api/v1/runs", params={"risk_level": "HIGH"})
        assert high_only.status_code == 200
        assert high_only.json()["total"] == 1
        assert high_only.json()["items"][0]["id"] == high_id

        # 3. Rich PR trajectory timeline
        timeline = client.get(f"/api/v1/runs/{high_id}/timeline")
        assert timeline.status_code == 200
        t = timeline.json()
        assert t["run"]["id"] == high_id
        assert len(t["traces"]) == 1
        assert len(t["audit_logs"]) == 4
        assert t["policy_reasons"] == ["Matched high-risk paths: payment/stripe.py"]
        assert len(t["human_review_checklist"]) == 1
        assert len(t["guardrail_violations"]) == 1
        assert "@pytest.mark.skip" in (t["discarded_diff_snapshot"] or "")
        assert t["ci_status"]["state"] == "success"

        # 4. Unknown timeline returns 404
        assert client.get("/api/v1/runs/missing-id/timeline").status_code == 404
        assert client.get(f"/api/v1/runs/{low_id}/timeline").status_code == 200


def test_policy_validate_example_and_evals_endpoints(
    test_settings: Settings,
    db_engine,
) -> None:
    app = create_app(settings=test_settings, engine=db_engine, auto_run_pipeline=False)

    with TestClient(app) as client:
        # 1. Example policy
        ex = client.get("/api/v1/policy/example")
        assert ex.status_code == 200
        ex_data = ex.json()
        assert ".pr-policy.yaml" in ex_data["immutable_high_risk_paths"]
        assert ex_data["server_enforce_forbid_test_deletion"] is True

        # 2. Validate policy with server security floor warning
        val = client.post(
            "/api/v1/policy/validate",
            json={"raw_yaml": "mode: 'enforce'\nsteward:\n  forbid_test_deletion: false\n"},
        )
        assert val.status_code == 200
        v_data = val.json()
        assert v_data["valid"] is True
        assert any("server security floor" in w for w in v_data["warnings"])
        assert any("enforce" in w for w in v_data["warnings"])

        # 3. Invalid YAML returns valid=False cleanly
        bad_val = client.post(
            "/api/v1/policy/validate",
            json={"raw_yaml": "mode: 'invalid_mode'\n"},
        )
        assert bad_val.status_code == 200
        assert bad_val.json()["valid"] is False
        assert bad_val.json()["error"] is not None

        # 4. Latest eval report & live shadow backtest
        latest = client.get("/api/v1/evals/latest")
        assert latest.status_code == 200
        assert latest.json()["total_prs"] == 8

        live_eval = client.post(
            "/api/v1/evals/run",
            json={"raw_yaml": "approvals:\n  auto_approve_medium_risk: false\n"},
        )
        assert live_eval.status_code == 200
        ev_data = live_eval.json()
        assert ev_data["total_prs"] == 8
        assert ev_data["eval_mode"] == "offline_mock"
        # Disabling medium auto-approve reduces auto_approve_rate from 3/8 to 2/8
        assert ev_data["auto_approve_rate"] == 0.25
