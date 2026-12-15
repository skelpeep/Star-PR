from __future__ import annotations

import pytest
from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.db.models import AgentTrace, AuditLog, PRRun, PRRunStatus, RiskLevel


def test_tables_created(db_engine) -> None:
    inspector = inspect(db_engine)
    tables = set(inspector.get_table_names())
    assert {"pr_runs", "agent_traces", "audit_logs"}.issubset(tables)


def test_pr_run_relationships_and_cascade_delete(
    db_session_factory: sessionmaker[Session],
) -> None:
    with db_session_factory() as session:
        run = PRRun(
            provider="github",
            repo_full_name="acme/repo",
            pr_number=7,
            head_sha="sha-001",
            title="Update README",
            author="dev1",
            mode="observe",
            status=PRRunStatus.RECEIVED.value,
            risk_level=RiskLevel.LOW.value,
        )
        session.add(run)
        session.flush()

        trace = AgentTrace(
            pr_run_id=run.id,
            agent_name="reviewer",
            stage="REVIEWING",
            model_tier="fast",
            model_name="gpt-4o-mini",
            prompt_tokens=120,
            completion_tokens=45,
            total_tokens=165,
            cost_usd=0.0002,
            latency_ms=210.5,
            status="success",
            output_payload={"issues": []},
        )
        audit = AuditLog(
            pr_run_id=run.id,
            actor="webhook",
            action="pr_received",
            mode="observe",
            risk_level=RiskLevel.LOW.value,
            details={"source": "unit-test"},
        )
        session.add_all([trace, audit])
        session.commit()

        loaded = session.get(PRRun, run.id)
        assert loaded is not None
        assert len(loaded.traces) == 1
        assert loaded.traces[0].total_tokens == 165
        assert len(loaded.audit_logs) == 1
        assert loaded.audit_logs[0].action == "pr_received"

        # Cascade delete removes dependent traces and audit logs
        session.delete(loaded)
        session.commit()

        assert session.query(AgentTrace).count() == 0
        assert session.query(AuditLog).count() == 0


def test_pr_run_unique_commit_constraint(db_session_factory: sessionmaker[Session]) -> None:
    with db_session_factory() as session:
        first = PRRun(
            provider="github",
            repo_full_name="acme/repo",
            pr_number=10,
            head_sha="same-sha",
        )
        second = PRRun(
            provider="github",
            repo_full_name="acme/repo",
            pr_number=10,
            head_sha="same-sha",
        )
        session.add(first)
        session.commit()

        session.add(second)
        with pytest.raises(IntegrityError):
            session.commit()
        session.rollback()
