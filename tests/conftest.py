from __future__ import annotations

import hashlib
import hmac
import json
import tempfile
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.db.session import create_db_engine, create_session_factory, init_db


def sign_github_payload(payload: bytes, secret: str) -> str:
    """Compute GitHub X-Hub-Signature-256 header value for test payloads."""
    digest = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def build_github_pr_payload(
    *,
    action: str = "opened",
    repo_full_name: str = "acme/mergegate-demo",
    pr_number: int = 42,
    head_sha: str = "abc123def456",
    base_branch: str = "main",
    base_sha: str = "base000sha111",
    head_branch: str = "feat/demo",
    title: str = "Refactor helper naming",
    author: str = "alice",
) -> bytes:
    """Build a realistic GitHub pull_request webhook payload."""
    body: dict[str, Any] = {
        "action": action,
        "number": pr_number,
        "repository": {"full_name": repo_full_name},
        "pull_request": {
            "number": pr_number,
            "title": title,
            "user": {"login": author},
            "base": {"ref": base_branch, "sha": base_sha},
            "head": {"ref": head_branch, "sha": head_sha},
        },
    }
    return json.dumps(body).encode("utf-8")


@pytest.fixture()
def test_settings() -> Settings:
    return Settings(
        environment="test",
        database_url="sqlite:///:memory:",
        github_token="ghp_test_token",
        github_webhook_secret="test_webhook_secret",
        llm_model_fast="gpt-4o-mini",
        llm_model_balanced="gpt-4o",
        llm_model_reasoning="claude-3-7-sonnet-20250219",
        dashboard_auth_enabled=False,
    )


@pytest.fixture()
def db_engine() -> Generator[Engine, None, None]:
    engine = create_db_engine("sqlite:///:memory:")
    init_db(engine)
    yield engine
    engine.dispose()


@pytest.fixture()
def db_session_factory(db_engine: Engine) -> sessionmaker[Session]:
    return create_session_factory(db_engine)


@pytest.fixture()
def workspace_dir() -> Generator[Path, None, None]:
    """Cross-platform temp workspace fixture avoiding Windows symlink overhead in pytest tmp_path."""
    with tempfile.TemporaryDirectory(prefix="mergegate_ws_") as tmp_dir:
        yield Path(tmp_dir)
