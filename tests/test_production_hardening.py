from __future__ import annotations

import asyncio
import base64
import io
import json
import subprocess
import sys
import tarfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.agents.approver import ApproverAgent
from app.agents.reviewer import ReviewerAgent, ReviewIssue
from app.agents.steward import StewardAgent, WorkspaceSecurityError
from app.config import Settings
from app.core.llm_router import LLMRouter
from app.core.sandbox import SandboxRunner
from app.core.state_machine import (
    ExternalActionNeedsReconciliationError,
    PRStateMachine,
)
from app.core.workspace_factory import (
    GitProviderWorkspaceFactory,
    WorkspaceMaterializationError,
    safe_extract_tarball,
)
from app.db.models import ExternalAction, PRRun, PRRunStatus
from app.db.session import create_db_engine, create_session_factory, init_db
from app.policy.engine import PolicyEngine
from app.policy.schema import PRPolicy
from app.providers.github import GitHubProvider


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def _build_tar_gz(entries: list[tuple[str, bytes | None, int | None, str | None]]) -> bytes:
    """Build a tar.gz archive supporting regular files, symlinks, and arbitrary member paths."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data, entry_type, linkname in entries:
            info = tarfile.TarInfo(name=name)
            if entry_type is not None:
                info.type = entry_type
            if linkname is not None:
                info.linkname = linkname
            if data is not None:
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
            else:
                tf.addfile(info)
    return buf.getvalue()


def test_safe_extract_tarball_blocks_traversal_symlinks_and_bombs(workspace_dir: Path) -> None:
    # 1. Path traversal rejected
    traversal_tar = _build_tar_gz([("repo-sha/../../evil.txt", b"pwn", None, None)])
    with pytest.raises(WorkspaceSecurityError):
        safe_extract_tarball(traversal_tar, workspace_dir / "t1")

    # 2. Symlink rejected
    symlink_tar = _build_tar_gz([("repo-sha/link.py", None, tarfile.SYMTYPE, "/etc/passwd")])
    with pytest.raises(WorkspaceSecurityError):
        safe_extract_tarball(symlink_tar, workspace_dir / "t2")

    # 3. Oversized archive rejected
    big_tar = _build_tar_gz([("repo-sha/big.txt", b"a" * 2048, None, None)])
    with pytest.raises(WorkspaceSecurityError):
        safe_extract_tarball(big_tar, workspace_dir / "t3", max_total_bytes=512)

    # 4. Excessive member count aborted incrementally during streaming iteration
    many_tar = _build_tar_gz([(f"repo-sha/f{i}.txt", b"x", None, None) for i in range(15)])
    with pytest.raises(WorkspaceSecurityError):
        safe_extract_tarball(many_tar, workspace_dir / "t4", max_files=5, max_members=10)


async def test_streaming_archive_download_enforces_compressed_byte_cap(
    workspace_dir: Path,
) -> None:
    oversized_bytes = b"\x1f\x8b" + (b"A" * 4096)

    def handler_content_length(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=oversized_bytes,
            headers={"Content-Length": str(len(oversized_bytes))},
        )

    def handler_chunked_no_header(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=oversized_bytes)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler_content_length)) as c1:
        factory1 = GitProviderWorkspaceFactory(
            git_provider=GitHubProvider(token="t", http_client=c1),
            max_compressed_bytes=1024,
            base_temp_dir=workspace_dir,
        )
        with pytest.raises(WorkspaceSecurityError, match="compressed limit"):
            await factory1("acme/demo", 1, "sha-big-1")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler_chunked_no_header)) as c2:
        factory2 = GitProviderWorkspaceFactory(
            git_provider=GitHubProvider(token="t", http_client=c2),
            max_compressed_bytes=1024,
            base_temp_dir=workspace_dir,
        )
        with pytest.raises(WorkspaceSecurityError, match="compressed limit"):
            await factory2("acme/demo", 2, "sha-big-2")


async def test_workspace_factory_fails_closed_when_archive_unavailable(
    workspace_dir: Path,
) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"message": "Not Found"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = GitHubProvider(token="t", http_client=client)
        factory = GitProviderWorkspaceFactory(git_provider=provider, base_temp_dir=workspace_dir)
        with pytest.raises(WorkspaceMaterializationError):
            await factory("acme/demo", 1, "missing-sha")


async def test_steward_verifies_changed_file_depending_on_unchanged_module_and_test(
    workspace_dir: Path,
    test_settings: Settings,
) -> None:
    """PR only changes app/pricing.py, which imports unchanged app/rates.py and is tested by unchanged tests/test_pricing.py."""
    archive = _build_tar_gz(
        [
            ("acme-shop-sha1/app/__init__.py", b"", None, None),
            ("acme-shop-sha1/app/rates.py", b"TAX_RATE = 2\n", None, None),
            (
                "acme-shop-sha1/app/pricing.py",
                b"from app.rates import TAX_RATE\ndef apply_tax(v: int) -> int:\n    return v - TAX_RATE\n",
                None,
                None,
            ),
            (
                "acme-shop-sha1/tests/test_pricing.py",
                (
                    b"import unittest\n"
                    b"from app.pricing import apply_tax\n"
                    b"class TestPricing(unittest.TestCase):\n"
                    b"    def test_apply_tax(self):\n"
                    b"        self.assertEqual(apply_tax(10), 20)\n"
                ),
                None,
                None,
            ),
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/acme/shop/tarball/sha-full-1":
            return httpx.Response(200, content=archive)
        return httpx.Response(404)

    class _LocalPythonExecContainer:
        """Simulates Docker container by running unittest inside the extracted workspace root."""

        id = "ctr-local-verify"

        def __init__(self, host_ws: str, argv: list[str]) -> None:
            py_argv = [sys.executable, *argv[1:]] if argv[0] in {"python", "python3"} else argv
            self._proc = subprocess.run(
                py_argv,
                cwd=host_ws,
                capture_output=True,
                timeout=15,
                check=False,
            )

        def wait(self, *, timeout: float | None = None) -> dict[str, Any]:
            return {"StatusCode": self._proc.returncode}

        def logs(self, *, stdout: bool = True, stderr: bool = True) -> bytes:
            if stdout and not stderr:
                return self._proc.stdout
            if stderr and not stdout:
                return self._proc.stderr
            return self._proc.stdout + self._proc.stderr

        def kill(self) -> None:
            return

        def remove(self, *, force: bool = True) -> None:
            return

    class _LocalDockerStub:
        def __init__(self) -> None:
            self.containers = self

        def run(self, _image: str, command: list[str], **kwargs: Any) -> _LocalPythonExecContainer:
            host_ws = next(iter(kwargs["volumes"].keys()))
            return _LocalPythonExecContainer(host_ws, command)

    steps = [
        {"action": "read_file", "path": "app/rates.py", "start_line": 1, "end_line": 20},
        {
            "action": "apply_patch",
            "path": "app/pricing.py",
            "old_text": "return v - TAX_RATE",
            "new_text": "return v * TAX_RATE",
        },
        {"action": "finish", "summary": "Fixed multiplication by TAX_RATE from unchanged app/rates.py."},
    ]

    async def scripted_llm(**_kwargs: Any) -> dict[str, Any]:
        action = steps.pop(0)
        return {
            "choices": [{"message": {"content": json.dumps(action)}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 60, "completion_tokens": 25, "total_tokens": 85},
        }

    router = LLMRouter.from_settings(test_settings, completion_fn=scripted_llm, cost_fn=lambda _r: 0.0002)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = GitHubProvider(token="t", http_client=client)
        factory = GitProviderWorkspaceFactory(git_provider=provider, base_temp_dir=workspace_dir)
        ws = await factory("acme/shop", 44, "sha-full-1")
        try:
            steward = StewardAgent(
                llm_router=router,
                sandbox_runner=SandboxRunner(docker_client=_LocalDockerStub()),
            )
            outcome = await steward.fix(
                workspace=ws,
                policy=PRPolicy(),
                issues=[
                    ReviewIssue(
                        severity="high",
                        file="app/pricing.py",
                        line=3,
                        category="bug",
                        message="Subtracts TAX_RATE instead of multiplying",
                        suggestion="Use v * TAX_RATE",
                        auto_fixable=True,
                    )
                ],
                verify_commands=[["python", "-m", "unittest", "discover", "-s", "tests"]],
            )
            assert outcome.status == "FIXED"
            assert outcome.verification_results[-1].succeeded is True
            assert outcome.exported_patch is not None
            assert "+    return v * TAX_RATE" in outcome.exported_patch
        finally:
            ws.cleanup()


async def test_cross_process_two_workers_atomic_idempotent_approve_and_labels(
    workspace_dir: Path,
    test_settings: Settings,
) -> None:
    """Two independent PRStateMachine instances (separate locks) racing on the same DB never duplicate remote actions."""
    db_file = workspace_dir / "shared_multi_worker.db"
    engine_w1 = create_db_engine(f"sqlite:///{db_file.as_posix()}")
    engine_w2 = create_db_engine(f"sqlite:///{db_file.as_posix()}")
    init_db(engine_w1)
    sf_w1 = create_session_factory(engine_w1)
    sf_w2 = create_session_factory(engine_w2)

    approve_calls = 0
    label_calls = 0

    async def slow_github_handler(request: httpx.Request) -> httpx.Response:
        nonlocal approve_calls, label_calls
        path = request.url.path
        if path == "/repos/acme/demo/pulls/77":
            if request.headers.get("Accept") == "application/vnd.github.v3.diff":
                return httpx.Response(200, text="diff --git a/README.md b/README.md\n+docs\n")
            return httpx.Response(200, json={"number": 77, "head": {"sha": "sha-77"}})
        if path == "/repos/acme/demo/pulls/77/files":
            return httpx.Response(
                200,
                json=[{"filename": "README.md", "status": "modified", "additions": 1, "deletions": 0, "changes": 1}],
            )
        if path == "/repos/acme/demo/contents/.pr-policy.yaml":
            return httpx.Response(
                200, json={"type": "file", "encoding": "base64", "content": _b64("mode: 'enforce'\n")}
            )
        if path == "/repos/acme/demo/commits/sha-77/check-runs":
            return httpx.Response(
                200,
                json={"check_runs": [{"name": "ci", "status": "completed", "conclusion": "success"}]},
            )
        if path == "/repos/acme/demo/pulls/77/reviews":
            approve_calls += 1
            await asyncio.sleep(0.08)  # Keep claim IN_PROGRESS while Worker 2 races!
            return httpx.Response(200, json={"id": 7701, "state": "APPROVED", "body": "ok", "html_url": ""})
        if path == "/repos/acme/demo/issues/77/labels":
            label_calls += 1
            await asyncio.sleep(0.04)
            return httpx.Response(200, json=[{"name": "mergegate:approved"}, {"name": "risk:low"}])
        return httpx.Response(404)

    async def clean_llm(**_kwargs: Any) -> dict[str, Any]:
        await asyncio.sleep(0.02)
        return {
            "choices": [
                {"message": {"content": json.dumps({"summary": "Clean docs.", "issues": []})}, "finish_reason": "stop"}
            ],
            "usage": {"prompt_tokens": 40, "completion_tokens": 12, "total_tokens": 52},
        }

    with sf_w1() as session:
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

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(slow_github_handler)) as client1,
        httpx.AsyncClient(transport=httpx.MockTransport(slow_github_handler)) as client2,
    ):
        router1 = LLMRouter.from_settings(test_settings, completion_fn=clean_llm, cost_fn=lambda _r: 0.0001)
        router2 = LLMRouter.from_settings(test_settings, completion_fn=clean_llm, cost_fn=lambda _r: 0.0001)

        worker_1 = PRStateMachine(
            session_factory=sf_w1,
            git_provider=GitHubProvider(token="t", http_client=client1),
            policy_engine=PolicyEngine(llm_router=None),
            reviewer_agent=ReviewerAgent(llm_router=router1),
            approver_agent=ApproverAgent(llm_router=None),
            use_semantic_classifier=False,
        )
        worker_2 = PRStateMachine(
            session_factory=sf_w2,
            git_provider=GitHubProvider(token="t", http_client=client2),
            policy_engine=PolicyEngine(llm_router=None),
            reviewer_agent=ReviewerAgent(llm_router=router2),
            approver_agent=ApproverAgent(llm_router=None),
            use_semantic_classifier=False,
        )

        res1, res2 = await asyncio.gather(worker_1.execute(run_id), worker_2.execute(run_id))

        assert approve_calls == 1
        assert label_calls == 1
        assert res1.status is PRRunStatus.COMPLETED
        assert res2.status is PRRunStatus.COMPLETED
        assert res1.review_action_id == "7701"
        assert res2.review_action_id == "7701"

    with sf_w1() as session:
        actions = session.scalars(
            select(ExternalAction).where(ExternalAction.pr_run_id == run_id)
        ).all()
        assert len(actions) == 2
        assert all(a.status == "SUCCEEDED" for a in actions)

    engine_w1.dispose()
    engine_w2.dispose()


async def test_stale_external_action_reconciles_remote_marker_without_duplicating(
    test_settings: Settings,
    db_session_factory,
) -> None:
    """If a crashed worker left a stale IN_PROGRESS row AND remote marker already exists, reconcile to SUCCEEDED without re-executing."""
    with db_session_factory() as session:
        run = PRRun(
            provider="github",
            repo_full_name="acme/demo",
            pr_number=91,
            head_sha="sha-91",
            status=PRRunStatus.DECIDING.value,
        )
        session.add(run)
        session.flush()
        run_id = run.id
        action_key = f"{run_id}:enforce_approve"
        marker = f"<!-- mergegate:idempotency-key:{action_key} -->"
        session.add(
            ExternalAction(
                action_key=action_key,
                pr_run_id=run_id,
                action_type="approve_pr",
                status="IN_PROGRESS",
                claimed_at=datetime.now(UTC) - timedelta(seconds=300),
                updated_at=datetime.now(UTC) - timedelta(seconds=300),
            )
        )
        session.commit()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/acme/demo/pulls/91/reviews" and request.method == "GET":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 9100,
                        "state": "APPROVED",
                        "body": f"LGTM\n{marker}",
                        "html_url": "https://github.com/acme/demo/pull/91#pullrequestreview-9100",
                    }
                ],
            )
        return httpx.Response(404)

    duplicate_calls = 0

    async def should_not_duplicate() -> dict[str, Any]:
        nonlocal duplicate_calls
        duplicate_calls += 1
        return {"remote_id": "duplicate"}

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        sm = PRStateMachine(
            session_factory=db_session_factory,
            git_provider=GitHubProvider(token="t", http_client=client),
            policy_engine=PolicyEngine(llm_router=None),
            reviewer_agent=ReviewerAgent(llm_router=LLMRouter.from_settings(test_settings)),
            approver_agent=ApproverAgent(llm_router=None),
            action_stale_lease_seconds=60.0,
        )
        details = await sm._execute_idempotent_action(
            pr_run_id=run_id,
            mode="enforce",
            risk_level="LOW",
            decision="AUTO_APPROVE",
            action_key=action_key,
            action_type="approve_pr",
            fn=should_not_duplicate,
            reconcile_fn=lambda: sm._find_review_dict("acme/demo", 91, marker),
        )
        assert duplicate_calls == 0
        assert details["remote_id"] == "9100"
        assert details["reconciled"] is True

    with db_session_factory() as session:
        action_row = session.scalar(
            select(ExternalAction).where(ExternalAction.action_key == action_key)
        )
        assert action_row is not None
        assert action_row.status == "SUCCEEDED"
        assert action_row.remote_id == "9100"


async def test_stale_external_action_unconfirmed_remotely_marks_manual_reconciliation(
    test_settings: Settings,
    db_session_factory,
) -> None:
    """If remote state cannot be confirmed after worker crash, mark NEEDS_MANUAL_RECONCILIATION instead of blindly retrying."""
    with db_session_factory() as session:
        run = PRRun(
            provider="github",
            repo_full_name="acme/demo",
            pr_number=92,
            head_sha="sha-92",
            status=PRRunStatus.DECIDING.value,
        )
        session.add(run)
        session.flush()
        run_id = run.id
        action_key = f"{run_id}:enforce_approve"
        marker = f"<!-- mergegate:idempotency-key:{action_key} -->"
        session.add(
            ExternalAction(
                action_key=action_key,
                pr_run_id=run_id,
                action_type="approve_pr",
                status="IN_PROGRESS",
                claimed_at=datetime.now(UTC) - timedelta(seconds=300),
                updated_at=datetime.now(UTC) - timedelta(seconds=300),
            )
        )
        session.commit()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/acme/demo/pulls/92/reviews" and request.method == "GET":
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    blind_retry_calls = 0

    async def should_not_blindly_retry() -> dict[str, Any]:
        nonlocal blind_retry_calls
        blind_retry_calls += 1
        return {"remote_id": "dup"}

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        sm = PRStateMachine(
            session_factory=db_session_factory,
            git_provider=GitHubProvider(token="t", http_client=client),
            policy_engine=PolicyEngine(llm_router=None),
            reviewer_agent=ReviewerAgent(llm_router=LLMRouter.from_settings(test_settings)),
            approver_agent=ApproverAgent(llm_router=None),
            action_stale_lease_seconds=60.0,
        )
        with pytest.raises(ExternalActionNeedsReconciliationError):
            await sm._execute_idempotent_action(
                pr_run_id=run_id,
                mode="enforce",
                risk_level="LOW",
                decision="AUTO_APPROVE",
                action_key=action_key,
                action_type="approve_pr",
                fn=should_not_blindly_retry,
                reconcile_fn=lambda: sm._find_review_dict("acme/demo", 92, marker),
            )
        assert blind_retry_calls == 0

    with db_session_factory() as session:
        action_row = session.scalar(
            select(ExternalAction).where(ExternalAction.action_key == action_key)
        )
        assert action_row is not None
        assert action_row.status == "NEEDS_MANUAL_RECONCILIATION"
