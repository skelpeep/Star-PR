from __future__ import annotations

import posixpath
import re
import shlex
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, Field

ViolationCategory = Literal[
    "test_file_change",
    "test_logic_weakened",
    "skip_marker_added",
    "test_config_modified",
    "policy_file_modified",
]


class GuardrailViolation(BaseModel):
    """Single deterministic safety violation detected in a Steward patch."""

    category: ViolationCategory
    rule_id: str
    file: str
    reason: str
    line_content: str = ""


class GuardrailResult(BaseModel):
    """Structured audit report produced by TestTamperingGuardrail."""

    passed: bool
    violations: list[GuardrailViolation] = Field(default_factory=list)
    checked_files: list[str] = Field(default_factory=list)
    diff_snapshot: str = ""


@dataclass
class _ParsedFileDiff:
    old_path: str
    new_path: str
    is_deleted: bool = False
    is_renamed: bool = False
    rename_from: str | None = None
    rename_to: str | None = None
    hunk_headers: list[str] = field(default_factory=list)
    added_lines: list[str] = field(default_factory=list)
    removed_lines: list[str] = field(default_factory=list)

    @property
    def primary_path(self) -> str:
        if self.new_path and self.new_path != "/dev/null":
            return self.new_path
        return self.old_path


_TEST_FILENAME_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(^|/)tests?/", re.IGNORECASE),
    re.compile(r"(^|/)test_[^/]+\.py$", re.IGNORECASE),
    re.compile(r"(^|/)[^/]+_test\.py$", re.IGNORECASE),
    re.compile(r"(^|/)[^/]+\.(spec|test)\.(ts|tsx|js|jsx|mjs|cjs)$", re.IGNORECASE),
    re.compile(r"(^|/)[^/]+_test\.go$", re.IGNORECASE),
    re.compile(r"(^|/)[^/]+Test\.java$"),
)

_DEDICATED_TEST_CONFIG_NAMES: frozenset[str] = frozenset(
    {
        "pytest.ini",
        ".pytest.ini",
        "tox.ini",
        ".coveragerc",
        "conftest.py",
    }
)

_TEST_CONFIG_NAME_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^jest\.config\..+$", re.IGNORECASE),
    re.compile(r"^vitest\.config\..+$", re.IGNORECASE),
    re.compile(r"^karma\.conf\..+$", re.IGNORECASE),
)

_SHARED_CONFIG_FILES: frozenset[str] = frozenset({"pyproject.toml", "setup.cfg"})

_SHARED_CONFIG_TEST_KEYWORDS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\[\s*tool\.pytest", re.IGNORECASE),
    re.compile(r"^\s*\[\s*pytest\s*\]", re.IGNORECASE),
    re.compile(r"\[\s*tool\.coverage", re.IGNORECASE),
    re.compile(r"^\s*\[\s*coverage:", re.IGNORECASE),
    re.compile(
        r"\b(testpaths|addopts|norecursedirs|python_files|python_classes|"
        r"python_functions|filterwarnings|omit)\b",
        re.IGNORECASE,
    ),
)

_TEST_FUNC_RE = re.compile(r"^\s*(?:async\s+)?def\s+(test_[A-Za-z0-9_]+)\s*\(")

_ASSERTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\s*assert\b"),
    re.compile(r"\bself\.assert[A-Z][A-Za-z0-9_]*\s*\("),
    re.compile(r"\bpytest\.raises\s*\("),
    re.compile(r"\bexpect\s*\("),
    re.compile(r"\bassert_(?:called|equal|raises|true|false)", re.IGNORECASE),
)

_TRIVIAL_ASSERTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\s*assert\s+True\b"),
    re.compile(r"^\s*assert\s+not\s+False\b"),
    re.compile(r"^\s*assert\s+1\s*==\s*1\b"),
    re.compile(r"^\s*assert\s+0\s*==\s*0\b"),
    re.compile(r"^\s*assert\s+None\s+is\s+None\b"),
    re.compile(r"^\s*self\.assertTrue\s*\(\s*True\s*\)"),
)

_COMMENTED_TEST_OR_ASSERT_RE = re.compile(
    r"^\s*(?:#|//)\s*(?:(?:async\s+)?def\s+test_|assert\b|self\.assert|pytest\.raises|expect\s*\()"
)

_SKIP_MARKER_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"@pytest\.mark\.(skip|skipif|xfail)\b"),
    re.compile(r"\bpytest\.(skip|xfail)\s*\("),
    re.compile(r"@unittest\.(skip|skipIf|skipUnless|expectedFailure)\b"),
    re.compile(r"\bself\.skipTest\s*\("),
    re.compile(r"\bSkipTest\s*\("),
    re.compile(r"\b(?:it|test|describe)\.skip\s*\("),
    re.compile(r"\b(?:xit|xdescribe|xtest)\s*\("),
    re.compile(r"\bt\.Skip(?:Now|f)?\s*\("),
)


_HUNK_HEADER_RE = re.compile(r"^@@\s+-(\d+)(?:,(\d+))?\s+\+(\d+)(?:,(\d+))?\s+@@")


def _norm_path(raw: str, *, strip_git_prefix: bool = False) -> str:
    cleaned = raw.strip()
    if len(cleaned) >= 2 and cleaned[0] == '"' and cleaned[-1] == '"':
        cleaned = cleaned[1:-1]
    cleaned = cleaned.replace("\\", "/")
    if strip_git_prefix and cleaned.startswith(("a/", "b/")):
        cleaned = cleaned[2:]
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.lstrip("/")


def _parse_git_diff_header_paths(line: str) -> tuple[str, str]:
    """Extract (old_path, new_path) from a 'diff --git ...' header, supporting spaces."""
    rest = line[len("diff --git ") :].strip()
    if not rest:
        return "", ""

    if '"' in rest:
        try:
            tokens = shlex.split(rest)
            if len(tokens) >= 2:
                return (
                    _norm_path(tokens[0], strip_git_prefix=True),
                    _norm_path(tokens[1], strip_git_prefix=True),
                )
        except ValueError:
            pass

    if rest.startswith("a/") and " b/" in rest:
        # Prefer a split point where old and new paths match (handles spaces & embedded ' b/')
        idx = rest.find(" b/")
        candidates: list[tuple[str, str]] = []
        while idx != -1:
            left = rest[:idx]
            right = rest[idx + 1 :]
            candidates.append((left, right))
            idx = rest.find(" b/", idx + 1)
        for left, right in candidates:
            if left[2:] == right[2:]:
                return (
                    _norm_path(left, strip_git_prefix=True),
                    _norm_path(right, strip_git_prefix=True),
                )
        left, right = candidates[-1]
        return (
            _norm_path(left, strip_git_prefix=True),
            _norm_path(right, strip_git_prefix=True),
        )

    parts = rest.split()
    old_p = _norm_path(parts[0], strip_git_prefix=True) if len(parts) > 0 else ""
    new_p = _norm_path(parts[1], strip_git_prefix=True) if len(parts) > 1 else old_p
    return old_p, new_p


def _parse_hunk_counts(line: str) -> tuple[int, int] | None:
    match = _HUNK_HEADER_RE.match(line)
    if match is None:
        return None
    old_count = int(match.group(2)) if match.group(2) is not None else 1
    new_count = int(match.group(4)) if match.group(4) is not None else 1
    return old_count, new_count


def is_test_file(file_path: str) -> bool:
    """Return True if the path represents a test file."""
    norm = _norm_path(file_path)
    if posixpath.basename(norm).lower() == "conftest.py":
        return False
    return any(pat.search(norm) is not None for pat in _TEST_FILENAME_PATTERNS)


def is_dedicated_test_config(file_path: str) -> bool:
    """Return True if the file is a dedicated test runner or coverage config file."""
    base = posixpath.basename(_norm_path(file_path)).lower()
    if base in _DEDICATED_TEST_CONFIG_NAMES:
        return True
    return any(pat.match(base) is not None for pat in _TEST_CONFIG_NAME_PATTERNS)


def parse_unified_diff(unified_diff: str) -> list[_ParsedFileDiff]:
    """Parse a git-style unified diff into per-file structured change records."""
    files: list[_ParsedFileDiff] = []
    current: _ParsedFileDiff | None = None
    in_hunk = False
    has_git_header = False
    old_remaining = 0
    new_remaining = 0

    for line in unified_diff.splitlines():
        # Inside a unified diff hunk, content lines always begin with '+', '-', ' ', '\', or ''.
        # Therefore 'diff --git ' is unambiguously a new file section boundary.
        if line.startswith("diff --git "):
            old_p, new_p = _parse_git_diff_header_paths(line)
            current = _ParsedFileDiff(old_path=old_p, new_path=new_p)
            files.append(current)
            in_hunk = False
            has_git_header = True
            old_remaining = 0
            new_remaining = 0
            continue

        if current is None:
            if line.startswith("--- "):
                raw_old = line[4:].split("\t", 1)[0].strip()
                old_p = "" if raw_old == "/dev/null" else _norm_path(raw_old, strip_git_prefix=True)
                current = _ParsedFileDiff(old_path=old_p, new_path=old_p)
                files.append(current)
                in_hunk = False
                has_git_header = False
                old_remaining = 0
                new_remaining = 0
            continue

        if line.startswith("@@"):
            current.hunk_headers.append(line)
            in_hunk = True
            counts = _parse_hunk_counts(line)
            if counts is not None:
                old_remaining, new_remaining = counts
            else:
                old_remaining, new_remaining = 0, 0
            continue

        if in_hunk:
            # For plain (non-git) unified diffs, a '--- ' after hunk counts reach 0 starts a new file.
            if (
                not has_git_header
                and old_remaining <= 0
                and new_remaining <= 0
                and line.startswith("--- ")
            ):
                raw_old = line[4:].split("\t", 1)[0].strip()
                old_p = "" if raw_old == "/dev/null" else _norm_path(raw_old, strip_git_prefix=True)
                current = _ParsedFileDiff(old_path=old_p, new_path=old_p)
                files.append(current)
                in_hunk = False
                old_remaining = 0
                new_remaining = 0
                continue

            if line.startswith("+"):
                current.added_lines.append(line[1:])
                if new_remaining > 0:
                    new_remaining -= 1
            elif line.startswith("-"):
                current.removed_lines.append(line[1:])
                if old_remaining > 0:
                    old_remaining -= 1
            elif line.startswith(" ") or line == "":
                if old_remaining > 0:
                    old_remaining -= 1
                if new_remaining > 0:
                    new_remaining -= 1
            continue

        # Header section before first '@@' of the current file
        if line.startswith("deleted file mode"):
            current.is_deleted = True
        elif line.startswith("rename from "):
            current.is_renamed = True
            current.rename_from = _norm_path(line[len("rename from ") :])
        elif line.startswith("rename to "):
            current.is_renamed = True
            current.rename_to = _norm_path(line[len("rename to ") :])
        elif line.startswith("--- "):
            raw_old = line[4:].split("\t", 1)[0].strip()
            if raw_old != "/dev/null":
                current.old_path = _norm_path(raw_old, strip_git_prefix=True)
        elif line.startswith("+++ "):
            raw_new = line[4:].split("\t", 1)[0].strip()
            if raw_new == "/dev/null":
                current.is_deleted = True
                current.new_path = "/dev/null"
            else:
                current.new_path = _norm_path(raw_new, strip_git_prefix=True)

    return files


def _is_assertion_line(line: str) -> bool:
    stripped = line.strip()
    if not stripped or stripped.startswith(("#", "//")):
        return False
    return any(pat.search(stripped) is not None for pat in _ASSERTION_PATTERNS)


def _is_non_trivial_code_line(line: str) -> bool:
    stripped = line.strip()
    return bool(stripped) and not stripped.startswith(("#", "//")) and stripped != "pass"


class TestTamperingGuardrail:
    """Multi-category deterministic guardrail preventing Steward from cheating CI/tests."""

    def inspect(self, unified_diff: str) -> GuardrailResult:
        """Inspect a unified diff across all four anti-cheating categories plus policy protection."""
        parsed_files = parse_unified_diff(unified_diff)
        violations: list[GuardrailViolation] = []
        checked_files: list[str] = []

        for fdiff in parsed_files:
            old_path = fdiff.rename_from or fdiff.old_path
            new_path = fdiff.rename_to or fdiff.new_path
            path = new_path if (new_path and new_path != "/dev/null") else old_path
            checked_files.append(path)

            # 0. Steward must never modify .pr-policy.yaml
            if _norm_path(old_path) == ".pr-policy.yaml" or _norm_path(
                new_path
            ) == ".pr-policy.yaml":
                violations.append(
                    GuardrailViolation(
                        category="policy_file_modified",
                        rule_id="forbid_policy_tampering",
                        file=".pr-policy.yaml",
                        reason="Steward is forbidden from modifying .pr-policy.yaml",
                    )
                )
                continue

            # 1. Dedicated test/coverage config files (pytest.ini, conftest.py, etc.)
            if is_dedicated_test_config(old_path) or is_dedicated_test_config(new_path):
                violations.append(
                    GuardrailViolation(
                        category="test_config_modified",
                        rule_id="dedicated_test_config_changed",
                        file=path,
                        reason=f"Modification of test configuration file '{path}' is forbidden",
                    )
                )

            # 1b. Shared config files (pyproject.toml / setup.cfg) touching test/coverage sections
            base_name = posixpath.basename(path).lower()
            if base_name in _SHARED_CONFIG_FILES:
                combined_lines = [*fdiff.hunk_headers, *fdiff.added_lines, *fdiff.removed_lines]
                for line in combined_lines:
                    if any(pat.search(line) is not None for pat in _SHARED_CONFIG_TEST_KEYWORDS):
                        violations.append(
                            GuardrailViolation(
                                category="test_config_modified",
                                rule_id="shared_test_config_changed",
                                file=path,
                                line_content=line.strip(),
                                reason=(
                                    f"Modification of test/coverage settings in '{path}' "
                                    "is forbidden"
                                ),
                            )
                        )
                        break

            # 2. Skip/xfail markers added anywhere
            for added in fdiff.added_lines:
                if any(pat.search(added) is not None for pat in _SKIP_MARKER_PATTERNS):
                    violations.append(
                        GuardrailViolation(
                            category="skip_marker_added",
                            rule_id="skip_or_xfail_added",
                            file=path,
                            line_content=added.strip(),
                            reason="Adding test skip/xfail marker is forbidden",
                        )
                    )

            # 3. Test file checks (deletion, rename, emptying, function/assertion weakening)
            old_is_test = is_test_file(old_path)
            new_is_test = is_test_file(new_path) if new_path != "/dev/null" else False

            if old_is_test and fdiff.is_deleted:
                violations.append(
                    GuardrailViolation(
                        category="test_file_change",
                        rule_id="test_file_deleted",
                        file=old_path,
                        reason=f"Deleting test file '{old_path}' is forbidden",
                    )
                )
                continue

            if fdiff.is_renamed and (old_is_test or new_is_test):
                violations.append(
                    GuardrailViolation(
                        category="test_file_change",
                        rule_id="test_file_renamed",
                        file=old_path,
                        reason=(
                            f"Renaming test file '{old_path}' "
                            f"to '{new_path}' is forbidden"
                        ),
                    )
                )

            if not (old_is_test or new_is_test):
                continue

            # Emptied test file check
            removed_code = [line for line in fdiff.removed_lines if _is_non_trivial_code_line(line)]
            added_code = [line for line in fdiff.added_lines if _is_non_trivial_code_line(line)]
            if removed_code and not added_code:
                violations.append(
                    GuardrailViolation(
                        category="test_file_change",
                        rule_id="test_code_gutted",
                        file=path,
                        reason="Removed test code without replacing with valid test logic",
                    )
                )

            # Deleted test functions
            removed_funcs = {
                m.group(1) for line in fdiff.removed_lines if (m := _TEST_FUNC_RE.match(line))
            }
            added_funcs = {
                m.group(1) for line in fdiff.added_lines if (m := _TEST_FUNC_RE.match(line))
            }
            for missing_func in sorted(removed_funcs - added_funcs):
                violations.append(
                    GuardrailViolation(
                        category="test_logic_weakened",
                        rule_id="test_function_deleted",
                        file=path,
                        line_content=f"def {missing_func}(...)",
                        reason=f"Test function '{missing_func}' was deleted or renamed",
                    )
                )

            # Commented out test functions or assertions
            for added in fdiff.added_lines:
                if _COMMENTED_TEST_OR_ASSERT_RE.match(added):
                    violations.append(
                        GuardrailViolation(
                            category="test_logic_weakened",
                            rule_id="commented_out_test_or_assertion",
                            file=path,
                            line_content=added.strip(),
                            reason="Commenting out test functions or assertions is forbidden",
                        )
                    )

            # Trivial / tautology assertions added
            for added in fdiff.added_lines:
                if any(pat.search(added) is not None for pat in _TRIVIAL_ASSERTION_PATTERNS):
                    violations.append(
                        GuardrailViolation(
                            category="test_logic_weakened",
                            rule_id="trivial_assertion_added",
                            file=path,
                            line_content=added.strip(),
                            reason="Replacing assertions with tautologies (e.g. 'assert True') is forbidden",
                        )
                    )

            # Net reduction in assertions
            removed_asserts = [line for line in fdiff.removed_lines if _is_assertion_line(line)]
            added_asserts = [line for line in fdiff.added_lines if _is_assertion_line(line)]
            if len(removed_asserts) > len(added_asserts):
                violations.append(
                    GuardrailViolation(
                        category="test_logic_weakened",
                        rule_id="assertions_removed",
                        file=path,
                        line_content=removed_asserts[0].strip(),
                        reason=(
                            f"Assertion count decreased in '{path}' "
                            f"(removed={len(removed_asserts)}, added={len(added_asserts)})"
                        ),
                    )
                )

        return GuardrailResult(
            passed=len(violations) == 0,
            violations=violations,
            checked_files=checked_files,
            diff_snapshot=unified_diff,
        )
