from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime

from sqlalchemy import Engine, inspect, text

from app.db.models import Base, ExternalAction

MigrationFn = Callable[[Engine], None]


def _ensure_migrations_table(engine: Engine) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version VARCHAR(64) PRIMARY KEY,
                    name VARCHAR(255) NOT NULL,
                    applied_at VARCHAR(64) NOT NULL
                )
                """
            )
        )


def _get_applied_versions(engine: Engine) -> set[str]:
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT version FROM schema_migrations")).fetchall()
    return {str(row[0]) for row in rows}


def _record_migration(engine: Engine, version: str, name: str) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO schema_migrations (version, name, applied_at)
                VALUES (:version, :name, :applied_at)
                """
            ),
            {
                "version": version,
                "name": name,
                "applied_at": datetime.now(UTC).isoformat(),
            },
        )


def _migration_0001_initial_schema(engine: Engine) -> None:
    Base.metadata.create_all(bind=engine)


def _migration_0002_add_pr_runs_base_sha(engine: Engine) -> None:
    inspector = inspect(engine)
    if not inspector.has_table("pr_runs"):
        return
    existing_columns = {col["name"] for col in inspector.get_columns("pr_runs")}
    if "base_sha" not in existing_columns:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE pr_runs ADD COLUMN base_sha VARCHAR(64)"))


def _migration_0003_create_external_actions(engine: Engine) -> None:
    ExternalAction.__table__.create(bind=engine, checkfirst=True)


MIGRATIONS: tuple[tuple[str, str, MigrationFn], ...] = (
    ("0001", "initial_schema", _migration_0001_initial_schema),
    ("0002", "add_pr_runs_base_sha", _migration_0002_add_pr_runs_base_sha),
    ("0003", "create_external_actions", _migration_0003_create_external_actions),
)


def run_migrations(engine: Engine) -> list[str]:
    """Apply all pending versioned schema migrations idempotently and return newly applied versions."""
    _ensure_migrations_table(engine)
    applied = _get_applied_versions(engine)
    newly_applied: list[str] = []

    for version, name, fn in MIGRATIONS:
        if version in applied:
            continue
        fn(engine)
        _record_migration(engine, version, name)
        newly_applied.append(version)

    # Ensure any brand-new ORM tables exist while preserving incremental column migrations above
    Base.metadata.create_all(bind=engine)
    return newly_applied
