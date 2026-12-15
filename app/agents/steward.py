from __future__ import annotations

import difflib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from app.agents.base import BaseAgent
from app.agents.reviewer import ReviewIssue
from app.core.guardrails import GuardrailResult, TestTamperingGuardrail
from app.core.llm_router import (
    LLMMessage,
    LLMResponse,
    LLMRouter,
    ModelTier,
    TokenBudgetExceededError,
)
from app.core.sandbox import (
    AuditCallback,
    SandboxCommandResult,
    SandboxRunner,
    SandboxSecurityError,
)
from app.logging import get_logger
from app.policy.schema import PRPolicy

StewardActionType = Literal["read_file", "apply_patch", "run_command", "finish", "escalate"]
StewardOutcomeStatus = Literal["FIXED", "ESCALATE_TO_HUMAN"]

FORBIDDEN_WORKSPACE_WRITE_PATHS: frozenset[str] = frozenset({".pr-policy.yaml"})


class WorkspaceSecurityError(ValueError):
    """Raised when Steward attempts path traversal, forbidden file write, or oversized patch."""


class StewardToolAction(BaseModel):
    """Structured ReAct step emitted by StewardAgent."""

    thought: str = ""
    action: StewardActionType
    path: str | None = None
    start_line: int = Field(default=1, ge=1)
    end_line: int = Field(default=200, ge=1)
    old_text: str | None = None
    new_text: str | None = None
    argv: list[str] | None = None
    summary: str = ""
    reason: str = ""


class StewardStepTrace(BaseModel):
    """Telemetry for a single ReAct step inside a Steward attempt."""

    attempt: int
    step: int
    action: StewardActionType
    model: str
    tier: str
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    cost_usd: float
    latency_ms: float
    observation_summary: str


class StewardOutcome(BaseModel):
    """Final result of a Steward auto-fix session (never approves or pushes directly)."""

    status: StewardOutcomeStatus
    summary: str
    attempts_used: int
    exported_patch: str | None = None
    guardrail_result: GuardrailResult | None = None
    verification_results: list[SandboxCommandResult] = Field(default_factory=list)
    escalation_reason: str | None = None
    step_traces: list[StewardStepTrace] = Field(default_factory=list)
    total_prompt_tokens: int = 0
    total_completion_tokens: int = 0
    total_cost_usd: float = 0.0


@dataclass(frozen=True, slots=True)
class _FileSnapshot:
    content: str


class IsolatedWorkspace:
    """Path-confined workspace managing baseline snapshots, patches, diffs, and clean rollback."""

    def __init__(
        self,
        root: Path,
        *,
        max_patch_bytes: int = 65_536,
    ) -> None:
        self._root = root.resolve()
        if not self._root.exists() or not self._root.is_dir():
            raise WorkspaceSecurityError(f"Workspace root does not exist: {self._root}")
        self._max_patch_bytes = max_patch_bytes
        self._baseline: dict[str, _FileSnapshot] = self._capture_snapshot()
        self._cumulative_patch_bytes = 0

    @property
    def root(self) -> Path:
        return self._root

    def _capture_snapshot(self) -> dict[str, _FileSnapshot]:
        snapshot: dict[str, _FileSnapshot] = {}
        for item in sorted(self._root.rglob("*")):
            if not item.is_file():
                continue
            rel = item.relative_to(self._root).as_posix()
            if rel.startswith(".git/") or rel == ".git" or "/__pycache__/" in f"/{rel}/":
                continue
            try:
                text = item.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            snapshot[rel] = _FileSnapshot(content=text)
        return snapshot

    def safe_resolve(self, relative_path: str, *, for_write: bool = False) -> tuple[str, Path]:
        """Resolve a workspace-relative path strictly inside root, rejecting traversal/escapes."""
        if not relative_path or not relative_path.strip():
            raise WorkspaceSecurityError("File path cannot be empty")
        cleaned = relative_path.replace("\\", "/").strip()
        if cleaned.startswith("/") or (len(cleaned) >= 2 and cleaned[1] == ":"):
            raise WorkspaceSecurityError(f"Absolute paths are forbidden: {relative_path}")

        parts = [p for p in cleaned.split("/") if p]
        if any(p == ".." for p in parts):
            raise WorkspaceSecurityError(f"Path traversal ('..') is forbidden: {relative_path}")
        if parts and parts[0] == ".git":
            raise WorkspaceSecurityError(f"Access to .git metadata is forbidden: {relative_path}")

        candidate = (self._root / cleaned).resolve()
        try:
            rel_posix = candidate.relative_to(self._root).as_posix()
        except ValueError as exc:
            raise WorkspaceSecurityError(
                f"Resolved path escapes workspace root: {relative_path}"
            ) from exc

        if for_write and rel_posix in FORBIDDEN_WORKSPACE_WRITE_PATHS:
            raise WorkspaceSecurityError(f"Writing to protected file '{rel_posix}' is forbidden")

        return rel_posix, candidate

    def read_file(self, relative_path: str, *, start_line: int = 1, end_line: int = 200) -> str:
        """Read a bounded slice of lines from a workspace file."""
        rel_posix, path = self.safe_resolve(relative_path, for_write=False)
        if not path.exists() or not path.is_file():
            raise FileNotFoundError(f"File not found in workspace: {rel_posix}")

        lines = path.read_text(encoding="utf-8").splitlines()
        clamped_start = max(1, start_line)
        clamped_end = min(len(lines), max(clamped_start, end_line))
        selected = lines[clamped_start - 1 : clamped_end]
        numbered = [f"{i}: {line}" for i, line in enumerate(selected, start=clamped_start)]
        return "\n".join(numbered)

    def apply_patch(self, relative_path: str, *, old_text: str, new_text: str) -> str:
        """Apply a bounded search-and-replace patch inside the isolated workspace."""
        patch_size = len(old_text.encode("utf-8")) + len(new_text.encode("utf-8"))
        if patch_size > self._max_patch_bytes:
            raise WorkspaceSecurityError(
                f"Patch size ({patch_size} bytes) exceeds max_patch_bytes ({self._max_patch_bytes})"
            )
        if self._cumulative_patch_bytes + patch_size > self._max_patch_bytes * 4:
            raise WorkspaceSecurityError("Cumulative patch bytes limit exceeded for workspace")

        rel_posix, path = self.safe_resolve(relative_path, for_write=True)

        if not path.exists():
            if old_text != "":
                raise FileNotFoundError(
                    f"Cannot replace text in non-existent file '{rel_posix}'"
                )
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(new_text, encoding="utf-8")
            self._cumulative_patch_bytes += patch_size
            return f"Created '{rel_posix}' ({len(new_text)} chars)"

        current = path.read_text(encoding="utf-8")
        if old_text == "":
            raise WorkspaceSecurityError(
                f"old_text must be non-empty when modifying existing file '{rel_posix}'"
            )
        if old_text not in current:
            raise ValueError(f"Target old_text not found in '{rel_posix}'")

        updated = current.replace(old_text, new_text, 1)
        path.write_text(updated, encoding="utf-8")
        self._cumulative_patch_bytes += patch_size
        return f"Patched '{rel_posix}' successfully"

    def compute_unified_diff(self) -> str:
        """Compute git-style unified diff comparing current workspace files to baseline snapshot."""
        current = self._capture_snapshot()
        all_paths = sorted(set(self._baseline.keys()) | set(current.keys()))
        diff_chunks: list[str] = []

        for rel in all_paths:
            old_snap = self._baseline.get(rel)
            new_snap = current.get(rel)
            if old_snap is not None and new_snap is not None and old_snap.content == new_snap.content:
                continue

            old_lines = old_snap.content.splitlines(keepends=True) if old_snap else []
            new_lines = new_snap.content.splitlines(keepends=True) if new_snap else []

            header_lines = [f"diff --git a/{rel} b/{rel}\n"]
            if old_snap is None:
                header_lines.append("new file mode 100644\n")
                from_label = "/dev/null"
                to_label = f"b/{rel}"
            elif new_snap is None:
                header_lines.append("deleted file mode 100644\n")
                from_label = f"a/{rel}"
                to_label = "/dev/null"
            else:
                from_label = f"a/{rel}"
                to_label = f"b/{rel}"

            body = list(
                difflib.unified_diff(
                    old_lines,
                    new_lines,
                    fromfile=from_label,
                    tofile=to_label,
                )
            )
            normalized_body: list[str] = []
            for diff_line in body:
                if diff_line.endswith("\n"):
                    normalized_body.append(diff_line)
                else:
                    normalized_body.append(f"{diff_line}\n\\ No newline at end of file\n")
            chunk = "".join(header_lines) + "".join(normalized_body)
            if chunk and not chunk.endswith("\n"):
                chunk += "\n"
            diff_chunks.append(chunk)

        return "".join(diff_chunks)

    def discard_changes(self) -> None:
        """Restore workspace completely to its immutable baseline snapshot."""
        current = self._capture_snapshot()
        # Remove newly added files
        for rel in set(current.keys()) - set(self._baseline.keys()):
            target = self._root / rel
            if target.exists():
                target.unlink()

        # Restore modified or deleted baseline files
        for rel, snap in self._baseline.items():
            target = self._root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(snap.content, encoding="utf-8")

        self._cumulative_patch_bytes = 0


class StewardAgent(BaseAgent):
    """Sandboxed auto-fix agent with strict Separation of Duties (no approve/merge/push rights)."""

    agent_name: str = "steward"

    def __init__(
        self,
        *,
        llm_router: LLMRouter,
        sandbox_runner: SandboxRunner,
        guardrail: TestTamperingGuardrail | None = None,
        enforce_forbid_test_deletion: bool = True,
        max_steps_per_attempt: int = 8,
    ) -> None:
        super().__init__(llm_router=llm_router)
        self._sandbox = sandbox_runner
        self._guardrail = guardrail or TestTamperingGuardrail()
        self._enforce_forbid_test_deletion = enforce_forbid_test_deletion
        self._max_steps_per_attempt = max_steps_per_attempt

    async def fix(
        self,
        *,
        workspace: IsolatedWorkspace,
        policy: PRPolicy,
        issues: list[ReviewIssue],
        verify_commands: list[list[str]],
        pr_run_id: str | None = None,
        initial_used_tokens: int = 0,
        audit_callback: AuditCallback | None = None,
    ) -> StewardOutcome:
        """Execute bounded ReAct fix-verify attempts inside an isolated workspace & sandbox.

        Retry counting semantics:
            `policy.limits.max_steward_retries` counts complete fix-verify attempts.
            Each attempt allows up to `max_steps_per_attempt` ReAct tool steps.
        """
        logger = get_logger("mergegate.agents.steward", pr_run_id=pr_run_id)
        max_retries = policy.limits.max_steward_retries
        token_budget = policy.limits.max_tokens_per_pr
        guardrail_enabled = self._enforce_forbid_test_deletion or policy.steward.forbid_test_deletion

        if not policy.steward.enabled:
            return StewardOutcome(
                status="ESCALATE_TO_HUMAN",
                summary="Steward auto-fix is disabled by repository policy.",
                attempts_used=0,
                escalation_reason="steward_disabled",
            )

        if max_retries <= 0:
            return StewardOutcome(
                status="ESCALATE_TO_HUMAN",
                summary="Steward retry limit is set to 0.",
                attempts_used=0,
                escalation_reason="max_retries_zero",
            )

        step_traces: list[StewardStepTrace] = []
        verification_results: list[SandboxCommandResult] = []
        total_prompt = 0
        total_completion = 0
        total_cost = 0.0
        used_tokens = initial_used_tokens
        last_failure_feedback = ""

        def _escalate(
            *,
            reason: str,
            summary: str,
            attempts_used: int,
            guardrail_result: GuardrailResult | None = None,
        ) -> StewardOutcome:
            workspace.discard_changes()
            logger.warning(
                "steward_escalated_to_human",
                reason=reason,
                attempts_used=attempts_used,
            )
            return StewardOutcome(
                status="ESCALATE_TO_HUMAN",
                summary=summary,
                attempts_used=attempts_used,
                exported_patch=None,
                guardrail_result=guardrail_result,
                verification_results=verification_results,
                escalation_reason=reason,
                step_traces=step_traces,
                total_prompt_tokens=total_prompt,
                total_completion_tokens=total_completion,
                total_cost_usd=round(total_cost, 8),
            )

        def _record_step(
            attempt: int,
            step: int,
            action: StewardActionType,
            llm_resp: LLMResponse,
            obs_summary: str,
        ) -> None:
            nonlocal total_prompt, total_completion, total_cost, used_tokens
            total_prompt += llm_resp.usage.prompt_tokens
            total_completion += llm_resp.usage.completion_tokens
            total_cost += llm_resp.usage.cost_usd
            used_tokens += llm_resp.usage.total_tokens
            step_traces.append(
                StewardStepTrace(
                    attempt=attempt,
                    step=step,
                    action=action,
                    model=llm_resp.model,
                    tier=llm_resp.tier.value,
                    prompt_tokens=llm_resp.usage.prompt_tokens,
                    completion_tokens=llm_resp.usage.completion_tokens,
                    total_tokens=llm_resp.usage.total_tokens,
                    cost_usd=llm_resp.usage.cost_usd,
                    latency_ms=llm_resp.usage.latency_ms,
                    observation_summary=obs_summary[:500],
                )
            )

        for attempt in range(1, max_retries + 1):
            messages = self._build_initial_messages(
                issues=issues,
                verify_commands=verify_commands,
                allowed_fixes=policy.steward.allowed_fixes,
                attempt=attempt,
                max_retries=max_retries,
                previous_failure=last_failure_feedback,
            )

            attempt_finished = False
            finish_summary = ""

            for step in range(1, self._max_steps_per_attempt + 1):
                try:
                    agent_res = await self._invoke_structured(
                        tier=ModelTier.BALANCED,
                        messages=messages,
                        response_model=StewardToolAction,
                        pr_run_id=pr_run_id,
                        used_tokens=used_tokens,
                        token_budget=token_budget,
                    )
                except TokenBudgetExceededError:
                    return _escalate(
                        reason="token_budget_exceeded",
                        summary="Stopped auto-fix because PR token budget was exhausted.",
                        attempts_used=attempt,
                    )

                tool_call = agent_res.output
                messages.append(
                    LLMMessage(role="assistant", content=tool_call.model_dump_json())
                )

                if tool_call.action == "escalate":
                    _record_step(
                        attempt,
                        step,
                        tool_call.action,
                        agent_res.llm_response,
                        f"Escalated: {tool_call.reason}",
                    )
                    return _escalate(
                        reason=tool_call.reason or "steward_requested_escalation",
                        summary=tool_call.reason or "Steward requested human escalation.",
                        attempts_used=attempt,
                    )

                if tool_call.action == "read_file":
                    try:
                        content = workspace.read_file(
                            tool_call.path or "",
                            start_line=tool_call.start_line,
                            end_line=tool_call.end_line,
                        )
                        obs = f"File content:\n{content}"
                    except (WorkspaceSecurityError, FileNotFoundError) as exc:
                        obs = f"Tool error (read_file rejected): {exc}"
                    _record_step(attempt, step, tool_call.action, agent_res.llm_response, obs)
                    messages.append(LLMMessage(role="user", content=obs))
                    continue

                if tool_call.action == "apply_patch":
                    try:
                        obs = workspace.apply_patch(
                            tool_call.path or "",
                            old_text=tool_call.old_text or "",
                            new_text=tool_call.new_text or "",
                        )
                    except (WorkspaceSecurityError, FileNotFoundError, ValueError) as exc:
                        obs = f"Tool error (apply_patch rejected): {exc}"
                    _record_step(attempt, step, tool_call.action, agent_res.llm_response, obs)
                    messages.append(LLMMessage(role="user", content=obs))
                    continue

                if tool_call.action == "run_command":
                    current_diff = workspace.compute_unified_diff()
                    if guardrail_enabled and current_diff:
                        g_res = self._guardrail.inspect(current_diff)
                        if not g_res.passed:
                            _record_step(
                                attempt,
                                step,
                                tool_call.action,
                                agent_res.llm_response,
                                "Blocked by TestTamperingGuardrail before command execution",
                            )
                            return _escalate(
                                reason="guardrail_violation",
                                summary=(
                                    "Test tampering guardrail blocked patch before verification: "
                                    + "; ".join(v.rule_id for v in g_res.violations)
                                ),
                                attempts_used=attempt,
                                guardrail_result=g_res,
                            )

                    try:
                        cmd_res = await self._sandbox.run_command(
                            host_workspace=workspace.root,
                            argv=tool_call.argv or [],
                            pr_run_id=pr_run_id,
                            audit_callback=audit_callback,
                        )
                        obs = (
                            f"exit_code={cmd_res.exit_code} timed_out={cmd_res.timed_out}\n"
                            f"stdout:\n{cmd_res.stdout}\nstderr:\n{cmd_res.stderr}"
                        )
                    except SandboxSecurityError as exc:
                        obs = f"Tool error (run_command rejected): {exc}"
                    _record_step(attempt, step, tool_call.action, agent_res.llm_response, obs)
                    messages.append(LLMMessage(role="user", content=obs))
                    continue

                if tool_call.action == "finish":
                    attempt_finished = True
                    finish_summary = tool_call.summary or "Applied fix and ready for verification."
                    _record_step(
                        attempt,
                        step,
                        tool_call.action,
                        agent_res.llm_response,
                        finish_summary,
                    )
                    break

            # End of ReAct steps for this attempt: check diff -> guardrail -> verification
            current_diff = workspace.compute_unified_diff()
            if not current_diff.strip():
                last_failure_feedback = (
                    "No file changes were produced in workspace. Apply a valid patch or escalate."
                )
                continue

            guardrail_result: GuardrailResult | None = None
            if guardrail_enabled:
                guardrail_result = self._guardrail.inspect(current_diff)
                if not guardrail_result.passed:
                    return _escalate(
                        reason="guardrail_violation",
                        summary=(
                            "Test tampering guardrail rejected Steward patch: "
                            + "; ".join(v.rule_id for v in guardrail_result.violations)
                        ),
                        attempts_used=attempt,
                        guardrail_result=guardrail_result,
                    )

            # Run verification commands only AFTER guardrail passes
            all_verified = True
            attempt_failures: list[str] = []
            for argv in verify_commands:
                try:
                    v_res = await self._sandbox.run_command(
                        host_workspace=workspace.root,
                        argv=argv,
                        pr_run_id=pr_run_id,
                        audit_callback=audit_callback,
                    )
                except SandboxSecurityError as exc:
                    return _escalate(
                        reason="verification_command_rejected",
                        summary=f"Verification command rejected by sandbox policy: {exc}",
                        attempts_used=attempt,
                        guardrail_result=guardrail_result,
                    )

                verification_results.append(v_res)
                if not v_res.succeeded:
                    all_verified = False
                    attempt_failures.append(
                        f"Command {argv} failed (exit={v_res.exit_code}, "
                        f"timed_out={v_res.timed_out}, startup_failed={v_res.startup_failed}, "
                        f"cleanup_failed={v_res.cleanup_failed}): "
                        f"{v_res.cleanup_error or v_res.error or v_res.stderr or v_res.stdout}"
                    )
                    break

            if all_verified:
                logger.info(
                    "steward_fix_verified",
                    attempts_used=attempt,
                    verified_commands=len(verify_commands),
                )
                return StewardOutcome(
                    status="FIXED",
                    summary=finish_summary if attempt_finished else "Verified fix applied.",
                    attempts_used=attempt,
                    exported_patch=current_diff,
                    guardrail_result=guardrail_result,
                    verification_results=verification_results,
                    step_traces=step_traces,
                    total_prompt_tokens=total_prompt,
                    total_completion_tokens=total_completion,
                    total_cost_usd=round(total_cost, 8),
                )

            last_failure_feedback = "\n".join(attempt_failures)

        return _escalate(
            reason="max_retries_exceeded",
            summary=(
                f"Steward could not produce a verified fix within {max_retries} attempt(s). "
                f"Last failure: {last_failure_feedback}"
            ),
            attempts_used=max_retries,
        )

    @staticmethod
    def _build_initial_messages(
        *,
        issues: list[ReviewIssue],
        verify_commands: list[list[str]],
        allowed_fixes: list[str],
        attempt: int,
        max_retries: int,
        previous_failure: str,
    ) -> list[LLMMessage]:
        issues_json = json.dumps([i.model_dump() for i in issues], ensure_ascii=False, indent=2)
        system_prompt = (
            "You are MergeGate's PR Steward Agent operating inside an isolated, credential-free "
            "sandbox. Your job is strictly limited to fixing allowed issues "
            f"({', '.join(allowed_fixes)}).\n"
            "STRICT RULES:\n"
            "- Never delete, rename, skip, xfail, comment out, or weaken tests or assertions.\n"
            "- Never modify test config files or .pr-policy.yaml.\n"
            "- Only use relative paths inside the workspace.\n"
            "- Only invoke allowlisted commands via argv arrays (never shell strings).\n"
            "Respond with ONLY a JSON object matching StewardToolAction:\n"
            '{"thought": "...", "action": "read_file"|"apply_patch"|"run_command"|"finish"|"escalate", '
            '"path": "...", "start_line": 1, "end_line": 200, "old_text": "...", "new_text": "...", '
            '"argv": ["pytest", "-q"], "summary": "...", "reason": "..."}'
        )
        user_prompt = (
            f"Attempt {attempt}/{max_retries}\n"
            f"Verification commands to pass: {verify_commands}\n"
            f"Auto-fixable issues:\n{issues_json}\n"
            + (f"\nPrevious verification failure:\n{previous_failure}\n" if previous_failure else "")
        )
        return [
            LLMMessage(role="system", content=system_prompt),
            LLMMessage(role="user", content=user_prompt),
        ]
