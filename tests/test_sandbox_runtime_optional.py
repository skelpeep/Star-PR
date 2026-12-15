from __future__ import annotations

import os
from pathlib import Path

import pytest

from app.core.sandbox import SandboxConfig, SandboxRunner


async def test_real_docker_sandbox_runtime_optional(workspace_dir: Path) -> None:
    """Optional real Docker daemon smoke test (runs when MERGEGATE_RUN_DOCKER_TESTS=1)."""
    if os.environ.get("MERGEGATE_RUN_DOCKER_TESTS") != "1":
        pytest.skip("Set MERGEGATE_RUN_DOCKER_TESTS=1 with a running Docker daemon to execute")

    import docker
    from docker.errors import DockerException

    try:
        client = docker.from_env()
        client.ping()
    except DockerException as exc:
        pytest.skip(f"Docker daemon is not reachable: {exc}")

    (workspace_dir / "test_smoke.py").write_text(
        "def test_ok():\n    assert 1 + 1 == 2\n",
        encoding="utf-8",
    )
    runner = SandboxRunner(
        config=SandboxConfig(image="python:3.12-slim", timeout_seconds=30.0),
        docker_client=client,  # type: ignore[arg-type]
    )
    res = await runner.run_command(
        host_workspace=workspace_dir,
        argv=["python", "-m", "unittest", "discover", "-s", "/workspace"],
    )
    assert res.succeeded is True
    assert res.cleanup_failed is False
