from __future__ import annotations

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.db.models import AuditLog, PRRun, PRRunStatus
from app.main import create_app
from app.providers.github import GitHubProvider
from tests.conftest import build_github_pr_payload, sign_github_payload


def test_health_and_github_webhook_flow(
    test_settings: Settings,
    db_engine,
    db_session_factory: sessionmaker[Session],
) -> None:
    provider = GitHubProvider(
        token=test_settings.github_token,
        webhook_secret=test_settings.github_webhook_secret,
    )
    app = create_app(
        settings=test_settings,
        engine=db_engine,
        git_provider=provider,
        auto_run_pipeline=False,
    )

    with TestClient(app) as client:
        # 1. Health check
        health_resp = client.get("/health")
        assert health_resp.status_code == 200
        assert health_resp.json() == {
            "status": "ok",
            "app_name": "MergeGate",
            "provider": "github",
            "default_mode": "observe",
        }

        payload = build_github_pr_payload(pr_number=101, head_sha="sha-101")
        valid_sig = sign_github_payload(payload, test_settings.github_webhook_secret)

        # 2. Invalid signature rejected with 401
        bad_resp = client.post(
            "/webhooks/github",
            content=payload,
            headers={
                "X-GitHub-Event": "pull_request",
                "X-Hub-Signature-256": "sha256=deadbeef",
            },
        )
        assert bad_resp.status_code == 401

        # 3. Ignored event (push) returns 202 with status=ignored
        ignored_resp = client.post(
            "/webhooks/github",
            content=payload,
            headers={
                "X-GitHub-Event": "push",
                "X-Hub-Signature-256": valid_sig,
            },
        )
        assert ignored_resp.status_code == 202
        assert ignored_resp.json()["status"] == "ignored"

        # 4. Valid pull_request webhook persists PRRun and AuditLog
        ok_resp = client.post(
            "/webhooks/github",
            content=payload,
            headers={
                "X-GitHub-Event": "pull_request",
                "X-GitHub-Delivery": "delivery-001",
                "X-Hub-Signature-256": valid_sig,
            },
        )
        assert ok_resp.status_code == 202
        body = ok_resp.json()
        assert body["status"] == "accepted"
        assert body["mode"] == "observe"
        assert body["pr_number"] == 101
        pr_run_id = body["pr_run_id"]
        assert pr_run_id is not None

        # 5. Duplicate delivery_id or same commit SHA is deduplicated
        dup_resp = client.post(
            "/webhooks/github",
            content=payload,
            headers={
                "X-GitHub-Event": "pull_request",
                "X-GitHub-Delivery": "delivery-002",
                "X-Hub-Signature-256": valid_sig,
            },
        )
        assert dup_resp.status_code == 202
        assert dup_resp.json()["status"] == "duplicate"
        assert dup_resp.json()["pr_run_id"] == pr_run_id

        # 6. Query persisted run via API
        run_resp = client.get(f"/api/v1/runs/{pr_run_id}")
        assert run_resp.status_code == 200
        run_data = run_resp.json()
        assert run_data["status"] == PRRunStatus.RECEIVED.value
        assert run_data["head_sha"] == "sha-101"

        not_found = client.get("/api/v1/runs/non-existent-id")
        assert not_found.status_code == 404

    with db_session_factory() as session:
        assert session.query(PRRun).count() == 1
        audits = session.query(AuditLog).all()
        assert len(audits) == 1
        assert audits[0].actor == "webhook"
        assert audits[0].action == "pr_received"
