from __future__ import annotations

import hmac
from collections.abc import Callable
from typing import Literal

from fastapi import Depends, HTTPException, Request, status

from app.config import Settings

DashboardScope = Literal["read", "eval"]


def _extract_token(request: Request) -> str:
    auth_header = request.headers.get("Authorization", "").strip()
    if auth_header.lower().startswith("bearer "):
        return auth_header[7:].strip()
    alt_header = request.headers.get("X-MergeGate-Token", "").strip()
    return alt_header


def _matches(provided: str, expected: str) -> bool:
    if not provided or not expected:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def require_dashboard_scope(required_scope: DashboardScope = "read") -> Callable[..., None]:
    """FastAPI dependency enforcing fail-closed token auth and read/eval RBAC."""

    def _verify(request: Request) -> None:
        settings: Settings = request.app.state.settings
        if not settings.dashboard_auth_enabled:
            return

        provided = _extract_token(request)
        if not provided:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication required: provide Authorization: Bearer <token>",
                headers={"WWW-Authenticate": "Bearer"},
            )

        is_admin = _matches(provided, settings.dashboard_api_token)
        is_readonly = _matches(provided, settings.dashboard_readonly_token)

        if not is_admin and not is_readonly:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid dashboard API token",
                headers={"WWW-Authenticate": "Bearer"},
            )

        if required_scope == "eval" and not is_admin:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Insufficient permissions: operator token required for evaluation execution",
            )

    return Depends(_verify)  # type: ignore[return-value]
