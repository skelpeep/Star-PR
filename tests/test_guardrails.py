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
