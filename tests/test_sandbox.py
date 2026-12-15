from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

import pytest

from app.core.sandbox import (
    SandboxCancelledError,
    SandboxConfig,
    SandboxRunner,
    SandboxSecurityError,
    validate_command_argv,
    validate_container_workdir,
    validate_sandbox_env,
)


class _FakeContainer:
    def __init__(
        self,
        *,
        container_id: str = "ctr-001",
        exit_code: int = 0,
        stdout: bytes = b"all tests passed\n",
        stderr: bytes = b"",
        sleep_seconds: float = 0.0,
        raise_on_remove: bool = False,
    ) -> None:
        self.id = container_id
        self._exit_code = exit_code
        self._stdout = stdout
        self._stderr = stderr
        self._sleep_seconds = sleep_seconds
        self._raise_on_remove = raise_on_remove
        self.killed = False
        self.removed = False

    def wait(self, *, timeout: float | None = None) -> dict[str, Any]:
        if self._sleep_seconds > 0:
            time.sleep(self._sleep_seconds)
        return {"StatusCode": self._exit_code}

    def logs(self, *, stdout: bool = True, stderr: bool = True) -> bytes:
        if stdout and not stderr:
            return self._stdout
        if stderr and not stdout:
            return self._stderr
        return self._stdout + self._stderr

    def kill(self) -> None:
        self.killed = True

    def remove(self, *, force: bool = True) -> None:
        if self._raise_on_remove:
            raise RuntimeError("daemon removal error")
        self.removed = True


class _FakeContainersManager:
    def __init__(
        self,
        container: _FakeContainer | None = None,
        *,
        raise_on_run: Exception | None = None,
    ) -> None:
        self._container = container or _FakeContainer()
        self._raise_on_run = raise_on_run
        self.last_run_call: dict[str, Any] | None = None

    def run(self, image: str, command: list[str], **kwargs: Any) -> _FakeContainer:
        self.last_run_call = {"image": image, "command": command, "kwargs": kwargs}
        if self._raise_on_run is not None:
            raise self._raise_on_run
        return self._container


class _FakeDockerClient:
    def __init__(self, manager: _FakeContainersManager) -> None:
        self.containers = manager


def test_command_workdir_and_env_security_guards() -> None:
    cfg = SandboxConfig()

    # Allowed argv forms
    assert validate_command_argv(["pytest", "-q"], cfg) == ["pytest", "-q"]
    assert validate_command_argv(["python", "-m", "pytest", "-q"], cfg) == [
        "python",
        "-m",
        "pytest",
        "-q",
    ]

    # Forbidden shell strings, non-allowlisted binaries, and python -c
    for bad_argv in [
        [],
        ["sh", "-c", "pytest"],
        ["bash", "-c", "echo pwn"],
        ["curl", "https://example.com"],
        ["git", "push", "origin", "main"],
        ["python", "-c", "import os; os.system('id')"],
        ["python3", "-m", "http.server"],
    ]:
        with pytest.raises(SandboxSecurityError):
            validate_command_argv(bad_argv, cfg)

    # Workdir confinement
    assert validate_container_workdir(None, "/workspace") == "/workspace"
    assert validate_container_workdir("sub/pkg", "/workspace") == "/workspace/sub/pkg"
    with pytest.raises(SandboxSecurityError):
        validate_container_workdir("../etc", "/workspace")
    with pytest.raises(SandboxSecurityError):
        validate_container_workdir("/etc/passwd", "/workspace")

    # Environment credential rejection
    safe_env = validate_sandbox_env({"CI": "true"})
    assert safe_env["CI"] == "true"
    for bad_key in ("GITHUB_TOKEN", "MERGEGATE_API_KEY", "AWS_ACCESS_KEY_ID", "GIT_AUTH"):
        with pytest.raises(SandboxSecurityError):
            validate_sandbox_env({bad_key: "leaked"})


async def test_sandbox_enforces_hardened_docker_flags(workspace_dir: Path) -> None:
    container = _FakeContainer(exit_code=0, stdout=b"1 passed\n", stderr=b"")
    manager = _FakeContainersManager(container)
    runner = SandboxRunner(docker_client=_FakeDockerClient(manager))
    audits: list[tuple[str, dict[str, Any]]] = []

    res = await runner.run_command(
        host_workspace=workspace_dir,
        argv=["pytest", "-q"],
        pr_run_id="run-sb-1",
        audit_callback=lambda name, payload: audits.append((name, payload)),
    )

    assert res.succeeded is True
    assert res.stdout == "1 passed\n"
    assert container.removed is True
    assert manager.last_run_call is not None

    kwargs = manager.last_run_call["kwargs"]
    assert kwargs["user"] == "1000:1000"
    assert kwargs["privileged"] is False
    assert kwargs["cap_drop"] == ["ALL"]
    assert kwargs["security_opt"] == ["no-new-privileges:true"]
    assert kwargs["network_mode"] == "none"
    assert kwargs["read_only"] is True
    assert kwargs["pids_limit"] == 64
    assert kwargs["mem_limit"] == "512m"
    assert kwargs["nano_cpus"] == 1_000_000_000
    assert list(kwargs["volumes"].values()) == [{"bind": "/workspace", "mode": "rw"}]
    assert "GITHUB_TOKEN" not in kwargs["environment"]
    assert audits[0][0] == "sandbox_command_completed"


async def test_sandbox_rejects_forbidden_host_mounts(workspace_dir: Path) -> None:
    bad_dir = workspace_dir / ".ssh"
    bad_dir.mkdir()
    runner = SandboxRunner(docker_client=_FakeDockerClient(_FakeContainersManager()))

    with pytest.raises(SandboxSecurityError):
        await runner.run_command(host_workspace=bad_dir, argv=["pytest"])


async def test_sandbox_startup_failure_timeout_cancel_and_cleanup_failure(
    workspace_dir: Path,
) -> None:
    # 1. Startup failure
    audits: list[tuple[str, dict[str, Any]]] = []
    fail_runner = SandboxRunner(
        docker_client=_FakeDockerClient(
            _FakeContainersManager(raise_on_run=RuntimeError("image pull error"))
        )
    )
    startup_res = await fail_runner.run_command(
        host_workspace=workspace_dir,
        argv=["pytest"],
        audit_callback=lambda name, payload: audits.append((name, payload)),
    )
    assert startup_res.startup_failed is True
    assert startup_res.succeeded is False
    assert audits[-1][0] == "sandbox_startup_failed"

    # 2. Timeout -> force kill + remove + deterministic result
    slow_container = _FakeContainer(sleep_seconds=0.5)
    timeout_runner = SandboxRunner(
        docker_client=_FakeDockerClient(_FakeContainersManager(slow_container))
    )
    timeout_res = await timeout_runner.run_command(
        host_workspace=workspace_dir,
        argv=["pytest"],
        timeout_seconds=0.05,
        audit_callback=lambda name, payload: audits.append((name, payload)),
    )
    assert timeout_res.timed_out is True
    assert timeout_res.succeeded is False
    assert slow_container.killed is True
    assert slow_container.removed is True
    assert audits[-1][0] == "sandbox_command_timed_out"

    # 3. Task cancellation -> force kill + remove + SandboxCancelledError carrying audit telemetry
    cancel_container = _FakeContainer(sleep_seconds=1.0)
    cancel_runner = SandboxRunner(
        docker_client=_FakeDockerClient(_FakeContainersManager(cancel_container))
    )
    task = asyncio.create_task(
        cancel_runner.run_command(
            host_workspace=workspace_dir,
            argv=["pytest"],
            timeout_seconds=5.0,
            audit_callback=lambda name, payload: audits.append((name, payload)),
        )
    )
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(SandboxCancelledError) as exc_info:
        await task
    assert exc_info.value.result.cancelled is True
    assert cancel_container.killed is True
    assert cancel_container.removed is True
    assert audits[-1][0] == "sandbox_command_cancelled"

    # 4. Cleanup failure recorded cleanly without masking result
    bad_cleanup_container = _FakeContainer(exit_code=0, raise_on_remove=True)
    cleanup_runner = SandboxRunner(
        docker_client=_FakeDockerClient(_FakeContainersManager(bad_cleanup_container))
    )
    cleanup_res = await cleanup_runner.run_command(
        host_workspace=workspace_dir,
        argv=["ruff", "check", "."],
        audit_callback=lambda name, payload: audits.append((name, payload)),
    )
    assert cleanup_res.exit_code == 0
    assert cleanup_res.cleanup_failed is True
    assert cleanup_res.succeeded is False
    assert cleanup_res.cleanup_error is not None
    assert audits[-1][0] == "sandbox_cleanup_failed"

    # 5. docker-py ReadTimeout-style exception (not subclassing TimeoutError) is classified as timeout
    class _FakeReadTimeout(OSError):
        pass

    class _ReadTimeoutContainer(_FakeContainer):
        def wait(self, *, timeout: float | None = None) -> dict[str, Any]:
            raise _FakeReadTimeout("Read timed out")

    rt_container = _ReadTimeoutContainer()
    rt_runner = SandboxRunner(
        docker_client=_FakeDockerClient(_FakeContainersManager(rt_container))
    )
    rt_res = await rt_runner.run_command(
        host_workspace=workspace_dir,
        argv=["pytest"],
        timeout_seconds=1.0,
        audit_callback=lambda name, payload: audits.append((name, payload)),
    )
    assert rt_res.timed_out is True
    assert rt_res.exit_code == 124
    assert rt_container.killed is True
    assert rt_container.removed is True
    assert audits[-1][0] == "sandbox_command_timed_out"
