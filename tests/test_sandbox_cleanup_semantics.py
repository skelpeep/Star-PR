from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy.orm import Session, sessionmaker

from app.agents.steward import IsolatedWorkspace, StewardAgent
from app.config import Settings
from app.core.llm_router import LLMRouter
from app.core.sandbox import SandboxCommandResult, SandboxConfig, SandboxRunner
from app.core.steward_service import StewardRunService
from app.db.models import PRRun, PRRunStatus
from app.policy.schema import PRPolicy


class _CleanupFailingContainer:
    id = "ctr-leak-001"

    def wait(self, *, timeout: float | None = None) -> dict[str, Any]:
        return {"StatusCode": 0}

    def logs(self, *, stdout: bool = True, stderr: bool = True) -> bytes:
        return b"1 passed\n" if stdout and not stderr else b""

    def kill(self) -> None:
        return

    def remove(self, *, force: bool = True) -> None:
        raise RuntimeError("docker rm failed: device busy")


class _CapturingDockerClient:
    def __init__(self, container: Any) -> None:
        self._container = container
        self.last_kwargs: dict[str, Any] | None = None
        self.containers = self

    def run(self, _image: str, _command: list[str], **kwargs: Any) -> Any:
        self.last_kwargs = kwargs
        return self._container


def test_cleanup_failed_implies_succeeded_is_false() -> None:
    res = SandboxCommandResult(
        argv=["pytest", "-q"],
        exit_code=0,
        stdout="1 passed\n",
        cleanup_failed=True,
        cleanup_error="remove failed: device busy",
    )
    assert res.exit_code == 0
    assert res.cleanup_failed is True
    assert res.succeeded is False


def test_sandbox_config_enforces_non_root_user() -> None:
    cfg = SandboxConfig()
    assert cfg.user == "1000:1000"

    for forbidden_user in ("0", "0:0", "root", "root:root", "   "):
        with pytest.raises(ValidationError):
            SandboxConfig(user=forbidden_user)


async def test_sandbox_passes_non_root_user_and_steward_rejects_cleanup_failure(
    workspace_dir: Path,
    test_settings: Settings,
    db_session_factory: sessionmaker[Session],
) -> None:
    (workspace_dir / "app.py").write_text("x = 1\n", encoding="utf-8")
    ws = IsolatedWorkspace(workspace_dir)

    docker_client = _CapturingDockerClient(_CleanupFailingContainer())
    runner = SandboxRunner(docker_client=docker_client)

    async def fake_llm(**_kwargs: Any) -> dict[str, Any]:
        if not hasattr(fake_llm, "step"):
            fake_llm.step = 0  # type: ignore[attr-defined]
        fake_llm.step += 1  # type: ignore[attr-defined]
        action = (
            {
                "action": "apply_patch",
                "path": "app.py",
                "old_text": "x = 1",
                "new_text": "x = 2",
            }
            if fake_llm.step == 1  # type: ignore[attr-defined]
            else {"action": "finish", "summary": "Updated x"}
        )
        return {
            "choices": [{"message": {"content": json.dumps(action)}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 50, "completion_tokens": 20, "total_tokens": 70},
        }

    router = LLMRouter.from_settings(
        test_settings,
        completion_fn=fake_llm,
        cost_fn=lambda _r: 0.0001,
    )
    steward = StewardAgent(llm_router=router, sandbox_runner=runner)
    service = StewardRunService(session_factory=db_session_factory, steward_agent=steward)

    with db_session_factory() as session:
        run = PRRun(
            provider="github",
            repo_full_name="acme/demo",
            pr_number=31,
            head_sha="sha-cleanup-fail",
            status=PRRunStatus.REVIEWING.value,
        )
        session.add(run)
        session.commit()
        pr_run_id = run.id

    policy = PRPolicy.model_validate({"limits": {"max_steward_retries": 1}})
    outcome = await service.execute_for_run(
        pr_run_id=pr_run_id,
        workspace=ws,
        policy=policy,
        issues=[],
        verify_commands=[["pytest", "-q"]],
    )

    assert docker_client.last_kwargs is not None
    assert docker_client.last_kwargs["user"] == "1000:1000"
    # Even though exit_code == 0, cleanup_failed == True MUST NOT be accepted as FIXED
    assert outcome.status == "ESCALATE_TO_HUMAN"
    assert outcome.exported_patch is None
    assert len(outcome.verification_results) == 1
    assert outcome.verification_results[0].exit_code == 0
    assert outcome.verification_results[0].cleanup_failed is True
    assert outcome.verification_results[0].succeeded is False
    assert ws.compute_unified_diff() == ""

    # Calling execute_for_run again on an already-escalated run is a safe no-op
    second_outcome = await service.execute_for_run(
        pr_run_id=pr_run_id,
        workspace=ws,
        policy=policy,
        issues=[],
        verify_commands=[["pytest", "-q"]],
    )
    assert second_outcome.status == "ESCALATE_TO_HUMAN"
    assert second_outcome.escalation_reason == "already_escalated_to_human"
