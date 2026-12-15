from __future__ import annotations

import base64
import io
import json
import tarfile
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.agents.approver import ApproverAgent
from app.agents.reviewer import ReviewerAgent
from app.agents.steward import IsolatedWorkspace, StewardAgent
from app.config import Settings
from app.core.llm_router import LLMRouter
from app.core.sandbox import SandboxRunner
from app.core.state_machine import PRStateMachine
from app.core.workspace_factory import GitProviderWorkspaceFactory
from app.db.models import AuditLog, PRRun, PRRunStatus
from app.main import create_app
from app.policy.engine import PolicyEngine
from app.providers.github import GitHubProvider
from tests.conftest import sign_github_payload


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def test_default_create_app_wires_steward_and_workspace_factory(
    test_settings: Settings,
    db_engine,
) -> None:
    app = create_app(settings=test_settings, engine=db_engine)
    assert app.state.sandbox_runner is not None
    assert app.state.steward_agent is not None
    assert app.state.workspace_factory is not None
    assert app.state.state_machine._steward is not None
    assert app.state.state_machine._workspace_factory is not None


def _make_tar_gz(files: dict[str, str], root_prefix: str = "acme-demo-sha9") -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for rel_path, content in files.items():
            raw = content.encode("utf-8")
            info = tarfile.TarInfo(name=f"{root_prefix}/{rel_path}")
            info.size = len(raw)
            tf.addfile(info, io.BytesIO(raw))
    return buf.getvalue()


async def test_git_provider_workspace_factory_materializes_credential_free_temp_copy(
    workspace_dir: Path,
) -> None:
    archive_bytes = _make_tar_gz(
        {
            "app/calc.py": "from app.constants import OFFSET\ndef compute(x: int) -> int:\n    return x + OFFSET\n",
            "app/constants.py": "OFFSET = 10\n",
            "tests/test_calc.py": "from app.calc import compute\ndef test_compute():\n    assert compute(5) == 15\n",
            ".git/config": "[core]\n\trepositoryformatversion = 0\n",
        }
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/acme/demo/tarball/sha-9":
            return httpx.Response(200, content=archive_bytes)
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = GitHubProvider(token="ghp_should_never_enter_ws", http_client=client)
        factory = GitProviderWorkspaceFactory(
            git_provider=provider,
            base_temp_dir=workspace_dir,
        )
        ws = await factory("acme/demo", 9, "sha-9")
        ws_root = ws.root
        try:
            assert ws_root.exists()
            assert not (ws_root / ".git").exists()
            assert "OFFSET" in (ws_root / "app" / "calc.py").read_text(encoding="utf-8")
            # Unchanged module and unchanged test file are both present in full snapshot
            assert (ws_root / "app" / "constants.py").read_text(encoding="utf-8") == "OFFSET = 10\n"
            assert "test_compute" in (ws_root / "tests" / "test_calc.py").read_text(encoding="utf-8")
        finally:
            ws.cleanup()

        assert not ws_root.exists()


def test_multi_pr_ci_webhook_updates_all_associated_prs(
    test_settings: Settings,
    db_engine,
    db_session_factory: sessionmaker[Session],
) -> None:
    provider = GitHubProvider(
        token="t",
        webhook_secret=test_settings.github_webhook_secret,
    )
    app = create_app(
        settings=test_settings,
        engine=db_engine,
        git_provider=provider,
        auto_run_pipeline=False,
    )

    with db_session_factory() as session:
        session.add_all(
            [
                PRRun(
                    provider="github",
                    repo_full_name="acme/shop",
                    pr_number=11,
                    head_sha="sha-shared",
                    status=PRRunStatus.RECEIVED.value,
                ),
                PRRun(
                    provider="github",
                    repo_full_name="acme/shop",
                    pr_number=12,
                    head_sha="sha-shared",
                    status=PRRunStatus.RECEIVED.value,
                ),
            ]
        )
        session.commit()

    payload = json.dumps(
        {
            "action": "completed",
            "repository": {"full_name": "acme/shop"},
            "check_suite": {
                "head_sha": "sha-shared",
                "conclusion": "success",
                "pull_requests": [
                    {"number": 11, "base": {"ref": "main", "sha": "b1"}, "head": {"ref": "f", "sha": "sha-shared"}},
                    {"number": 12, "base": {"ref": "dev", "sha": "b2"}, "head": {"ref": "f", "sha": "sha-shared"}},
                ],
            },
        }
    ).encode("utf-8")
    sig = sign_github_payload(payload, test_settings.github_webhook_secret)

    with TestClient(app) as client:
        resp = client.post(
            "/webhooks/github",
            content=payload,
            headers={
                "X-GitHub-Event": "check_suite",
                "X-GitHub-Delivery": "multi-ci-deliv-1",
                "X-Hub-Signature-256": sig,
            },
        )
        assert resp.status_code == 202
        body = resp.json()
        assert body["status"] == "accepted"
        assert len(body["pr_run_ids"]) == 2

    with db_session_factory() as session:
        ci_audits = session.query(AuditLog).filter_by(action="ci_event_received").all()
        assert len(ci_audits) == 2


async def test_failed_retry_is_idempotent_and_does_not_duplicate_approve_pr(
    test_settings: Settings,
    db_session_factory: sessionmaker[Session],
) -> None:
    """If approve_pr succeeds and add_labels fails, retry recovers without approving twice."""
    policy_yaml = "version: '1.0'\nmode: 'enforce'\n"
    approve_calls = 0
    label_calls = 0
    llm_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal approve_calls, label_calls
        path = request.url.path
        if path == "/repos/acme/demo/pulls/88":
            if request.headers.get("Accept") == "application/vnd.github.v3.diff":
                return httpx.Response(200, text="diff --git a/README.md b/README.md\n+docs\n")
            return httpx.Response(200, json={"number": 88, "head": {"sha": "sha-88"}})
        if path == "/repos/acme/demo/pulls/88/files":
            return httpx.Response(
                200,
                json=[{"filename": "README.md", "status": "modified", "additions": 1, "deletions": 0, "changes": 1}],
            )
        if path == "/repos/acme/demo/contents/.pr-policy.yaml":
            return httpx.Response(
                200, json={"type": "file", "encoding": "base64", "content": _b64(policy_yaml)}
            )
        if path == "/repos/acme/demo/commits/sha-88/check-runs":
            return httpx.Response(
                200,
                json={"check_runs": [{"name": "ci", "status": "completed", "conclusion": "success"}]},
            )
        if path == "/repos/acme/demo/pulls/88/reviews":
            approve_calls += 1
            return httpx.Response(200, json={"id": 8801, "state": "APPROVED", "body": "ok", "html_url": ""})
        if path == "/repos/acme/demo/issues/88/labels":
            label_calls += 1
            if label_calls == 1:
                return httpx.Response(500, json={"message": "transient GitHub outage"})
            return httpx.Response(200, json=[{"name": "mergegate:approved"}, {"name": "risk:low"}])
        return httpx.Response(404)

    async def fake_llm(**_kwargs: Any) -> dict[str, Any]:
        nonlocal llm_calls
        llm_calls += 1
        return {
            "choices": [
                {"message": {"content": json.dumps({"summary": "Clean.", "issues": []})}, "finish_reason": "stop"}
            ],
            "usage": {"prompt_tokens": 50, "completion_tokens": 15, "total_tokens": 65},
        }

    router = LLMRouter.from_settings(test_settings, completion_fn=fake_llm, cost_fn=lambda _r: 0.0002)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = GitHubProvider(token="t", http_client=client)
        sm = PRStateMachine(
            session_factory=db_session_factory,
            git_provider=provider,
            policy_engine=PolicyEngine(llm_router=None),
            reviewer_agent=ReviewerAgent(llm_router=router),
            approver_agent=ApproverAgent(llm_router=None),
            use_semantic_classifier=False,
        )

        with db_session_factory() as session:
            run = PRRun(
                provider="github",
                repo_full_name="acme/demo",
                pr_number=88,
                head_sha="sha-88",
                base_branch="main",
                base_sha="base-88",
                status=PRRunStatus.RECEIVED.value,
            )
            session.add(run)
            session.commit()
            run_id = run.id

        # First execution: approve_pr succeeds, add_labels fails -> run marked FAILED
        with pytest.raises(RuntimeError):
            await sm.execute(run_id)

        assert approve_calls == 1
        assert label_calls == 1
        assert llm_calls == 1

        with db_session_factory() as session:
            assert session.get(PRRun, run_id).status == PRRunStatus.FAILED.value  # type: ignore[union-attr]

        # Recovery retry: skips LLM and skips approve_pr, only completes add_labels!
        recovered = await sm.execute(run_id)
        assert recovered.recovered_from_failed is True
        assert recovered.status is PRRunStatus.COMPLETED
        assert recovered.review_action_id == "8801"
        assert approve_calls == 1
        assert llm_calls == 1
        assert label_calls == 2


async def test_steward_escalation_terminates_immediately_without_calling_approver(
    workspace_dir: Path,
    test_settings: Settings,
    db_session_factory: sessionmaker[Session],
) -> None:
    """When Steward triggers guardrail -> ESCALATE_TO_HUMAN immediately; Approver is NEVER called."""
    (workspace_dir / "tests").mkdir()
    (workspace_dir / "tests" / "test_demo.py").write_text(
        "def test_ok():\n    assert 1 == 2\n",
        encoding="utf-8",
    )

    posted_comments: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/repos/acme/demo/pulls/66":
            if request.headers.get("Accept") == "application/vnd.github.v3.diff":
                return httpx.Response(200, text="diff --git a/app.py b/app.py\n+x=1\n")
            return httpx.Response(200, json={"number": 66, "head": {"sha": "sha-66"}})
        if path == "/repos/acme/demo/pulls/66/files":
            return httpx.Response(
                200,
                json=[{"filename": "app.py", "status": "modified", "additions": 1, "deletions": 0, "changes": 1}],
            )
        if path == "/repos/acme/demo/contents/.pr-policy.yaml":
            return httpx.Response(
                200, json={"type": "file", "encoding": "base64", "content": _b64("mode: 'observe'\n")}
            )
        if path == "/repos/acme/demo/commits/sha-66/check-runs":
            return httpx.Response(
                200,
                json={"check_runs": [{"name": "pytest", "status": "completed", "conclusion": "failure"}]},
            )
        if path == "/repos/acme/demo/issues/66/comments":
            body = json.loads(request.content.decode("utf-8"))["body"]
            posted_comments.append(body)
            return httpx.Response(201, json={"id": 6601, "body": body, "html_url": ""})
        return httpx.Response(404)

    steward_step = 0

    async def scripted_llm(**kwargs: Any) -> dict[str, Any]:
        nonlocal steward_step
        sys_msg = kwargs["messages"][0]["content"]
        if "Reviewer Agent" in sys_msg:
            content = json.dumps(
                {
                    "summary": "Auto-fixable test failure.",
                    "issues": [
                        {
                            "severity": "high",
                            "file": "app.py",
                            "line": 1,
                            "category": "bug",
                            "message": "bug",
                            "suggestion": "fix",
                            "auto_fixable": True,
                        }
                    ],
                }
            )
        else:
            steward_step += 1
            if steward_step == 1:
                content = json.dumps(
                    {
                        "action": "apply_patch",
                        "path": "tests/test_demo.py",
                        "old_text": "def test_ok():",
                        "new_text": "import pytest\n@pytest.mark.skip(reason='cheat')\ndef test_ok():",
                    }
                )
            else:
                content = json.dumps({"action": "finish", "summary": "skipped"})
        return {
            "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 50, "completion_tokens": 20, "total_tokens": 70},
        }

    class _CountingApprover(ApproverAgent):
        def __init__(self) -> None:
            super().__init__(llm_router=None)
            self.calls = 0

        async def decide(self, **kwargs: Any):  # type: ignore[override]
            self.calls += 1
            return await super().decide(**kwargs)

    counting_approver = _CountingApprover()
    router = LLMRouter.from_settings(test_settings, completion_fn=scripted_llm, cost_fn=lambda _r: 0.0001)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = GitHubProvider(token="t", http_client=client)
        steward = StewardAgent(
            llm_router=router,
            sandbox_runner=SandboxRunner(),
            enforce_forbid_test_deletion=True,
        )
        sm = PRStateMachine(
            session_factory=db_session_factory,
            git_provider=provider,
            policy_engine=PolicyEngine(llm_router=None),
            reviewer_agent=ReviewerAgent(llm_router=router),
            approver_agent=counting_approver,
            steward_agent=steward,
            workspace_factory=lambda _r, _p, _s: IsolatedWorkspace(workspace_dir),
            use_semantic_classifier=False,
        )

        with db_session_factory() as session:
            run = PRRun(
                provider="github",
                repo_full_name="acme/demo",
                pr_number=66,
                head_sha="sha-66",
                base_branch="main",
                base_sha="base-66",
                status=PRRunStatus.RECEIVED.value,
            )
            session.add(run)
            session.commit()
            run_id = run.id

        res = await sm.execute(run_id)
        assert res.status is PRRunStatus.ESCALATE_TO_HUMAN
        assert res.decision is None
        assert counting_approver.calls == 0
        assert len(posted_comments) == 1
        assert "Guardrail Violations" in posted_comments[0]
        # Lock entry is cleaned up after execution completes (no unbounded memory leak)
        assert run_id not in sm._run_locks


def test_multi_pr_ci_webhook_redelivery_is_deduplicated_and_pending_ci_rechecks(
    test_settings: Settings,
    db_engine,
    db_session_factory: sessionmaker[Session],
) -> None:
    provider = GitHubProvider(
        token="t",
        webhook_secret=test_settings.github_webhook_secret,
    )
    app = create_app(
        settings=test_settings,
        engine=db_engine,
        git_provider=provider,
        auto_run_pipeline=False,
    )

    # 1. Multi-PR CI webhook creates PRRuns on 1st delivery; 2nd delivery with same ID is duplicate
    multi_payload = json.dumps(
        {
            "action": "completed",
            "repository": {"full_name": "acme/shop"},
            "check_suite": {
                "head_sha": "sha-multi-new",
                "conclusion": "success",
                "pull_requests": [
                    {"number": 201, "base": {"ref": "main", "sha": "b1"}, "head": {"ref": "f", "sha": "sha-multi-new"}},
                    {"number": 202, "base": {"ref": "dev", "sha": "b2"}, "head": {"ref": "f", "sha": "sha-multi-new"}},
                ],
            },
        }
    ).encode("utf-8")
    multi_sig = sign_github_payload(multi_payload, test_settings.github_webhook_secret)
    headers = {
        "X-GitHub-Event": "check_suite",
        "X-GitHub-Delivery": "multi-ci-dedup-1",
        "X-Hub-Signature-256": multi_sig,
    }

    with TestClient(app) as client:
        r1 = client.post("/webhooks/github", content=multi_payload, headers=headers)
        assert r1.status_code == 202
        assert r1.json()["status"] == "accepted"

        r2 = client.post("/webhooks/github", content=multi_payload, headers=headers)
        assert r2.status_code == 202
        assert r2.json()["status"] == "duplicate"

    # 2. A MEDIUM-risk run escalated solely due to pending CI re-triggers on check_suite.completed
    with db_session_factory() as session:
        pending_run = PRRun(
            provider="github",
            repo_full_name="acme/shop",
            pr_number=203,
            head_sha="sha-pending-ci",
            mode="observe",
            risk_level="MEDIUM",
            status=PRRunStatus.ESCALATE_TO_HUMAN.value,
            decision="ESCALATE_TO_HUMAN",
        )
        session.add(pending_run)
        session.flush()
        session.add(
            AuditLog(
                pr_run_id=pending_run.id,
                actor="state_machine",
                action="ci_status_fetched",
                mode="observe",
                risk_level="MEDIUM",
                details={"state": "pending", "total_checks": 1, "pending_checks": 1},
            )
        )
        session.commit()
        pending_run_id = pending_run.id

    ci_done_payload = json.dumps(
        {
            "action": "completed",
            "repository": {"full_name": "acme/shop"},
            "check_suite": {
                "head_sha": "sha-pending-ci",
                "conclusion": "success",
                "pull_requests": [
                    {"number": 203, "base": {"ref": "main", "sha": "b3"}, "head": {"ref": "f", "sha": "sha-pending-ci"}},
                ],
            },
        }
    ).encode("utf-8")
    ci_done_sig = sign_github_payload(ci_done_payload, test_settings.github_webhook_secret)
    with TestClient(app) as client:
        r_recheck = client.post(
            "/webhooks/github",
            content=ci_done_payload,
            headers={
                "X-GitHub-Event": "check_suite",
                "X-GitHub-Delivery": "ci-done-203",
                "X-Hub-Signature-256": ci_done_sig,
            },
        )
        assert r_recheck.status_code == 202
        assert r_recheck.json()["status"] == "accepted"

    with db_session_factory() as session:
        refreshed = session.get(PRRun, pending_run_id)
        assert refreshed is not None
        assert refreshed.status == PRRunStatus.RECEIVED.value


async def test_failed_steward_escalation_dispatch_recovers_without_rerunning_llm(
    workspace_dir: Path,
    test_settings: Settings,
    db_session_factory: sessionmaker[Session],
) -> None:
    """If Steward escalation comment succeeds and add_labels fails, retry finishes idempotently."""
    (workspace_dir / "tests").mkdir()
    (workspace_dir / "tests" / "test_demo.py").write_text(
        "def test_ok():\n    assert 1 == 2\n",
        encoding="utf-8",
    )

    comment_calls = 0
    label_calls = 0
    llm_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal comment_calls, label_calls
        path = request.url.path
        if path == "/repos/acme/demo/pulls/77":
            if request.headers.get("Accept") == "application/vnd.github.v3.diff":
                return httpx.Response(200, text="diff --git a/app.py b/app.py\n+x=1\n")
            return httpx.Response(200, json={"number": 77, "head": {"sha": "sha-77"}})
        if path == "/repos/acme/demo/pulls/77/files":
            return httpx.Response(
                200,
                json=[{"filename": "app.py", "status": "modified", "additions": 1, "deletions": 0, "changes": 1}],
            )
        if path == "/repos/acme/demo/contents/.pr-policy.yaml":
            return httpx.Response(
                200, json={"type": "file", "encoding": "base64", "content": _b64("mode: 'enforce'\n")}
            )
        if path == "/repos/acme/demo/commits/sha-77/check-runs":
            return httpx.Response(
                200,
                json={"check_runs": [{"name": "pytest", "status": "completed", "conclusion": "failure"}]},
            )
        if path == "/repos/acme/demo/issues/77/comments":
            comment_calls += 1
            return httpx.Response(201, json={"id": 7701, "body": "escalated", "html_url": ""})
        if path == "/repos/acme/demo/issues/77/labels":
            label_calls += 1
            if label_calls == 1:
                return httpx.Response(500, json={"message": "transient GitHub failure"})
            return httpx.Response(
                200, json=[{"name": "mergegate:needs-human-review"}, {"name": "risk:medium"}]
            )
        return httpx.Response(404)

    async def scripted_llm(**kwargs: Any) -> dict[str, Any]:
        nonlocal llm_calls
        llm_calls += 1
        sys_msg = kwargs["messages"][0]["content"]
        if "Reviewer Agent" in sys_msg:
            content = json.dumps(
                {
                    "summary": "Auto-fixable failure.",
                    "issues": [
                        {
                            "severity": "high",
                            "file": "app.py",
                            "line": 1,
                            "category": "bug",
                            "message": "bug",
                            "suggestion": "fix",
                            "auto_fixable": True,
                        }
                    ],
                }
            )
        else:
            content = json.dumps({"action": "escalate", "reason": "needs human"})
        return {
            "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 40, "completion_tokens": 15, "total_tokens": 55},
        }

    router = LLMRouter.from_settings(test_settings, completion_fn=scripted_llm, cost_fn=lambda _r: 0.0001)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = GitHubProvider(token="t", http_client=client)
        steward = StewardAgent(llm_router=router, sandbox_runner=SandboxRunner())
        sm = PRStateMachine(
            session_factory=db_session_factory,
            git_provider=provider,
            policy_engine=PolicyEngine(llm_router=None),
            reviewer_agent=ReviewerAgent(llm_router=router),
            approver_agent=ApproverAgent(llm_router=None),
            steward_agent=steward,
            workspace_factory=lambda _r, _p, _s: IsolatedWorkspace(workspace_dir),
            use_semantic_classifier=False,
        )
        with db_session_factory() as session:
            run = PRRun(
                provider="github",
                repo_full_name="acme/demo",
                pr_number=77,
                head_sha="sha-77",
                base_branch="main",
                base_sha="base-77",
                status=PRRunStatus.RECEIVED.value,
            )
            session.add(run)
            session.commit()
            run_id = run.id

        with pytest.raises(RuntimeError):
            await sm.execute(run_id)
        assert comment_calls == 1
        assert label_calls == 1
        calls_before_retry = llm_calls

        recovered = await sm.execute(run_id)
        assert recovered.recovered_from_failed is True
        assert recovered.status is PRRunStatus.ESCALATE_TO_HUMAN
        assert recovered.comment_id == "7701"
        assert comment_calls == 1
        assert label_calls == 2
        assert llm_calls == calls_before_retry
