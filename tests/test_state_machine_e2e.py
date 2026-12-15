from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.agents.approver import ApproverAgent
from app.agents.reviewer import ReviewerAgent
from app.agents.steward import IsolatedWorkspace, StewardAgent
from app.config import Settings
from app.core.llm_router import LLMRouter
from app.core.sandbox import SandboxRunner
from app.core.state_machine import PRStateMachine
from app.db.models import AuditLog, PRRun, PRRunStatus, RiskLevel
from app.main import create_app
from app.policy.engine import PolicyEngine
from app.providers.github import GitHubProvider
from tests.conftest import build_github_pr_payload, sign_github_payload


def _encode_yaml(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


class _PassContainer:
    id = "ctr-sm-1"

    def wait(self, *, timeout: float | None = None) -> dict[str, Any]:
        return {"StatusCode": 0}

    def logs(self, *, stdout: bool = True, stderr: bool = True) -> bytes:
        return b"1 passed\n" if stdout and not stderr else b""

    def kill(self) -> None:
        return

    def remove(self, *, force: bool = True) -> None:
        return


class _PassDockerClient:
    def __init__(self) -> None:
        self.containers = self

    def run(self, _image: str, _command: list[str], **_kwargs: Any) -> _PassContainer:
        return _PassContainer()


def test_state_machine_observe_vs_enforce_via_webhook(
    test_settings: Settings,
    db_engine,
    db_session_factory: sessionmaker[Session],
) -> None:
    actions_log: list[str] = []

    def make_handler(policy_mode: str, filename: str, pr_num: int, head_sha: str):
        policy_yaml = (
            f"version: '1.0'\n"
            f"mode: '{policy_mode}'\n"
            f"approvals:\n"
            f"  auto_approve_low_risk: true\n"
            f"  auto_approve_medium_risk: true\n"
            f"  require_ci_pass_for_auto_approve: true\n"
            f"  require_human_on_high_risk: true\n"
        )
        encoded = _encode_yaml(policy_yaml)

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path == f"/repos/acme/mergegate-demo/pulls/{pr_num}":
                if request.headers.get("Accept") == "application/vnd.github.v3.diff":
                    return httpx.Response(200, text=f"diff --git a/{filename} b/{filename}\n+ok\n")
                return httpx.Response(200, json={"number": pr_num, "head": {"sha": head_sha}})
            if path == f"/repos/acme/mergegate-demo/pulls/{pr_num}/files":
                return httpx.Response(
                    200,
                    json=[
                        {
                            "filename": filename,
                            "status": "modified",
                            "additions": 3,
                            "deletions": 1,
                            "changes": 4,
                        }
                    ],
                )
            if path == "/repos/acme/mergegate-demo/contents/.pr-policy.yaml":
                return httpx.Response(
                    200, json={"type": "file", "encoding": "base64", "content": encoded}
                )
            if path == f"/repos/acme/mergegate-demo/commits/{head_sha}/check-runs":
                return httpx.Response(
                    200,
                    json={"check_runs": [{"name": "ci", "status": "completed", "conclusion": "success"}]},
                )
            if path == f"/repos/acme/mergegate-demo/issues/{pr_num}/comments":
                actions_log.append(f"comment:{pr_num}")
                return httpx.Response(201, json={"id": 100 + pr_num, "body": "ok", "html_url": ""})
            if path == f"/repos/acme/mergegate-demo/pulls/{pr_num}/reviews":
                payload = json.loads(request.content.decode("utf-8"))
                actions_log.append(f"review:{payload['event']}:{pr_num}")
                return httpx.Response(
                    200, json={"id": 200 + pr_num, "state": payload["event"], "body": "ok", "html_url": ""}
                )
            if path == f"/repos/acme/mergegate-demo/issues/{pr_num}/labels":
                payload = json.loads(request.content.decode("utf-8"))
                actions_log.append(f"labels:{','.join(payload['labels'])}:{pr_num}")
                return httpx.Response(200, json=[{"name": lbl} for lbl in payload["labels"]])
            return httpx.Response(404)

        return handler

    async def clean_llm(**kwargs: Any) -> dict[str, Any]:
        sys_msg = kwargs["messages"][0]["content"]
        if "Reviewer Agent" in sys_msg:
            content = json.dumps({"summary": "Looks clean.", "issues": []})
        else:
            content = json.dumps(
                {
                    "summary": "High risk payment path requires manual sign-off.",
                    "human_review_checklist": [
                        {
                            "area": "Payment Safety",
                            "question": "Verify refund idempotency.",
                            "risk_reason": "Payment directory modified",
                            "files": ["payment/checkout.py"],
                        }
                    ],
                }
            )
        return {
            "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 60, "completion_tokens": 20, "total_tokens": 80},
        }

    router = LLMRouter.from_settings(test_settings, completion_fn=clean_llm, cost_fn=lambda _r: 0.0005)

    # Case 1: observe mode + LOW risk -> ONLY posts comment (no approve_pr, no labels)
    provider_obs = GitHubProvider(
        token="t",
        webhook_secret=test_settings.github_webhook_secret,
        http_client=httpx.AsyncClient(
            transport=httpx.MockTransport(make_handler("observe", "README.md", 1, "sha-obs-1"))
        ),
    )
    app_obs = create_app(
        settings=test_settings,
        engine=db_engine,
        git_provider=provider_obs,
        llm_router=router,
        use_semantic_classifier=False,
    )
    payload_1 = build_github_pr_payload(pr_number=1, head_sha="sha-obs-1", title="Fix README")
    sig_1 = sign_github_payload(payload_1, test_settings.github_webhook_secret)
    with TestClient(app_obs) as client:
        r1 = client.post(
            "/webhooks/github",
            content=payload_1,
            headers={
                "X-GitHub-Event": "pull_request",
                "X-GitHub-Delivery": "sm-obs-1",
                "X-Hub-Signature-256": sig_1,
            },
        )
        run1 = client.get(f"/api/v1/runs/{r1.json()['pr_run_id']}").json()
        assert run1["status"] == PRRunStatus.COMPLETED.value
        assert run1["decision"] == "AUTO_APPROVE"
        assert run1["mode"] == "observe"

    assert actions_log == ["comment:1"]

    # Case 2: enforce mode + MEDIUM risk -> calls approve_pr + add_labels
    actions_log.clear()
    provider_enf = GitHubProvider(
        token="t",
        webhook_secret=test_settings.github_webhook_secret,
        http_client=httpx.AsyncClient(
            transport=httpx.MockTransport(
                make_handler("enforce", "app/services/cache.py", 2, "sha-enf-2")
            )
        ),
    )
    app_enf = create_app(
        settings=test_settings,
        engine=db_engine,
        git_provider=provider_enf,
        llm_router=router,
        use_semantic_classifier=False,
    )
    payload_2 = build_github_pr_payload(pr_number=2, head_sha="sha-enf-2", title="Optimize cache")
    sig_2 = sign_github_payload(payload_2, test_settings.github_webhook_secret)
    with TestClient(app_enf) as client:
        r2 = client.post(
            "/webhooks/github",
            content=payload_2,
            headers={
                "X-GitHub-Event": "pull_request",
                "X-GitHub-Delivery": "sm-enf-2",
                "X-Hub-Signature-256": sig_2,
            },
        )
        run2 = client.get(f"/api/v1/runs/{r2.json()['pr_run_id']}").json()
        assert run2["status"] == PRRunStatus.COMPLETED.value
        assert run2["risk_level"] == RiskLevel.MEDIUM.value
        assert run2["decision"] == "AUTO_APPROVE"

    assert actions_log == ["review:APPROVE:2", "labels:mergegate:approved,risk:medium:2"]

    # Case 3: enforce mode + HIGH risk payment PR -> ESCALATE_TO_HUMAN, never APPROVE, CI webhook deduped
    actions_log.clear()
    provider_high = GitHubProvider(
        token="t",
        webhook_secret=test_settings.github_webhook_secret,
        http_client=httpx.AsyncClient(
            transport=httpx.MockTransport(
                make_handler("enforce", "payment/checkout.py", 3, "sha-high-3")
            )
        ),
    )
    app_high = create_app(
        settings=test_settings,
        engine=db_engine,
        git_provider=provider_high,
        llm_router=router,
        use_semantic_classifier=False,
    )
    payload_3 = build_github_pr_payload(pr_number=3, head_sha="sha-high-3", title="Update checkout")
    sig_3 = sign_github_payload(payload_3, test_settings.github_webhook_secret)
    with TestClient(app_high) as client:
        r3 = client.post(
            "/webhooks/github",
            content=payload_3,
            headers={
                "X-GitHub-Event": "pull_request",
                "X-GitHub-Delivery": "sm-high-3",
                "X-Hub-Signature-256": sig_3,
            },
        )
        run3_id = r3.json()["pr_run_id"]
        run3 = client.get(f"/api/v1/runs/{run3_id}").json()
        assert run3["status"] == PRRunStatus.ESCALATE_TO_HUMAN.value
        assert run3["risk_level"] == RiskLevel.HIGH.value
        assert run3["decision"] == "ESCALATE_TO_HUMAN"

        # Subsequent check_suite webhook on already-escalated run is recorded but does not re-run
        ci_payload = json.dumps(
            {
                "action": "completed",
                "repository": {"full_name": "acme/mergegate-demo"},
                "check_suite": {
                    "head_sha": "sha-high-3",
                    "conclusion": "success",
                    "pull_requests": [
                        {
                            "number": 3,
                            "base": {"ref": "main", "sha": "base000sha111"},
                            "head": {"ref": "feat/x", "sha": "sha-high-3"},
                        }
                    ],
                },
            }
        ).encode("utf-8")
        ci_sig = sign_github_payload(ci_payload, test_settings.github_webhook_secret)
        r_ci = client.post(
            "/webhooks/github",
            content=ci_payload,
            headers={
                "X-GitHub-Event": "check_suite",
                "X-GitHub-Delivery": "ci-after-high-3",
                "X-Hub-Signature-256": ci_sig,
            },
        )
        assert r_ci.json()["status"] == "duplicate"
        assert r_ci.json()["reason"] == "run_already_terminal"

    assert actions_log == ["comment:3", "labels:mergegate:needs-human-review,risk:high:3"]
    with db_session_factory() as session:
        ci_audits = (
            session.query(AuditLog)
            .filter_by(pr_run_id=run3_id, action="ci_event_received")
            .all()
        )
        assert len(ci_audits) == 1


async def test_state_machine_full_steward_loop_and_budget_breaker(
    workspace_dir: Path,
    test_settings: Settings,
    db_session_factory: sessionmaker[Session],
) -> None:
    (workspace_dir / "app").mkdir()
    (workspace_dir / "app" / "calc.py").write_text("def inc(x): return x - 1\n", encoding="utf-8")

    policy_yaml = "version: '1.0'\nmode: 'enforce'\n"
    encoded_policy = _encode_yaml(policy_yaml)
    approved_calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/repos/acme/demo/pulls/55":
            if request.headers.get("Accept") == "application/vnd.github.v3.diff":
                return httpx.Response(200, text="diff --git a/app/calc.py b/app/calc.py\n+def inc(x): return x - 1\n")
            return httpx.Response(200, json={"number": 55, "head": {"sha": "sha-55"}})
        if path == "/repos/acme/demo/pulls/55/files":
            return httpx.Response(
                200,
                json=[{"filename": "app/calc.py", "status": "modified", "additions": 1, "deletions": 0, "changes": 1}],
            )
        if path == "/repos/acme/demo/contents/.pr-policy.yaml":
            return httpx.Response(
                200, json={"type": "file", "encoding": "base64", "content": encoded_policy}
            )
        if path == "/repos/acme/demo/commits/sha-55/check-runs":
            return httpx.Response(
                200,
                json={"check_runs": [{"name": "pytest", "status": "completed", "conclusion": "failure"}]},
            )
        if path == "/repos/acme/demo/pulls/55/reviews":
            approved_calls.append(55)
            return httpx.Response(200, json={"id": 900, "state": "APPROVED", "body": "ok", "html_url": ""})
        if path == "/repos/acme/demo/issues/55/labels":
            return httpx.Response(200, json=[{"name": "mergegate:approved"}])
        return httpx.Response(404)

    review_call_num = 0
    steward_step_num = 0

    async def scripted_llm(**kwargs: Any) -> dict[str, Any]:
        nonlocal review_call_num, steward_step_num
        sys_msg = kwargs["messages"][0]["content"]
        if "Reviewer Agent" in sys_msg:
            review_call_num += 1
            if review_call_num == 1:
                content = json.dumps(
                    {
                        "summary": "Off-by-one bug in inc().",
                        "issues": [
                            {
                                "severity": "high",
                                "file": "app/calc.py",
                                "line": 1,
                                "category": "bug",
                                "message": "Subtracts 1 instead of adding 1",
                                "suggestion": "Change x - 1 to x + 1",
                                "auto_fixable": True,
                            }
                        ],
                    }
                )
            else:
                content = json.dumps({"summary": "Fix verified cleanly.", "issues": []})
        else:
            steward_step_num += 1
            if steward_step_num == 1:
                content = json.dumps(
                    {
                        "action": "apply_patch",
                        "path": "app/calc.py",
                        "old_text": "return x - 1",
                        "new_text": "return x + 1",
                    }
                )
            else:
                content = json.dumps({"action": "finish", "summary": "Fixed inc()."})

        return {
            "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 70, "completion_tokens": 25, "total_tokens": 95},
        }

    router = LLMRouter.from_settings(test_settings, completion_fn=scripted_llm, cost_fn=lambda _r: 0.0004)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = GitHubProvider(token="t", http_client=client)
        steward = StewardAgent(
            llm_router=router,
            sandbox_runner=SandboxRunner(docker_client=_PassDockerClient()),
        )
        sm = PRStateMachine(
            session_factory=db_session_factory,
            git_provider=provider,
            policy_engine=PolicyEngine(llm_router=None),
            reviewer_agent=ReviewerAgent(llm_router=router),
            approver_agent=ApproverAgent(llm_router=router),
            steward_agent=steward,
            workspace_factory=lambda _repo, _pr, _sha: IsolatedWorkspace(workspace_dir),
            verify_commands=[["pytest", "-q"]],
            use_semantic_classifier=False,
        )

        with db_session_factory() as session:
            run = PRRun(
                provider="github",
                repo_full_name="acme/demo",
                pr_number=55,
                head_sha="sha-55",
                base_branch="main",
                base_sha="base-55",
                status=PRRunStatus.RECEIVED.value,
            )
            session.add(run)
            session.commit()
            run_id = run.id

        result = await sm.execute(run_id)
        assert result.status is PRRunStatus.COMPLETED
        assert result.steward_outcome is not None
        assert result.steward_outcome.status == "FIXED"
        assert result.decision is not None
        assert result.decision.decision == "AUTO_APPROVE"
        assert approved_calls == [55]
        assert review_call_num == 2

        # Re-executing completed run is safely skipped (idempotent terminal guard)
        second = await sm.execute(run_id)
        assert second.skipped is True
