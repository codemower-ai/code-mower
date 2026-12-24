"""Unit tests for PR steward branch-update store and client policy enforcement (v3.2.0 Track 2b-2b-i)."""

from __future__ import annotations

import json
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any

from code_mower.github_app import GitHubAPIError, GitHubAppClient, InstallationToken, InstallationTokenProvider, PermissionProfileError, RawHttpResponse
from code_mower.github_app.state_store import GateStateStore
from tests.test_github_app import FakeClock, FakeGitHubServer, _dummy_signer, _json_response, _make_config, _token_response

REPO, OTHER_REPO = "acme/widget", "acme/other"
SHA_A, SHA_B, SHA_C, SHA_D = "a" * 40, "b" * 40, "c" * 40, "d" * 40


class _BranchClientServer(FakeGitHubServer):
    def __init__(self) -> None:
        super().__init__(profile_name="active_pr_ops", allow_actions_read=True)
        self.update_calls: list[tuple[str, dict[str, Any]]] = []
        self.update_status: int = 202

    def auth_transport(self, method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float) -> RawHttpResponse:
        exp = datetime.fromtimestamp(self.clock() + 3600, tz=timezone.utc)
        return _token_response(expires_at=exp, permissions=dict(self.profile.required_permissions) | {"actions": "read"})

    def api_transport(self, method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float) -> RawHttpResponse:
        path = url.split("https://api.github.com", 1)[1].partition("?")[0]
        tail, pl = path.strip("/").split("/")[3:], (json.loads(body.decode("utf-8")) if body else {})
        if method == "PUT" and len(tail) == 3 and tail[0] == "pulls" and tail[2] == "update-branch":
            self.update_calls.append((path, pl))
            if self.update_status >= 400:
                return _json_response(self.update_status, {"message": "auth error"})
            return _json_response(202, {"message": "Updating pull request branch."})
        return super().api_transport(method, url, headers, body, timeout)


def _make_client(srv: _BranchClientServer, *, profile_name: str = "active_pr_ops", allow_auto_merge: bool = True) -> GitHubAppClient:
    cfg = _make_config(profile_name=profile_name, repos=(REPO,), allow_actions_read=True, app_slug="code-mower-app")
    if allow_auto_merge and profile_name == "active_pr_ops":
        cfg = replace(cfg, allow_auto_merge=True)
    return GitHubAppClient(
        InstallationTokenProvider(cfg, transport=srv.auth_transport, signer=_dummy_signer, clock=srv.clock),
        transport=srv.api_transport, clock=srv.clock, sleep=srv.clock.sleep,
        allow_auto_merge=(allow_auto_merge and profile_name == "active_pr_ops"),
    )


class PrStewardBranchStoreAndClientTests(unittest.TestCase):
    def test_client_update_pr_branch_policy_and_token_enforcement(self) -> None:
        srv = _BranchClientServer()
        future = datetime.fromtimestamp(srv.clock() + 3600, tz=timezone.utc)
        expired = datetime.fromtimestamp(srv.clock() - 1, tz=timezone.utc)
        ok = InstallationToken(token="ghs_ok", expires_at=future, permissions={"contents": "write", "pull_requests": "write", "metadata": "read"}, repositories=(REPO,))
        bad_expired = InstallationToken(token="ghs_exp", expires_at=expired, permissions={"contents": "write", "pull_requests": "write"}, repositories=(REPO,))
        bad_all = InstallationToken(token="ghs_all", expires_at=future, permissions={"contents": "write", "pull_requests": "write"}, repository_selection="all", repositories=(REPO,))
        bad_extra = InstallationToken(token="ghs_extra", expires_at=future, permissions={"contents": "write", "pull_requests": "write", "workflows": "write"}, repositories=(REPO,))
        bad_no_pr = InstallationToken(token="ghs_bad", expires_at=future, permissions={"contents": "write"}, repositories=(REPO,))
        bad_no_contents = InstallationToken(token="ghs_bad_c", expires_at=future, permissions={"pull_requests": "write"}, repositories=(REPO,))
        bad_repo = InstallationToken(token="ghs_bad2", expires_at=future, permissions={"contents": "write", "pull_requests": "write"}, repositories=(OTHER_REPO,))
        with self.assertRaises(PermissionProfileError):
            _make_client(srv, allow_auto_merge=False).update_pr_branch(REPO, 7, expected_head_sha=SHA_A, token_override=ok)
        with self.assertRaises(PermissionProfileError):
            _make_client(srv, profile_name="active", allow_auto_merge=False).update_pr_branch(REPO, 7, expected_head_sha=SHA_A, token_override=ok)
        cli = _make_client(srv)
        for bad in (None, bad_expired, bad_all, bad_extra, bad_no_pr, bad_no_contents, bad_repo):
            with self.assertRaises(PermissionProfileError):
                cli.update_pr_branch(REPO, 7, expected_head_sha=SHA_A, token_override=bad)
        with self.assertRaises(ValueError):
            cli.update_pr_branch(REPO, 7, expected_head_sha="bad", token_override=ok)
        res = cli.update_pr_branch(REPO, 7, expected_head_sha=SHA_A, token_override=ok)
        self.assertEqual((res["message"], srv.update_calls), ("Updating pull request branch.", [(f"/repos/{REPO}/pulls/7/update-branch", {"expected_head_sha": SHA_A})]))
        for status in (401, 403):
            srv.update_status = status
            with self.assertRaises(GitHubAPIError) as cm:
                cli.update_pr_branch(REPO, 7, expected_head_sha=SHA_A, token_override=ok)
            self.assertEqual(cm.exception.status, status)
            cli.token_provider.assert_not_halted(repo=REPO)

    def test_store_pending_refresh_ttl_release_complete_and_cap(self) -> None:
        clock = FakeClock(1000.0)
        with GateStateStore(":memory:", clock=clock) as store:
            self.assertEqual((store.get_steward_branch_update(REPO, 5), store.get_steward_branch_update_status(REPO, 5, head_sha=SHA_A, now=1000.0)), ((0, frozenset()), None))
            self.assertTrue(store.try_reserve_steward_branch_update(REPO, 5, head_sha=SHA_A, max_updates=3, now=1000.0))
            self.assertFalse(store.try_reserve_steward_branch_update(REPO, 5, head_sha=SHA_A, max_updates=3, now=1005.0))
            self.assertEqual(store.get_steward_branch_update_status(REPO, 5, head_sha=SHA_A, now=1050.0), "pending")
            # Refreshing pending window at dispatch time extends expires_at; once expired, it transitions to completed and cannot be revived (even by a larger TTL or lagging clock) or released!
            self.assertTrue(store.mark_steward_branch_update_pending(REPO, 5, head_sha=SHA_A, pending_ttl_seconds=60.0, now=1050.0))
            self.assertEqual(store.get_steward_branch_update_status(REPO, 5, head_sha=SHA_A, now=1080.0), "pending")
            self.assertEqual(store.get_steward_branch_update_status(REPO, 5, head_sha=SHA_A, now=1111.0), "completed")
            self.assertEqual(store.get_steward_branch_update_status(REPO, 5, head_sha=SHA_A, now=1080.0), "completed")
            self.assertFalse(store.mark_steward_branch_update_pending(REPO, 5, head_sha=SHA_A, pending_ttl_seconds=600.0, now=1111.0))
            store.release_steward_branch_update(REPO, 5, head_sha=SHA_A, now=1111.0)
            self.assertEqual(store.get_steward_branch_update_status(REPO, 5, head_sha=SHA_A, now=1111.0), "completed")
            # Pre-PUT release deletes only live pending rows; completed rows cannot be released or refreshed.
            self.assertTrue(store.try_reserve_steward_branch_update(REPO, 5, head_sha=SHA_B, max_updates=3, now=1112.0))
            store.release_steward_branch_update(REPO, 5, head_sha=SHA_B, now=1113.0)
            self.assertIsNone(store.get_steward_branch_update_status(REPO, 5, head_sha=SHA_B, now=1113.0))
            self.assertTrue(store.try_reserve_steward_branch_update(REPO, 5, head_sha=SHA_B, max_updates=3, now=1113.0))
            store.complete_steward_branch_update(REPO, 5, head_sha=SHA_B)
            self.assertFalse(store.mark_steward_branch_update_pending(REPO, 5, head_sha=SHA_B, now=1114.0))
            store.release_steward_branch_update(REPO, 5, head_sha=SHA_B, now=1114.0)
            self.assertEqual(store.get_steward_branch_update_status(REPO, 5, head_sha=SHA_B, now=1114.0), "completed")
            with self.assertRaises(ValueError):
                store.try_reserve_steward_branch_update(REPO, 5, head_sha="not-a-sha", now=1114.0)
            # Per-PR cap of 3 blocks a 4th distinct head; expired reservations are also retired during reservation attempts.
            self.assertTrue(store.try_reserve_steward_branch_update(REPO, 5, head_sha=SHA_C, max_updates=3, now=1115.0))
            self.assertFalse(store.try_reserve_steward_branch_update(REPO, 5, head_sha=SHA_D, max_updates=3, now=1180.0))
            self.assertEqual(store.get_steward_branch_update_status(REPO, 5, head_sha=SHA_C, now=1120.0), "completed")
            self.assertEqual(store.get_steward_branch_update(REPO, 5), (3, frozenset({SHA_A, SHA_B, SHA_C})))
