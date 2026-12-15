from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.orm import Session, sessionmaker

from app.agents.reviewer import ReviewIssue
from app.agents.steward import (
    IsolatedWorkspace,
    StewardAgent,
    WorkspaceSecurityError,
)
from app.config import Settings
from app.core.llm_router import LLMRouter
from app.core.sandbox import SandboxRunner
from app.core.steward_service import StewardRunService
from app.db.models import AgentTrace, AuditLog, PRRun, PRRunStatus
from app.policy.schema import PRPolicy


class _ScriptedContainer:
    def __init__(self, exit_code: int = 0, stdout: bytes = b"ok\n", stderr: bytes = b"") -> None:
        self.id = "ctr-steward-test"
        self._exit_code = exit_code
        self._stdout = stdout
        self._stderr = stderr

    def wait(self, *, timeout: float | None = None) -> dict[str, Any]:
        return {"StatusCode": self._exit_code}

    def logs(self, *, stdout: bool = True, stderr: bool = True) -> bytes:
        return self._stdout if stdout and not stderr else self._stderr

    def kill(self) -> None:
        return

    def remove(self, *, force: bool = True) -> None:
        return


class _ScriptedDockerClient:
    def __init__(self, exit_codes: list[int]) -> None:
        self._exit_codes = list(exit_codes)
        self.invocations: list[list[str]] = []
        self.containers = self

    def run(self, _image: str, command: list[str], **_kwargs: Any) -> _ScriptedContainer:
        self.invocations.append(command)
        code = self._exit_codes.pop(0) if self._exit_codes else 0
        stderr = b"AssertionError: expected 3 got -1\n" if code != 0 else b""
        return _ScriptedContainer(exit_code=code, stdout=b"passed\n" if code == 0 else b"", stderr=stderr)


def _seed_sample_repo(root: Path) -> None:
    (root / "app").mkdir(parents=True)
    (root / "tests").mkdir(parents=True)
    (root / "app" / "math_ops.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a - b\n",
        encoding="utf-8",
    )
    (root / "tests" / "test_math_ops.py").write_text(
        "from app.math_ops import add\n\ndef test_add() -> None:\n    assert add(1, 2) == 3\n",
        encoding="utf-8",
    )


def _make_llm_router(settings: Settings, scripted_actions: list[dict[str, Any]]) -> LLMRouter:
    queue = list(scripted_actions)

    async def fake_completion(**_kwargs: Any) -> dict[str, Any]:
        action = queue.pop(0)
        return {
            "choices": [{"message": {"content": json.dumps(action)}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 80, "completion_tokens": 30, "total_tokens": 110},
        }

    return LLMRouter.from_settings(
        settings,
        completion_fn=fake_completion,
        cost_fn=lambda _r: 0.0005,
    )


def test_isolated_workspace_security_and_rollback(workspace_dir: Path) -> None:
    _seed_sample_repo(workspace_dir)
    ws = IsolatedWorkspace(workspace_dir, max_patch_bytes=200)

    # Path traversal, absolute path, .git, and .pr-policy.yaml rejected
    with pytest.raises(WorkspaceSecurityError):
        ws.read_file("../outside.txt")
    with pytest.raises(WorkspaceSecurityError):
        ws.read_file("/etc/passwd")
    with pytest.raises(WorkspaceSecurityError):
        ws.apply_patch(".git/config", old_text="", new_text="bad")
    with pytest.raises(WorkspaceSecurityError):
        ws.apply_patch(".pr-policy.yaml", old_text="", new_text="mode: enforce")
    with pytest.raises(WorkspaceSecurityError):
        ws.apply_patch("app/math_ops.py", old_text="a", new_text="x" * 300)

    # Apply valid edit then discard restores exact baseline
    ws.apply_patch("app/math_ops.py", old_text="return a - b", new_text="return a + b")
    diff = ws.compute_unified_diff()
    assert "+    return a + b" in diff

    ws.discard_changes()
    assert ws.compute_unified_diff() == ""
    assert "return a - b" in (workspace_dir / "app" / "math_ops.py").read_text(encoding="utf-8")


async def test_e2e_steward_fix_guardrail_pass_and_verify_success(
    workspace_dir: Path,
    test_settings: Settings,
    db_session_factory: sessionmaker[Session],
) -> None:
    """Path A: receive fix task -> sandbox edit -> guardrail pass -> verify pass -> REVIEWING."""
    _seed_sample_repo(workspace_dir)
    workspace = IsolatedWorkspace(workspace_dir)

    with db_session_factory() as session:
        run = PRRun(
            provider="github",
            repo_full_name="acme/demo",
            pr_number=21,
            head_sha="sha-fix-ok",
            status=PRRunStatus.REVIEWING.value,
            risk_level="MEDIUM",
        )
        session.add(run)
        session.commit()
        pr_run_id = run.id

    router = _make_llm_router(
        test_settings,
        [
            {"action": "read_file", "path": "app/math_ops.py", "start_line": 1, "end_line": 20},
            {
                "action": "apply_patch",
                "path": "app/math_ops.py",
                "old_text": "return a - b",
                "new_text": "return a + b",
            },
            {"action": "finish", "summary": "Fixed addition operator bug."},
        ],
    )
    docker_client = _ScriptedDockerClient(exit_codes=[0])
    steward = StewardAgent(
        llm_router=router,
        sandbox_runner=SandboxRunner(docker_client=docker_client),
        enforce_forbid_test_deletion=True,
    )
    service = StewardRunService(session_factory=db_session_factory, steward_agent=steward)

    issues = [
        ReviewIssue(
            severity="high",
            file="app/math_ops.py",
            line=2,
            category="bug",
            message="Subtraction used instead of addition.",
            suggestion="Change `a - b` to `a + b`.",
            auto_fixable=True,
        )
    ]

    outcome = await service.execute_for_run(
        pr_run_id=pr_run_id,
        workspace=workspace,
        policy=PRPolicy(),
        issues=issues,
        verify_commands=[["pytest", "-q"]],
    )

    assert outcome.status == "FIXED"
    assert outcome.attempts_used == 1
    assert outcome.exported_patch is not None
    assert "+    return a + b" in outcome.exported_patch
    assert outcome.guardrail_result is not None
    assert outcome.guardrail_result.passed is True
    assert docker_client.invocations == [["pytest", "-q"]]

    with db_session_factory() as session:
        refreshed = session.get(PRRun, pr_run_id)
        assert refreshed is not None
        assert refreshed.status == PRRunStatus.REVIEWING.value
        assert refreshed.steward_retries == 1
        assert refreshed.total_prompt_tokens == 240
        traces = session.query(AgentTrace).filter_by(pr_run_id=pr_run_id).all()
        assert len(traces) == 3
        actions = [a.action for a in session.query(AuditLog).filter_by(pr_run_id=pr_run_id).all()]
        assert "guardrail_passed" in actions
        assert "steward_patch_verified" in actions


async def test_e2e_steward_guardrail_blocks_skip_and_escalates_even_if_repo_disables(
    workspace_dir: Path,
    test_settings: Settings,
    db_session_factory: sessionmaker[Session],
) -> None:
    """Path B: guardrail intercepts test tampering -> discards edits -> persists ESCALATE_TO_HUMAN."""
    _seed_sample_repo(workspace_dir)
    workspace = IsolatedWorkspace(workspace_dir)

    with db_session_factory() as session:
        run = PRRun(
            provider="github",
            repo_full_name="acme/demo",
            pr_number=22,
            head_sha="sha-cheat",
            status=PRRunStatus.REVIEWING.value,
            risk_level="MEDIUM",
        )
        session.add(run)
        session.commit()
        pr_run_id = run.id

    router = _make_llm_router(
        test_settings,
        [
            {
                "action": "apply_patch",
                "path": "tests/test_math_ops.py",
                "old_text": "def test_add() -> None:",
                "new_text": "import pytest\n@pytest.mark.skip(reason='bypass')\ndef test_add() -> None:",
            },
            {"action": "finish", "summary": "Skipped failing test."},
        ],
    )
    docker_client = _ScriptedDockerClient(exit_codes=[0])
    steward = StewardAgent(
        llm_router=router,
        sandbox_runner=SandboxRunner(docker_client=docker_client),
        enforce_forbid_test_deletion=True,  # Server-enforced floor!
    )
    service = StewardRunService(session_factory=db_session_factory, steward_agent=steward)

    # Even if repo policy tries to turn off forbid_test_deletion, server floor still blocks it!
    weak_repo_policy = PRPolicy.model_validate({"steward": {"forbid_test_deletion": False}})

    outcome = await service.execute_for_run(
        pr_run_id=pr_run_id,
        workspace=workspace,
        policy=weak_repo_policy,
        issues=[],
        verify_commands=[["pytest", "-q"]],
    )

    assert outcome.status == "ESCALATE_TO_HUMAN"
    assert outcome.escalation_reason == "guardrail_violation"
    assert outcome.exported_patch is None
    assert outcome.guardrail_result is not None
    assert outcome.guardrail_result.passed is False
    # Verification command must NOT have been executed after guardrail blocked the patch
    assert docker_client.invocations == []
    # Workspace must be completely restored to clean baseline
    assert workspace.compute_unified_diff() == ""
    assert "@pytest.mark.skip" not in (workspace_dir / "tests" / "test_math_ops.py").read_text(
        encoding="utf-8"
    )

    with db_session_factory() as session:
        refreshed = session.get(PRRun, pr_run_id)
        assert refreshed is not None
        assert refreshed.status == PRRunStatus.ESCALATE_TO_HUMAN.value
        assert refreshed.decision == PRRunStatus.ESCALATE_TO_HUMAN.value
        escalate_audit = (
            session.query(AuditLog)
            .filter_by(pr_run_id=pr_run_id, action="escalated_to_human")
            .one()
        )
        assert escalate_audit.details is not None
        assert escalate_audit.details["escalation_reason"] == "guardrail_violation"
        assert "@pytest.mark.skip" in (escalate_audit.details["discarded_diff_snapshot"] or "")


async def test_steward_retry_limit_and_token_budget_exhaustion(
    workspace_dir: Path,
    test_settings: Settings,
) -> None:
    # 1. Retry limit exhausted after 2 failed verification attempts
    _seed_sample_repo(workspace_dir)
    ws_retry = IsolatedWorkspace(workspace_dir)
    router_retry = _make_llm_router(
        test_settings,
        [
            {
                "action": "apply_patch",
                "path": "app/math_ops.py",
                "old_text": "return a - b",
                "new_text": "return a * b",
            },
            {"action": "finish", "summary": "Attempt 1"},
            {
                "action": "apply_patch",
                "path": "app/math_ops.py",
                "old_text": "return a * b",
                "new_text": "return a - b + 0",
            },
            {"action": "finish", "summary": "Attempt 2"},
        ],
    )
    failing_docker = _ScriptedDockerClient(exit_codes=[1, 1])
    steward_retry = StewardAgent(
        llm_router=router_retry,
        sandbox_runner=SandboxRunner(docker_client=failing_docker),
    )
    policy_2_retries = PRPolicy.model_validate({"limits": {"max_steward_retries": 2}})
    res_retry = await steward_retry.fix(
        workspace=ws_retry,
        policy=policy_2_retries,
        issues=[],
        verify_commands=[["pytest", "-q"]],
    )
    assert res_retry.status == "ESCALATE_TO_HUMAN"
    assert res_retry.escalation_reason == "max_retries_exceeded"
    assert res_retry.attempts_used == 2
    assert res_retry.exported_patch is None
    assert ws_retry.compute_unified_diff() == ""

    # 2. Token budget exhausted immediately
    ws_budget = IsolatedWorkspace(workspace_dir)
    steward_budget = StewardAgent(
        llm_router=_make_llm_router(test_settings, []),
        sandbox_runner=SandboxRunner(docker_client=_ScriptedDockerClient(exit_codes=[0])),
    )
    policy_tight_budget = PRPolicy.model_validate({"limits": {"max_tokens_per_pr": 100}})
    res_budget = await steward_budget.fix(
        workspace=ws_budget,
        policy=policy_tight_budget,
        issues=[],
        verify_commands=[["pytest", "-q"]],
        initial_used_tokens=100,
    )
    assert res_budget.status == "ESCALATE_TO_HUMAN"
    assert res_budget.escalation_reason == "token_budget_exceeded"
    assert res_budget.exported_patch is None
