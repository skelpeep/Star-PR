from __future__ import annotations

from sqlalchemy import inspect, text

from app.db.migrations import run_migrations
from app.db.models import PRRun
from app.db.session import create_db_engine, create_session_factory, init_db


def test_legacy_database_migrates_base_sha_idempotently() -> None:
    """Verify a legacy Phase 2/3 pr_runs table without base_sha upgrades cleanly."""
    engine = create_db_engine("sqlite:///:memory:")
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                CREATE TABLE pr_runs (
                    id VARCHAR(36) PRIMARY KEY,
                    provider VARCHAR(32) NOT NULL,
                    repo_full_name VARCHAR(255) NOT NULL,
                    pr_number INTEGER NOT NULL,
                    head_sha VARCHAR(64) NOT NULL,
                    base_branch VARCHAR(255) NOT NULL DEFAULT 'main',
                    head_branch VARCHAR(255) NOT NULL DEFAULT '',
                    title VARCHAR(500) NOT NULL DEFAULT '',
                    author VARCHAR(255) NOT NULL DEFAULT '',
                    delivery_id VARCHAR(128) UNIQUE,
                    mode VARCHAR(16) NOT NULL DEFAULT 'observe',
                    status VARCHAR(32) NOT NULL DEFAULT 'RECEIVED',
                    risk_level VARCHAR(16),
                    decision VARCHAR(32),
                    total_prompt_tokens INTEGER NOT NULL DEFAULT 0,
                    total_completion_tokens INTEGER NOT NULL DEFAULT 0,
                    total_cost_usd FLOAT NOT NULL DEFAULT 0.0,
                    steward_retries INTEGER NOT NULL DEFAULT 0,
                    created_at DATETIME NOT NULL,
                    updated_at DATETIME NOT NULL
                )
                """
            )
        )
        conn.execute(
            text(
                """
                INSERT INTO pr_runs (
                    id, provider, repo_full_name, pr_number, head_sha, created_at, updated_at
                ) VALUES (
                    'legacy-1', 'github', 'acme/legacy', 1, 'sha-legacy',
                    '2026-01-01 00:00:00', '2026-01-01 00:00:00'
                )
                """
            )
        )

    assert "base_sha" not in {c["name"] for c in inspect(engine).get_columns("pr_runs")}

    # First init_db applies 0001, 0002 (adds base_sha), and 0003 (creates external_actions)
    init_db(engine)
    cols = {c["name"] for c in inspect(engine).get_columns("pr_runs")}
    assert "base_sha" in cols
    table_names = set(inspect(engine).get_table_names())
    assert "schema_migrations" in table_names
    assert "external_actions" in table_names

    # Legacy row is intact and readable via ORM
    session_factory = create_session_factory(engine)
    with session_factory() as session:
        legacy = session.get(PRRun, "legacy-1")
        assert legacy is not None
        assert legacy.base_sha is None
        assert legacy.repo_full_name == "acme/legacy"

    # Re-running migrations is a safe no-op
    assert run_migrations(engine) == []
    engine.dispose()
