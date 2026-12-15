from __future__ import annotations

import logging
import sys
from typing import Any

import structlog


def configure_logging(log_level: str = "INFO") -> None:
    """Configure structured JSON logging with contextvar support for pr_run_id."""
    level = getattr(logging, log_level.upper(), logging.INFO)

    logging.basicConfig(
        format="%(message)s",
        stream=sys.stdout,
        level=level,
        force=True,
    )

    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.stdlib.add_log_level,
            structlog.stdlib.add_logger_name,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.stdlib.BoundLogger,
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=True,
    )


def get_logger(name: str, pr_run_id: str | None = None, **extra: Any) -> structlog.stdlib.BoundLogger:
    """Return a structured logger optionally pre-bound with pr_run_id."""
    logger: structlog.stdlib.BoundLogger = structlog.get_logger(name)
    bindings: dict[str, Any] = dict(extra)
    if pr_run_id is not None:
        bindings["pr_run_id"] = pr_run_id
    if bindings:
        return logger.bind(**bindings)
    return logger


def bind_pr_run_id(pr_run_id: str) -> None:
    """Bind pr_run_id to the current async/thread logging context."""
    structlog.contextvars.bind_contextvars(pr_run_id=pr_run_id)


def clear_log_context() -> None:
    """Clear contextvars bindings at the end of a request/task."""
    structlog.contextvars.clear_contextvars()
