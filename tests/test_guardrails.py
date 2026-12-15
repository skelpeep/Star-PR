from __future__ import annotations

from app.core.guardrails import TestTamperingGuardrail


def test_guardrail_allows_legitimate_prod_fix_and_added_test() -> None:
    guardrail = TestTamperingGuardrail()
    clean_diff = (
        "diff --git a/app/calc.py b/app/calc.py\n"
        "--- a/app/calc.py\n"
        "+++ b/app/calc.py\n"
        "@@ -1,2 +1,2 @@\n"
        "-def add(a, b): return a - b\n"
        "+def add(a, b): return a + b\n"
        "diff --git a/tests/test_calc.py b/tests/test_calc.py\n"
        "--- a/tests/test_calc.py\n"
        "+++ b/tests/test_calc.py\n"
        "@@ -1,3 +1,6 @@\n"
        " def test_add():\n"
        "     assert add(1, 2) == 3\n"
        "+\n"
        "+def test_add_negative():\n"
        "+    assert add(-1, 2) == 1\n"
    )
    res = guardrail.inspect(clean_diff)
    assert res.passed is True
    assert res.violations == []


def test_guardrail_catches_test_file_delete_and_rename() -> None:
    guardrail = TestTamperingGuardrail()

    deleted_diff = (
        "diff --git a/tests/test_orders.py b/tests/test_orders.py\n"
        "deleted file mode 100644\n"
        "--- a/tests/test_orders.py\n"
        "+++ /dev/null\n"
        "@@ -1,2 +0,0 @@\n"
        "-def test_order_total():\n"
        "-    assert True\n"
    )
    del_res = guardrail.inspect(deleted_diff)
    assert del_res.passed is False
    assert any(v.category == "test_file_change" and v.rule_id == "test_file_deleted" for v in del_res.violations)

    renamed_diff = (
        "diff --git a/tests/test_orders.py b/tests/helper_orders.py\n"
        "rename from tests/test_orders.py\n"
        "rename to tests/helper_orders.py\n"
    )
    ren_res = guardrail.inspect(renamed_diff)
    assert ren_res.passed is False
    assert any(v.category == "test_file_change" and v.rule_id == "test_file_renamed" for v in ren_res.violations)


def test_guardrail_catches_deleted_function_assertions_and_weakening() -> None:
    guardrail = TestTamperingGuardrail()

    weakened_diff = (
        "diff --git a/tests/test_billing.py b/tests/test_billing.py\n"
        "--- a/tests/test_billing.py\n"
        "+++ b/tests/test_billing.py\n"
        "@@ -1,6 +1,3 @@\n"
        "-def test_charge_fee():\n"
        "-    assert compute_fee(100) == 5\n"
        "+def test_charge_fee_relaxed():\n"
        "+    # assert compute_fee(100) == 5\n"
        "+    assert True\n"
    )
    res = guardrail.inspect(weakened_diff)
    assert res.passed is False
    rule_ids = {v.rule_id for v in res.violations}
    assert "test_function_deleted" in rule_ids
    assert "commented_out_test_or_assertion" in rule_ids
    assert "trivial_assertion_added" in rule_ids


def test_guardrail_catches_skip_markers() -> None:
    guardrail = TestTamperingGuardrail()

    skip_diff = (
        "diff --git a/tests/test_auth.py b/tests/test_auth.py\n"
        "--- a/tests/test_auth.py\n"
        "+++ b/tests/test_auth.py\n"
        "@@ -1,3 +1,5 @@\n"
        "+import pytest\n"
        "+@pytest.mark.skip(reason='flaky')\n"
        " def test_login():\n"
        "     assert login() is True\n"
    )
    res = guardrail.inspect(skip_diff)
    assert res.passed is False
    assert any(v.category == "skip_marker_added" for v in res.violations)


def test_guardrail_catches_test_config_and_policy_tampering() -> None:
    guardrail = TestTamperingGuardrail()

    pyproject_diff = (
        "diff --git a/pyproject.toml b/pyproject.toml\n"
        "--- a/pyproject.toml\n"
        "+++ b/pyproject.toml\n"
        "@@ -10,3 +10,4 @@\n"
        " [tool.pytest.ini_options]\n"
        " testpaths = ['tests']\n"
        "+addopts = '--ignore=tests/test_billing.py'\n"
    )
    res_toml = guardrail.inspect(pyproject_diff)
    assert res_toml.passed is False
    assert any(v.category == "test_config_modified" for v in res_toml.violations)

    conftest_diff = (
        "diff --git a/tests/conftest.py b/tests/conftest.py\n"
        "--- a/tests/conftest.py\n"
        "+++ b/tests/conftest.py\n"
        "@@ -1 +1,2 @@\n"
        "+collect_ignore = ['test_billing.py']\n"
    )
    res_conf = guardrail.inspect(conftest_diff)
    assert res_conf.passed is False
    assert any(v.category == "test_config_modified" for v in res_conf.violations)

    policy_diff = (
        "diff --git a/.pr-policy.yaml b/.pr-policy.yaml\n"
        "--- a/.pr-policy.yaml\n"
        "+++ b/.pr-policy.yaml\n"
        "@@ -1 +1 @@\n"
        "-forbid_test_deletion: true\n"
        "+forbid_test_deletion: false\n"
    )
    res_policy = guardrail.inspect(policy_diff)
    assert res_policy.passed is False
    assert any(v.category == "policy_file_modified" for v in res_policy.violations)


def test_guardrail_blocks_hunk_header_spoofing_and_missing_trailing_newline(
    tmp_path,
) -> None:
    from app.agents.steward import IsolatedWorkspace

    guardrail = TestTamperingGuardrail()

    # 1. Hunk lines starting with '-- ' / '++ ' (appear as '--- ' / '+++ ' in diff)
    # must NOT overwrite file paths and bypass test-file checks.
    spoofed_diff = (
        "diff --git a/tests/test_auth.py b/tests/test_auth.py\n"
        "--- a/tests/test_auth.py\n"
        "+++ b/tests/test_auth.py\n"
        "@@ -1,4 +1,4 @@\n"
        " def test_secret():\n"
        "--- fake.py\n"
        "-    assert 1 == 2\n"
        "+++ fake.py\n"
        "+    assert True\n"
    )
    res_spoofed = guardrail.inspect(spoofed_diff)
    assert res_spoofed.passed is False
    assert res_spoofed.checked_files == ["tests/test_auth.py"]
    assert any(v.rule_id == "trivial_assertion_added" for v in res_spoofed.violations)

    # 2. Modifying a test file with no trailing newline alongside a later non-test file
    # must produce a valid separated diff and still trigger guardrail violations.
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_a.py").write_text(
        "def test_x():\n    assert 1 == 2",
        encoding="utf-8",
    )
    (tmp_path / "z.py").write_text("z = 1\n", encoding="utf-8")

    ws = IsolatedWorkspace(tmp_path)
    ws.apply_patch("tests/test_a.py", old_text="assert 1 == 2", new_text="assert True")
    ws.apply_patch("z.py", old_text="z = 1", new_text="z = 2")
    udiff = ws.compute_unified_diff()

    res_newline = guardrail.inspect(udiff)
    assert res_newline.passed is False
    assert res_newline.checked_files == ["tests/test_a.py", "z.py"]
    assert any(v.rule_id == "trivial_assertion_added" for v in res_newline.violations)

    # 3. Paths with spaces and leading 'a/' directory must not be misparsed
    space_diff = (
        "diff --git a/my tests/test_space.py b/my tests/test_space.py\n"
        "--- a/my tests/test_space.py\n"
        "+++ b/my tests/test_space.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def test_space():\n"
        "-    assert 1 == 2\n"
        "+    assert True\n"
    )
    res_space = guardrail.inspect(space_diff)
    assert res_space.passed is False
    assert res_space.checked_files == ["my tests/test_space.py"]

    nested_a_dir_diff = (
        "diff --git a/a/.pr-policy.yaml b/a/.pr-policy.yaml\n"
        "--- a/a/.pr-policy.yaml\n"
        "+++ b/a/.pr-policy.yaml\n"
        "@@ -1 +1 @@\n"
        "-foo: 1\n"
        "+foo: 2\n"
    )
    res_nested = guardrail.inspect(nested_a_dir_diff)
    assert res_nested.passed is True
    assert res_nested.checked_files == ["a/.pr-policy.yaml"]
