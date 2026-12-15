from __future__ import annotations

from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Global runtime configuration loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_prefix="MERGEGATE_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "MergeGate"
    environment: Literal["development", "staging", "production", "test"] = "development"
    default_mode: Literal["observe", "enforce"] = "observe"
    log_level: str = "INFO"

    # Database (SQLite by default; PostgreSQL compatible via SQLAlchemy 2.0 URL)
    database_url: str = "sqlite:///./mergegate.db"

    # Git provider configuration
    git_provider: Literal["github", "gitlab"] = "github"
    github_token: str = ""
    github_webhook_secret: str = ""
    github_api_base_url: str = "https://api.github.com"

    # Tiered LiteLLM model routing
    llm_model_fast: str = "gpt-4o-mini"
    llm_model_balanced: str = "gpt-4o"
    llm_model_reasoning: str = "claude-3-7-sonnet-20250219"
    llm_timeout_seconds: float = Field(default=60.0, gt=0)
    llm_api_base: str | None = None
    llm_api_key: str | None = None

    # Safety & budget defaults (server-enforced security floors)
    default_max_steward_retries: int = Field(default=3, ge=0)
    default_max_tokens_per_pr: int = Field(default=150_000, gt=0)
    enforce_forbid_test_deletion: bool = True
    steward_max_steps_per_attempt: int = Field(default=8, ge=1)
    steward_max_patch_bytes: int = Field(default=65_536, gt=0)

    # Dashboard authentication & RBAC (fail-closed by default)
    dashboard_auth_enabled: bool = True
    dashboard_api_token: str = ""
    dashboard_readonly_token: str = ""

    # Dashboard CORS origins (Vite dev server defaults)
    cors_origins: list[str] = Field(
        default_factory=lambda: [
            "http://localhost:3000",
            "http://127.0.0.1:3000",
            "http://localhost:5173",
            "http://127.0.0.1:5173",
            "http://localhost:4173",
            "http://127.0.0.1:4173",
        ]
    )


def get_settings() -> Settings:
    """Return a freshly loaded Settings instance."""
    return Settings()
