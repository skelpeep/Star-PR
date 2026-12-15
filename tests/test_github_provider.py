from __future__ import annotations

import base64

import httpx
import pytest

from app.providers.github import GitHubAPIError, GitHubProvider
from tests.conftest import build_github_pr_payload, sign_github_payload


def test_verify_webhook_signature() -> None:
    secret = "super-secret-key"
    provider = GitHubProvider(webhook_secret=secret)
    payload = b'{"action":"opened"}'
    valid_sig = sign_github_payload(payload, secret)

    assert provider.verify_webhook_signature(payload, {"X-Hub-Signature-256": valid_sig}) is True
    assert provider.verify_webhook_signature(payload, {"x-hub-signature-256": valid_sig}) is True
    assert (
        provider.verify_webhook_signature(payload + b" ", {"X-Hub-Signature-256": valid_sig})
        is False
    )
    assert provider.verify_webhook_signature(payload, {"X-Hub-Signature-256": "invalid"}) is False
    assert provider.verify_webhook_signature(payload, {}) is False

    provider_no_secret = GitHubProvider(webhook_secret="")
    assert (
        provider_no_secret.verify_webhook_signature(payload, {"X-Hub-Signature-256": valid_sig})
        is False
    )


def test_parse_webhook_event() -> None:
    provider = GitHubProvider(webhook_secret="sec")
    payload = build_github_pr_payload(action="synchronize", pr_number=12, head_sha="deadbeef")
    headers = {
        "X-GitHub-Event": "pull_request",
        "X-GitHub-Delivery": "deliv-123",
    }

    event = provider.parse_webhook_event(payload, headers)
    assert event is not None
    assert event.provider == "github"
    assert event.delivery_id == "deliv-123"
    assert event.action == "synchronize"
    assert event.repo_full_name == "acme/mergegate-demo"
    assert event.pr_number == 12
    assert event.head_sha == "deadbeef"
    assert event.base_branch == "main"
    assert event.head_branch == "feat/demo"

    # Ignored event types and unsupported PR actions
    assert provider.parse_webhook_event(payload, {"X-GitHub-Event": "push"}) is None
    closed_payload = build_github_pr_payload(action="closed")
    assert provider.parse_webhook_event(closed_payload, headers) is None

    # Malformed pull_request payload
    with pytest.raises(ValueError):
        provider.parse_webhook_event(b'{"action":"opened"}', headers)


async def test_get_pr_diff_post_comment_and_get_file_content() -> None:
    policy_yaml = "version: '1.0'\nmode: 'observe'\n"
    encoded_yaml = base64.b64encode(policy_yaml.encode("utf-8")).decode("ascii")
    captured_auth_headers: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_auth_headers.append(request.headers.get("Authorization"))
        url_path = request.url.path

        if url_path == "/repos/acme/demo/pulls/5":
            if request.headers.get("Accept") == "application/vnd.github.v3.diff":
                return httpx.Response(200, text="diff --git a/a.py b/a.py\n+print('hi')\n")
            return httpx.Response(200, json={"number": 5, "head": {"sha": "sha-555"}})

        if url_path == "/repos/acme/demo/pulls/5/files":
            return httpx.Response(
                200,
                json=[
                    {
                        "filename": "a.py",
                        "status": "modified",
                        "additions": 3,
                        "deletions": 1,
                        "changes": 4,
                        "patch": "@@ -1 +1 @@\n-old\n+new",
                    },
                    {
                        "filename": "README.md",
                        "previous_filename": "docs/OLD_README.md",
                        "status": "renamed",
                        "additions": 2,
                        "deletions": 0,
                        "changes": 2,
                        "patch": "@@ -1 +1 @@\n+docs",
                    },
                ],
            )

        if url_path == "/repos/acme/demo/issues/5/comments" and request.method == "POST":
            return httpx.Response(
                201,
                json={
                    "id": 999,
                    "body": "Review summary",
                    "html_url": "https://github.com/acme/demo/pull/5#issuecomment-999",
                },
            )

        if url_path == "/repos/acme/demo/contents/.pr-policy.yaml":
            assert request.url.params.get("ref") == "sha-555"
            return httpx.Response(
                200,
                json={
                    "type": "file",
                    "encoding": "base64",
                    "content": encoded_yaml,
                },
            )

        if url_path == "/repos/acme/demo/contents/missing.yaml":
            return httpx.Response(404, json={"message": "Not Found"})

        if url_path == "/repos/acme/demo/contents/assets":
            return httpx.Response(200, json=[{"name": "logo.png", "type": "file"}])

        if url_path == "/repos/acme/demo/contents/assets/logo.png":
            return httpx.Response(
                200,
                json={
                    "type": "file",
                    "encoding": "base64",
                    "content": base64.b64encode(b"\x89PNG\r\n\x1a\n\xff\xfe").decode("ascii"),
                },
            )

        return httpx.Response(500, json={"message": "Unexpected error"})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        provider = GitHubProvider(
            token="ghp_secret",
            webhook_secret="whsec",
            http_client=client,
        )

        diff = await provider.get_pr_diff("acme/demo", 5)
        assert diff.head_sha == "sha-555"
        assert "diff --git a/a.py b/a.py" in diff.raw_diff
        assert len(diff.files) == 2
        assert diff.files[0].previous_filename is None
        assert diff.files[1].previous_filename == "docs/OLD_README.md"
        assert diff.total_additions == 5
        assert diff.total_deletions == 1
        assert diff.total_changed_lines == 6

        comment = await provider.post_comment("acme/demo", 5, "Review summary")
        assert comment.id == "999"
        assert comment.url.endswith("#issuecomment-999")

        content = await provider.get_file_content("acme/demo", ".pr-policy.yaml", ref="sha-555")
        assert content == policy_yaml

        missing = await provider.get_file_content("acme/demo", "missing.yaml", ref="sha-555")
        assert missing is None

        dir_listing = await provider.get_file_content("acme/demo", "assets", ref="sha-555")
        assert dir_listing is None

        binary_file = await provider.get_file_content("acme/demo", "assets/logo.png", ref="sha-555")
        assert binary_file is None

        with pytest.raises(GitHubAPIError) as exc_info:
            await provider.get_file_content("acme/demo", "boom.yaml", ref="sha-555")
        assert exc_info.value.status_code == 500

    assert all(h == "Bearer ghp_secret" for h in captured_auth_headers)


def test_parse_ci_webhook_events() -> None:
    provider = GitHubProvider(webhook_secret="sec")

    check_suite_payload = (
        b'{"action":"completed","repository":{"full_name":"acme/shop"},'
        b'"check_suite":{"head_sha":"sha-ci-1","head_branch":"feat/x","conclusion":"success",'
        b'"pull_requests":[{"number":19,"base":{"ref":"main","sha":"base-19"},'
        b'"head":{"ref":"feat/x","sha":"sha-ci-1"}}]}}'
    )
    ev = provider.parse_webhook_event(
        check_suite_payload,
        {"X-GitHub-Event": "check_suite", "X-GitHub-Delivery": "ci-deliv-1"},
    )
    assert ev is not None
    assert ev.event_type == "check_suite"
    assert ev.pr_number == 19
    assert ev.base_sha == "base-19"
    assert ev.ci_conclusion == "success"

    # Non-PR workflow_run (empty pull_requests) is ignored
    workflow_no_pr = (
        b'{"action":"completed","repository":{"full_name":"acme/shop"},'
        b'"workflow_run":{"head_sha":"sha-push","conclusion":"success","pull_requests":[]}}'
    )
    assert (
        provider.parse_webhook_event(workflow_no_pr, {"X-GitHub-Event": "workflow_run"}) is None
    )

    # Multi-PR check_suite returns normalized events for ALL associated PRs
    multi_pr_payload = (
        b'{"action":"completed","repository":{"full_name":"acme/shop"},'
        b'"check_suite":{"head_sha":"sha-shared","head_branch":"feat/shared","conclusion":"failure",'
        b'"pull_requests":['
        b'{"number":19,"base":{"ref":"main","sha":"base-19"},"head":{"ref":"feat/shared","sha":"sha-shared"}},'
        b'{"number":27,"base":{"ref":"release","sha":"base-27"},"head":{"ref":"feat/shared","sha":"sha-shared"}}'
        b']}}'
    )
    multi_events = provider.parse_webhook_events(
        multi_pr_payload,
        {"X-GitHub-Event": "check_suite", "X-GitHub-Delivery": "ci-multi-1"},
    )
    assert [e.pr_number for e in multi_events] == [19, 27]
    assert [e.base_sha for e in multi_events] == ["base-19", "base-27"]


async def test_get_ci_status_paginates_and_catches_page2_failure() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/repos/acme/demo/commits/sha-paginated/check-runs"
        page = int(request.url.params.get("page", "1"))
        if page == 1:
            return httpx.Response(
                200,
                json={
                    "check_runs": [
                        {"name": f"check-{i}", "status": "completed", "conclusion": "success"}
                        for i in range(100)
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "check_runs": [
                    {"name": "security-scan", "status": "completed", "conclusion": "failure"}
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = GitHubProvider(token="ghp_test", http_client=client)
        status = await provider.get_ci_status("acme/demo", "sha-paginated")
        assert status.state == "failure"
        assert status.total_checks == 101
        assert status.passed_checks == 100
        assert status.failed_checks == 1


async def test_get_ci_status_reviews_and_labels() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/repos/acme/demo/commits/sha-ok/check-runs":
            return httpx.Response(
                200,
                json={
                    "check_runs": [
                        {"name": "pytest", "status": "completed", "conclusion": "success"},
                        {"name": "ruff", "status": "completed", "conclusion": "success"},
                    ]
                },
            )
        if path == "/repos/acme/demo/commits/sha-fail/check-runs":
            return httpx.Response(
                200,
                json={
                    "check_runs": [
                        {"name": "pytest", "status": "completed", "conclusion": "failure"},
                        {"name": "ruff", "status": "completed", "conclusion": "success"},
                    ]
                },
            )
        if path == "/repos/acme/demo/commits/sha-pending/check-runs":
            return httpx.Response(
                200,
                json={"check_runs": [{"name": "pytest", "status": "in_progress", "conclusion": None}]},
            )
        if path == "/repos/acme/demo/commits/sha-none/check-runs":
            return httpx.Response(404, json={"message": "Not Found"})
        if path == "/repos/acme/demo/pulls/5/reviews" and request.method == "POST":
            return httpx.Response(
                200,
                json={
                    "id": 501,
                    "state": "APPROVED",
                    "body": "LGTM",
                    "html_url": "https://github.com/acme/demo/pull/5#pullrequestreview-501",
                },
            )
        if path == "/repos/acme/demo/issues/5/labels" and request.method == "POST":
            return httpx.Response(200, json=[{"name": "mergegate:approved"}, {"name": "risk:low"}])
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = GitHubProvider(token="ghp_test", http_client=client)

        ok_ci = await provider.get_ci_status("acme/demo", "sha-ok")
        assert ok_ci.state == "success"
        assert ok_ci.passed_checks == 2

        fail_ci = await provider.get_ci_status("acme/demo", "sha-fail")
        assert fail_ci.state == "failure"
        assert fail_ci.failed_checks == 1

        pending_ci = await provider.get_ci_status("acme/demo", "sha-pending")
        assert pending_ci.state == "pending"

        unknown_ci = await provider.get_ci_status("acme/demo", "sha-none")
        assert unknown_ci.state == "unknown"

        approved = await provider.approve_pr("acme/demo", 5, "LGTM")
        assert approved.id == "501"
        assert approved.state == "APPROVED"

        labels = await provider.add_labels("acme/demo", 5, ["mergegate:approved", "risk:low"])
        assert labels == ["mergegate:approved", "risk:low"]

