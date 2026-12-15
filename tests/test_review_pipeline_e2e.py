from __future__ import annotations

import base64
import json
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.agents.reviewer import ReviewerAgent
from app.config import Settings
from app.core.llm_router import LLMRouter
from app.core.review_pipeline import ReadOnlyReviewPipeline
from app.db.models import AgentTrace, AuditLog, PRRun, PRRunStatus, RiskLevel
from app.main import create_app
from app.policy.engine import PolicyEngine
from app.providers.github import GitHubProvider
from tests.conftest import build_github_pr_payload, sign_github_payload


def test_webhook_to_markdown_comment_end_to_end_observe_mode(
    test_settings: Settings,
    db_engine,
    db_session_factory: sessionmaker[Session],
) -> None:
    policy_yaml = (
        "version: '1.0'\n"
        "mode: 'observe'\n"
        "risk_rules:\n"
        "  high_risk_paths:\n"
        "    - 'payment/**'\n"
        "  low_risk_paths:\n"
        "    - 'docs/**'\n"
    )
    encoded_policy = base64.b64encode(policy_yaml.encode("utf-8")).decode("ascii")
    posted_comments: list[str] = []

    def github_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/repos/acme/mergegate-demo/pulls/42":
            if request.headers.get("Accept") == "application/vnd.github.v3.diff":
                return httpx.Response(
                    200,
                    text=(
                        "diff --git a/app/utils/discount.py b/app/utils/discount.py\n"
                        "+def apply_discount(total): return total * 0.8\n"
                    ),
                )
            return httpx.Response(200, json={"number": 42, "head": {"sha": "sha-e2e-1"}})

        if path == "/repos/acme/mergegate-demo/pulls/42/files":
            return httpx.Response(
                200,
                json=[
                    {
                        "filename": "app/utils/discount.py",
                        "status": "modified",
                        "additions": 4,
                        "deletions": 1,
                        "changes": 5,
                        "patch": "+def apply_discount(total): return total * 0.8",
                    }
                ],
            )

        if path == "/repos/acme/mergegate-demo/contents/.pr-policy.yaml":
            # Security check: policy must be fetched from immutable trusted base_sha, not head_sha
            assert request.url.params.get("ref") == "base000sha111"
            return httpx.Response(
                200,
                json={"type": "file", "encoding": "base64", "content": encoded_policy},
            )

        if path == "/repos/acme/mergegate-demo/issues/42/comments" and request.method == "POST":
            body = json.loads(request.content.decode("utf-8"))["body"]
            posted_comments.append(body)
            return httpx.Response(
                201,
                json={
                    "id": 777,
                    "body": body,
                    "html_url": "https://github.com/acme/mergegate-demo/pull/42#issuecomment-777",
                },
            )

        return httpx.Response(404, json={"message": f"Not mocked: {path}"})

    llm_models_called: list[str] = []

    async def fake_llm(**kwargs: Any) -> dict[str, Any]:
        model = kwargs["model"]
        llm_models_called.append(model)
        # First call is semantic classifier (FAST tier); second call is ReviewerAgent (REASONING tier)
        if model == test_settings.llm_model_fast:
            content = json.dumps(
                {
                    "risk_level": "HIGH",
                    "impact_scope": "system_critical",
                    "reason": "Discount multiplier directly affects checkout pricing.",
                    "signals": ["pricing_calculation"],
                }
            )
            return {
                "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 110, "completion_tokens": 30, "total_tokens": 140},
            }

        review_content = json.dumps(
            {
                "summary": "Pricing discount lacks lower-bound validation.",
                "issues": [
                    {
                        "severity": "high",
                        "file": "app/utils/discount.py",
                        "line": 1,
                        "category": "bug",
                        "message": "Negative totals are not rejected.",
                        "suggestion": "Validate total >= 0 before applying discount.",
                        "auto_fixable": False,
                    }
                ],
            }
        )
        return {
            "choices": [{"message": {"content": review_content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 300, "completion_tokens": 90, "total_tokens": 390},
        }

    transport = httpx.MockTransport(github_handler)
    http_client = httpx.AsyncClient(transport=transport)
    provider = GitHubProvider(
        token=test_settings.github_token,
        webhook_secret=test_settings.github_webhook_secret,
        http_client=http_client,
    )
    router = LLMRouter.from_settings(
        test_settings,
        completion_fn=fake_llm,
        cost_fn=lambda _r: 0.001,
    )

    app = create_app(
        settings=test_settings,
        engine=db_engine,
        git_provider=provider,
        llm_router=router,
        auto_run_pipeline=True,
        use_semantic_classifier=True,
        orchestrator_mode="read_only",
    )

    payload = build_github_pr_payload(
        pr_number=42,
        head_sha="sha-e2e-1",
        title="Adjust discount calculation",
    )
    sig = sign_github_payload(payload, test_settings.github_webhook_secret)

    with TestClient(app) as client:
        resp = client.post(
            "/webhooks/github",
            content=payload,
            headers={
                "X-GitHub-Event": "pull_request",
                "X-GitHub-Delivery": "e2e-delivery-1",
                "X-Hub-Signature-256": sig,
            },
        )
        assert resp.status_code == 202
        pr_run_id = resp.json()["pr_run_id"]

        run_resp = client.get(f"/api/v1/runs/{pr_run_id}")
        assert run_resp.status_code == 200
        run_data = run_resp.json()
        assert run_data["status"] == PRRunStatus.COMPLETED.value
        assert run_data["risk_level"] == RiskLevel.HIGH.value
        assert run_data["mode"] == "observe"
        assert run_data["total_prompt_tokens"] == 410
        assert run_data["total_completion_tokens"] == 120

    # Verify tiered escalation: FAST for semantic classifier -> REASONING for deep review
    assert llm_models_called == [
        test_settings.llm_model_fast,
        test_settings.llm_model_reasoning,
    ]
    assert len(posted_comments) == 1
    assert "observe-only" in posted_comments[0]
    assert "`HIGH`" in posted_comments[0]
    assert "`deep`" in posted_comments[0]
    assert "app/utils/discount.py:1" in posted_comments[0]

    with db_session_factory() as session:
        traces = session.query(AgentTrace).filter_by(pr_run_id=pr_run_id).all()
        assert [t.agent_name for t in traces] == ["policy_semantic_classifier", "reviewer"]

        audits = session.query(AuditLog).filter_by(pr_run_id=pr_run_id).all()
        assert [a.action for a in audits] == [
            "pr_received",
            "policy_evaluated",
            "review_completed",
            "comment_posted",
        ]


async def test_pipeline_marks_failed_and_audits_on_error(
    test_settings: Settings,
    db_session_factory: sessionmaker[Session],
) -> None:
    def failing_github_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/pulls/99"):
            return httpx.Response(500, json={"message": "GitHub down"})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(failing_github_handler)) as client:
        provider = GitHubProvider(token="t", webhook_secret="s", http_client=client)
        router = LLMRouter.from_settings(test_settings)
        pipeline = ReadOnlyReviewPipeline(
            session_factory=db_session_factory,
            git_provider=provider,
            policy_engine=PolicyEngine(llm_router=router),
            reviewer_agent=ReviewerAgent(llm_router=router),
        )

        with db_session_factory() as session:
            run = PRRun(
                provider="github",
                repo_full_name="acme/demo",
                pr_number=99,
                head_sha="sha-99",
                status=PRRunStatus.RECEIVED.value,
            )
            session.add(run)
            session.commit()
            run_id = run.id

        with pytest.raises(RuntimeError):
            await pipeline.execute(run_id)

        with db_session_factory() as session:
            failed_run = session.get(PRRun, run_id)
            assert failed_run is not None
            assert failed_run.status == PRRunStatus.FAILED.value
            failed_audits = (
                session.query(AuditLog)
                .filter_by(pr_run_id=run_id, action="pipeline_failed")
                .all()
            )
            assert len(failed_audits) == 1


def test_webhook_low_risk_missing_policy_falls_back_to_observe_defaults(
    test_settings: Settings,
    db_engine,
    db_session_factory: sessionmaker[Session],
) -> None:
    posted_comments: list[str] = []
    models_called: list[str] = []

    def github_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/repos/acme/mergegate-demo/pulls/7":
            if request.headers.get("Accept") == "application/vnd.github.v3.diff":
                return httpx.Response(200, text="diff --git a/README.md b/README.md\n+Hello\n")
            return httpx.Response(200, json={"number": 7, "head": {"sha": "sha-doc-7"}})
        if path == "/repos/acme/mergegate-demo/pulls/7/files":
            return httpx.Response(
                200,
                json=[
                    {
                        "filename": "README.md",
                        "status": "modified",
                        "additions": 1,
                        "deletions": 0,
                        "changes": 1,
                        "patch": "+Hello",
                    }
                ],
            )
        if path == "/repos/acme/mergegate-demo/contents/.pr-policy.yaml":
            return httpx.Response(404, json={"message": "Not Found"})
        if path == "/repos/acme/mergegate-demo/issues/7/comments" and request.method == "POST":
            body = json.loads(request.content.decode("utf-8"))["body"]
            posted_comments.append(body)
            return httpx.Response(201, json={"id": 888, "body": body, "html_url": ""})
        return httpx.Response(404)

    async def fake_llm(**kwargs: Any) -> dict[str, Any]:
        models_called.append(kwargs["model"])
        if len(models_called) == 1:
            content = json.dumps(
                {
                    "risk_level": "LOW",
                    "impact_scope": "isolated",
                    "reason": "Docs-only update.",
                    "signals": ["docs_only"],
                }
            )
        else:
            content = json.dumps({"summary": "Clean documentation update.", "issues": []})
        return {
            "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 40, "completion_tokens": 15, "total_tokens": 55},
        }

    provider = GitHubProvider(
        token=test_settings.github_token,
        webhook_secret=test_settings.github_webhook_secret,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(github_handler)),
    )
    router = LLMRouter.from_settings(
        test_settings,
        completion_fn=fake_llm,
        cost_fn=lambda _r: 0.0001,
    )
    app = create_app(
        settings=test_settings,
        engine=db_engine,
        git_provider=provider,
        llm_router=router,
        auto_run_pipeline=True,
        orchestrator_mode="read_only",
    )

    payload = build_github_pr_payload(pr_number=7, head_sha="sha-doc-7", title="Update README")
    sig = sign_github_payload(payload, test_settings.github_webhook_secret)

    with TestClient(app) as client:
        resp = client.post(
            "/webhooks/github",
            content=payload,
            headers={
                "X-GitHub-Event": "pull_request",
                "X-GitHub-Delivery": "e2e-doc-7",
                "X-Hub-Signature-256": sig,
            },
        )
        assert resp.status_code == 202
        pr_run_id = resp.json()["pr_run_id"]
        run_data = client.get(f"/api/v1/runs/{pr_run_id}").json()
        assert run_data["status"] == PRRunStatus.COMPLETED.value
        assert run_data["risk_level"] == RiskLevel.LOW.value
        assert run_data["mode"] == "observe"

    assert models_called == [test_settings.llm_model_fast, test_settings.llm_model_fast]
    assert len(posted_comments) == 1
    assert "No issues detected." in posted_comments[0]
    with db_session_factory() as session:
        assert session.query(PRRun).filter_by(id=pr_run_id).one().risk_level == "LOW"

