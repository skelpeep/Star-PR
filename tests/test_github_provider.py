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
                        "status": "modified",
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

        with pytest.raises(GitHubAPIError) as exc_info:
            await provider.get_file_content("acme/demo", "boom.yaml", ref="sha-555")
        assert exc_info.value.status_code == 500

    assert all(h == "Bearer ghp_secret" for h in captured_auth_headers)
