from __future__ import annotations

import asyncio
import posixpath
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field, field_validator

from app.logging import get_logger

FORBIDDEN_MOUNT_MARKERS: tuple[str, ...] = (
    "docker.sock",
    "docker_engine",
    ".ssh",
    ".aws",
    ".git-credentials",
    ".gnupg",
    ".kube",
    ".docker",
    ".netrc",
)

FORBIDDEN_ENV_KEY_PARTS: tuple[str, ...] = (
    "TOKEN",
    "SECRET",
    "PASSWORD",
    "PASSWD",
    "API_KEY",
    "PRIVATE_KEY",
    "AUTH",
    "CREDENTIAL",
    "GITHUB_",
    "GITLAB_",
    "AWS_",
)

FORBIDDEN_SHELL_BINARIES: frozenset[str] = frozenset(
    {"sh", "bash", "zsh", "dash", "fish", "cmd", "cmd.exe", "powershell", "pwsh"}
)


class SandboxSecurityError(ValueError):
    """Raised when a sandbox request violates isolation, mount, credential, or command policy."""


class SandboxCancelledError(asyncio.CancelledError):
    """Raised when a running sandbox command is cancelled, carrying cleanup telemetry."""

    def __init__(self, result: SandboxCommandResult) -> None:
        super().__init__("Sandbox execution cancelled")
        self.result = result


class DockerContainerProtocol(Protocol):
    """Minimal Docker SDK container interface required by SandboxRunner (mock-friendly)."""

    id: str

    def wait(self, *, timeout: float | None = None) -> dict[str, Any]: ...

    def logs(self, *, stdout: bool = True, stderr: bool = True) -> bytes: ...

    def kill(self) -> None: ...

    def remove(self, *, force: bool = True) -> None: ...


class DockerContainersManagerProtocol(Protocol):
    """Minimal Docker SDK containers manager interface."""

    def run(self, image: str, command: list[str], **kwargs: Any) -> DockerContainerProtocol: ...


class DockerClientProtocol(Protocol):
    """Minimal Docker SDK client interface supporting dependency injection."""

    containers: DockerContainersManagerProtocol


class SandboxConfig(BaseModel):
    """Hardened container isolation parameters for PR Steward execution."""

    image: str = "python:3.12-slim"
    user: str = "1000:1000"
    workspace_mount_path: str = "/workspace"
    network_mode: Literal["none"] = "none"
    privileged: Literal[False] = False
    cap_drop: tuple[str, ...] = ("ALL",)
    security_opt: tuple[str, ...] = ("no-new-privileges:true",)
    read_only_root_fs: bool = True
    pids_limit: int = Field(default=64, ge=8, le=512)
    mem_limit: str = "512m"
    nano_cpus: int = Field(default=1_000_000_000, gt=0)
    tmpfs_size: str = "64m"
    timeout_seconds: float = Field(default=60.0, gt=0)
    allowed_commands: tuple[str, ...] = ("pytest", "ruff", "mypy", "python", "python3")
    allowed_python_modules: tuple[str, ...] = ("pytest", "ruff", "mypy", "unittest")
    max_output_bytes: int = Field(default=65_536, gt=0)

    @field_validator("user")
    @classmethod
    def _reject_root_user(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Sandbox container user must be a non-empty non-root UID:GID")
        uid_part = cleaned.split(":", 1)[0].strip().lower()
        if uid_part in {"0", "root"}:
            raise ValueError(f"Sandbox container must not run as root user: '{value}'")
        return cleaned


class SandboxCommandResult(BaseModel):
    """Deterministic outcome and audit telemetry for a sandboxed command execution."""

    argv: list[str]
    exit_code: int
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    cancelled: bool = False
    startup_failed: bool = False
    cleanup_failed: bool = False
    duration_ms: float = 0.0
    container_id: str | None = None
    error: str | None = None
    cleanup_error: str | None = None

    @property
    def succeeded(self) -> bool:
        return (
            self.exit_code == 0
            and not self.timed_out
            and not self.cancelled
            and not self.startup_failed
            and not self.cleanup_failed
        )


AuditCallback = Callable[[str, dict[str, Any]], None]


def _default_docker_client() -> DockerClientProtocol:
    import docker

    return docker.from_env()  # type: ignore[no-any-return]


def validate_command_argv(argv: list[str], config: SandboxConfig) -> list[str]:
    """Validate command argv against allowlist and reject shell injection wrappers."""
    if not argv or not all(isinstance(arg, str) and arg.strip() for arg in argv):
        raise SandboxSecurityError("Command argv must be a non-empty list of non-empty strings")

    binary_name = posixpath.basename(argv[0].replace("\\", "/")).lower()
    if binary_name in FORBIDDEN_SHELL_BINARIES:
        raise SandboxSecurityError(f"Shell binary '{argv[0]}' is forbidden in sandbox execution")

    if binary_name not in {cmd.lower() for cmd in config.allowed_commands}:
        raise SandboxSecurityError(
            f"Command '{argv[0]}' is not in sandbox allowlist: {list(config.allowed_commands)}"
        )

    if binary_name in {"python", "python3"}:
        if len(argv) < 3 or argv[1] != "-m":
            raise SandboxSecurityError(
                "Python execution in sandbox must use '-m <allowed_module>' (no inline -c scripts)"
            )
        module_name = argv[2].strip()
        if module_name not in config.allowed_python_modules:
            raise SandboxSecurityError(
                f"Python module '{module_name}' is not in allowlist: "
                f"{list(config.allowed_python_modules)}"
            )

    return list(argv)


def validate_host_workspace(host_workspace: Path) -> str:
    """Ensure the host mount path is an existing directory and does not expose host secrets."""
    resolved = host_workspace.resolve()
    normalized = str(resolved).replace("\\", "/").lower()
    for marker in FORBIDDEN_MOUNT_MARKERS:
        if marker in normalized:
            raise SandboxSecurityError(
                f"Forbidden host mount path containing '{marker}': {resolved}"
            )
    if not resolved.exists() or not resolved.is_dir():
        raise SandboxSecurityError(f"Sandbox workspace directory does not exist: {resolved}")
    return str(resolved)


def validate_container_workdir(workdir: str | None, mount_root: str) -> str:
    """Confine working directory strictly within the mounted workspace root."""
    root = posixpath.normpath(mount_root)
    if workdir is None:
        return root

    if "\\" in workdir or ".." in workdir.split("/"):
        raise SandboxSecurityError(f"Invalid container workdir (path traversal rejected): {workdir}")

    candidate = workdir if workdir.startswith("/") else posixpath.join(root, workdir)
    normalized = posixpath.normpath(candidate)
    if normalized != root and not normalized.startswith(f"{root}/"):
        raise SandboxSecurityError(
            f"Container workdir '{workdir}' escapes workspace root '{root}'"
        )
    return normalized


def validate_sandbox_env(env: Mapping[str, str] | None) -> dict[str, str]:
    """Reject any environment variables that could leak Git/cloud/API credentials into sandbox."""
    if not env:
        return {"PYTHONDONTWRITEBYTECODE": "1", "PYTHONUNBUFFERED": "1"}

    sanitized: dict[str, str] = {"PYTHONDONTWRITEBYTECODE": "1", "PYTHONUNBUFFERED": "1"}
    for key, val in env.items():
        upper_key = key.upper()
        for forbidden in FORBIDDEN_ENV_KEY_PARTS:
            if forbidden in upper_key:
                raise SandboxSecurityError(
                    f"Credential-like environment variable '{key}' cannot be passed into sandbox"
                )
        sanitized[key] = val
    return sanitized


def _truncate_output(raw: bytes | str, max_bytes: int) -> str:
    data = raw.encode("utf-8", errors="replace") if isinstance(raw, str) else raw
    if len(data) <= max_bytes:
        return data.decode("utf-8", errors="replace")
    return data[:max_bytes].decode("utf-8", errors="replace") + "\n...[truncated]"


def _is_timeout_exception(exc: BaseException) -> bool:
    """Detect Python TimeoutError as well as docker-py/requests/urllib3 ReadTimeout errors."""
    if isinstance(exc, TimeoutError):
        return True
    return any("timeout" in cls.__name__.lower() for cls in type(exc).__mro__)


class SandboxRunner:
    """Hardened Docker-based isolated command executor with deterministic cleanup & audit hooks."""

    def __init__(
        self,
        *,
        config: SandboxConfig | None = None,
        docker_client: DockerClientProtocol | None = None,
        client_factory: Callable[[], DockerClientProtocol] | None = None,
    ) -> None:
        self._config = config or SandboxConfig()
        self._docker_client = docker_client
        self._client_factory = client_factory or _default_docker_client

    @property
    def config(self) -> SandboxConfig:
        return self._config

    def _get_client(self) -> DockerClientProtocol:
        if self._docker_client is None:
            self._docker_client = self._client_factory()
        return self._docker_client

    def _cleanup_container(
        self,
        container: DockerContainerProtocol,
        *,
        kill_first: bool,
    ) -> tuple[bool, str | None]:
        """Force-kill (if needed) and remove container, returning (cleanup_failed, error)."""
        errors: list[str] = []
        if kill_first:
            try:
                container.kill()
            except Exception as exc:  # noqa: BLE001
                errors.append(f"kill failed: {exc}")
        try:
            container.remove(force=True)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"remove failed: {exc}")

        if errors:
            return True, "; ".join(errors)
        return False, None

    async def run_command(
        self,
        *,
        host_workspace: Path,
        argv: list[str],
        workdir: str | None = None,
        env: Mapping[str, str] | None = None,
        timeout_seconds: float | None = None,
        pr_run_id: str | None = None,
        audit_callback: AuditCallback | None = None,
    ) -> SandboxCommandResult:
        """Execute an allowlisted command argv inside a hardened, credential-free container."""
        validated_argv = validate_command_argv(argv, self._config)
        validated_host_path = validate_host_workspace(host_workspace)
        validated_workdir = validate_container_workdir(workdir, self._config.workspace_mount_path)
        validated_env = validate_sandbox_env(env)
        effective_timeout = (
            timeout_seconds if timeout_seconds is not None else self._config.timeout_seconds
        )

        logger = get_logger("mergegate.sandbox", pr_run_id=pr_run_id)
        start = time.perf_counter()

        run_kwargs: dict[str, Any] = {
            "detach": True,
            "user": self._config.user,
            "working_dir": validated_workdir,
            "environment": validated_env,
            "network_mode": self._config.network_mode,
            "privileged": self._config.privileged,
            "cap_drop": list(self._config.cap_drop),
            "security_opt": list(self._config.security_opt),
            "read_only": self._config.read_only_root_fs,
            "pids_limit": self._config.pids_limit,
            "mem_limit": self._config.mem_limit,
            "nano_cpus": self._config.nano_cpus,
            "tmpfs": {"/tmp": f"size={self._config.tmpfs_size},noexec,nosuid"},
            "volumes": {
                validated_host_path: {
                    "bind": self._config.workspace_mount_path,
                    "mode": "rw",
                }
            },
        }

        container: DockerContainerProtocol | None = None
        try:
            client = self._get_client()
            container = await asyncio.to_thread(
                client.containers.run,
                self._config.image,
                validated_argv,
                **run_kwargs,
            )
        except Exception as exc:  # noqa: BLE001
            duration_ms = round((time.perf_counter() - start) * 1000.0, 3)
            result = SandboxCommandResult(
                argv=validated_argv,
                exit_code=-1,
                startup_failed=True,
                duration_ms=duration_ms,
                error=f"Container startup failed: {exc}",
            )
            logger.error("sandbox_startup_failed", argv=validated_argv, error=str(exc))
            if audit_callback is not None:
                audit_callback("sandbox_startup_failed", result.model_dump())
            return result

        container_id = getattr(container, "id", None)
        timed_out = False
        cancelled = False
        exit_code = -1
        error_msg: str | None = None
        stdout_text = ""
        stderr_text = ""

        try:
            wait_resp = await asyncio.wait_for(
                asyncio.to_thread(container.wait, timeout=effective_timeout + 5.0),
                timeout=effective_timeout,
            )
            exit_code = int((wait_resp or {}).get("StatusCode", -1))
        except asyncio.CancelledError:
            cancelled = True
            exit_code = 130
            error_msg = "Command execution cancelled"
            cleanup_failed, cleanup_error = await asyncio.shield(
                asyncio.to_thread(self._cleanup_container, container, kill_first=True)
            )
            duration_ms = round((time.perf_counter() - start) * 1000.0, 3)
            cancel_result = SandboxCommandResult(
                argv=validated_argv,
                exit_code=exit_code,
                cancelled=True,
                cleanup_failed=cleanup_failed,
                cleanup_error=cleanup_error,
                duration_ms=duration_ms,
                container_id=container_id,
                error=error_msg,
            )
            logger.warning(
                "sandbox_command_cancelled",
                argv=validated_argv,
                container_id=container_id,
                cleanup_failed=cleanup_failed,
            )
            if audit_callback is not None:
                audit_callback("sandbox_command_cancelled", cancel_result.model_dump())
            raise SandboxCancelledError(cancel_result) from None
        except Exception as exc:  # noqa: BLE001
            if _is_timeout_exception(exc):
                timed_out = True
                exit_code = 124
                error_msg = f"Command timed out after {effective_timeout}s"
                logger.warning(
                    "sandbox_command_timed_out",
                    argv=validated_argv,
                    container_id=container_id,
                    timeout_seconds=effective_timeout,
                )
            else:
                error_msg = f"Container wait error: {exc}"
                logger.error("sandbox_wait_error", argv=validated_argv, error=str(exc))

        if not cancelled:
            try:
                raw_stdout = await asyncio.to_thread(container.logs, stdout=True, stderr=False)
                raw_stderr = await asyncio.to_thread(container.logs, stdout=False, stderr=True)
                stdout_text = _truncate_output(raw_stdout, self._config.max_output_bytes)
                stderr_text = _truncate_output(raw_stderr, self._config.max_output_bytes)
            except Exception as exc:  # noqa: BLE001
                stderr_text = f"{stderr_text}\n[logs read error: {exc}]".strip()

        cleanup_failed, cleanup_error = await asyncio.to_thread(
            self._cleanup_container,
            container,
            kill_first=timed_out or (error_msg is not None),
        )
        duration_ms = round((time.perf_counter() - start) * 1000.0, 3)

        result = SandboxCommandResult(
            argv=validated_argv,
            exit_code=exit_code,
            stdout=stdout_text,
            stderr=stderr_text,
            timed_out=timed_out,
            cancelled=False,
            startup_failed=False,
            cleanup_failed=cleanup_failed,
            cleanup_error=cleanup_error,
            duration_ms=duration_ms,
            container_id=container_id,
            error=error_msg,
        )

        event_name = (
            "sandbox_command_timed_out"
            if timed_out
            else ("sandbox_cleanup_failed" if cleanup_failed else "sandbox_command_completed")
        )
        logger.info(
            event_name,
            argv=validated_argv,
            exit_code=result.exit_code,
            timed_out=result.timed_out,
            cleanup_failed=result.cleanup_failed,
            duration_ms=result.duration_ms,
            container_id=container_id,
        )
        if audit_callback is not None:
            audit_callback(event_name, result.model_dump())
        return result
