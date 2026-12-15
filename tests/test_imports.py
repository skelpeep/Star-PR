from __future__ import annotations

import subprocess
import sys

import pytest

ISOLATED_MODULES: tuple[str, ...] = (
    "app.main",
    "app.api.auth",
    "app.api.dashboard",
    "app.agents.base",
    "app.agents.reviewer",
    "app.agents.steward",
    "app.agents.approver",
    "app.core.llm_router",
    "app.core.sandbox",
    "app.core.guardrails",
    "app.core.review_pipeline",
    "app.core.steward_service",
    "app.core.state_machine",
    "app.core.workspace_factory",
    "app.db.migrations",
    "app.policy.engine",
    "evals.runner",
)


@pytest.mark.parametrize("module_name", ISOLATED_MODULES)
def test_isolated_cold_module_import_has_no_circular_import(module_name: str) -> None:
    """Verify every top-level module can be imported in a fresh Python interpreter."""
    proc = subprocess.run(
        [sys.executable, "-c", f"import {module_name}"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, (
        f"Cold import of '{module_name}' failed (exit={proc.returncode}):\n{proc.stderr}"
    )
