"""Unit tests for PR steward CI-comment store claims and non-halting client reads (v3.2.0 Track 2b-2a-i)."""

from __future__ import annotations

import base64
import unittest

from code_mower.github_app import GitHubAPIError, GitHubAppClient, InstallationTokenProvider, PermissionProfileError, RawHttpResponse, steward
from code_mower.github_app.state_store import GateStateStore
from tests.test_github_app import FakeClock, FakeGitHubServer, _dummy_signer, _json_response, _make_config

REPO = "acme/widget"


class PrStewardStoreAndClientTests(unittest.TestCase):
    def test_claim_lease_expiry_and_comment_id_persistence(self) -> None:
        clock = FakeClock(1000.0)
        with GateStateStore(":memory:", clock=clock) as store:
            self.assertIsNone(store.get_steward_ci_comment_id(REPO, 7))
            tok1, cid1 = store.claim_steward_ci_comment(REPO, 7, ttl_seconds=60.0, min_snapshot_ts=1000.0, now=1000.0)
            self.assertIsNotNone(tok1)
            self.assertIsNone(cid1)
            self.assertTrue(store.verify_steward_ci_comment_claim(REPO, 7, tok1 or "", now=1010.0))
            # Active lease rejects concurrent claim.
            self.assertEqual(store.claim_steward_ci_comment(REPO, 7, min_snapshot_ts=1005.0, now=1010.0), (None, None))
            # Finishing with wrote_comment persists comment_id and advances watermark to claim_snapshot_ts (1000.0), not finish time (1012.0)!
            store.finish_steward_ci_comment(REPO, 7, tok1 or "", comment_id=201, wrote_comment=True, now=1012.0)
            self.assertEqual(store.get_steward_ci_comment_id(REPO, 7), 201)
            self.assertFalse(store.verify_steward_ci_comment_claim(REPO, 7, tok1 or "", now=1012.0))
            # Older snapshot (< 1000.0) cannot claim; newer snapshot (1005.0, even < finish time 1012.0) CAN claim and sees persisted comment_id!
            self.assertEqual(store.claim_steward_ci_comment(REPO, 7, min_snapshot_ts=999.0, now=1015.0), (None, 201))
            tok2, cid2 = store.claim_steward_ci_comment(REPO, 7, ttl_seconds=30.0, min_snapshot_ts=1005.0, now=1015.0)
            self.assertIsNotNone(tok2)
            self.assertEqual(cid2, 201)
            # Expired lease late write does not overwrite existing comment_id, preserves its snapshot watermark (1005.0), and can be reclaimed and cleared.
            self.assertFalse(store.verify_steward_ci_comment_claim(REPO, 7, tok2 or "", now=1046.0))
            store.finish_steward_ci_comment(REPO, 7, tok2 or "", comment_id=999, wrote_comment=True, now=1046.0)
            self.assertEqual(store.get_steward_ci_comment_id(REPO, 7), 201)
            self.assertEqual(store.claim_steward_ci_comment(REPO, 7, min_snapshot_ts=1004.0, now=1046.0), (None, 201))
            tok3, cid3 = store.claim_steward_ci_comment(REPO, 7, min_snapshot_ts=1046.0, now=1046.0)
            self.assertEqual((tok3 is not None, cid3), (True, 201))
            store.finish_steward_ci_comment(REPO, 7, tok3 or "", clear_comment_id=True, now=1047.0)
            self.assertIsNone(store.get_steward_ci_comment_id(REPO, 7))
            # A stale superseded claim finishing after clear_comment_id cannot restore the cleared comment_id!
            store.finish_steward_ci_comment(REPO, 7, tok2 or "", comment_id=201, wrote_comment=True, now=1048.0)
            self.assertIsNone(store.get_steward_ci_comment_id(REPO, 7))
            # Even when an active claim's lease expires and a newer claim clears comment_id, the old claim's late finish cannot restore it.
            tok4, _ = store.claim_steward_ci_comment(REPO, 7, ttl_seconds=10.0, min_snapshot_ts=1050.0, now=1050.0)
            tok5, _ = store.claim_steward_ci_comment(REPO, 7, ttl_seconds=10.0, min_snapshot_ts=1065.0, now=1065.0)
            store.finish_steward_ci_comment(REPO, 7, tok5 or "", clear_comment_id=True, now=1066.0)
            store.finish_steward_ci_comment(REPO, 7, tok4 or "", comment_id=777, wrote_comment=True, now=1067.0)
            self.assertIsNone(store.get_steward_ci_comment_id(REPO, 7))

    def test_newer_ci_observation_supersedes_inflight_older_claim(self) -> None:
        clock = FakeClock(2000.0)
        with GateStateStore(":memory:", clock=clock) as store:
            tok_old, _ = store.claim_steward_ci_comment(REPO, 9, ttl_seconds=60.0, min_snapshot_ts=2000.0, now=2001.0)
            self.assertTrue(store.verify_steward_ci_comment_claim(REPO, 9, tok_old or "", now=2002.0))
            # An even older observation does not disrupt the in-flight claim.
            store.record_steward_ci_observed(REPO, 9, observed_at=1999.0)
            self.assertTrue(store.verify_steward_ci_comment_claim(REPO, 9, tok_old or "", now=2003.0))
            # A newer observation invalidates verify() while preserving the active lease so an in-flight POST cannot race with a duplicate claim!
            store.record_steward_ci_observed(REPO, 9, observed_at=2005.0)
            self.assertFalse(store.verify_steward_ci_comment_claim(REPO, 9, tok_old or "", now=2006.0))
            self.assertEqual(store.get_steward_ci_comment_state(REPO, 9, now=2006.0), (None, True, 0.0))
            self.assertEqual(store.try_claim_steward_ci_comment(REPO, 9, min_snapshot_ts=2004.0, now=2006.0), (None, None, "stale"))
            self.assertEqual(store.try_claim_steward_ci_comment(REPO, 9, min_snapshot_ts=2005.0, now=2006.0), (None, None, "busy"))
            self.assertEqual(store.claim_steward_ci_comment(REPO, 9, min_snapshot_ts=2005.0, now=2006.0), (None, None))
            # Finishing the in-flight POST records the newly created comment_id and releases the lease for newer snapshots.
            store.finish_steward_ci_comment(REPO, 9, tok_old or "", comment_id=305, wrote_comment=True, now=2006.0)
            self.assertEqual(store.get_steward_ci_comment_state(REPO, 9, now=2006.0), (305, False, 2006.0))
            self.assertEqual(store.get_steward_ci_comment_id(REPO, 9), 305)
            tok_new, cid_new, status_new = store.try_claim_steward_ci_comment(REPO, 9, min_snapshot_ts=2005.0, now=2006.0)
            self.assertEqual((tok_new is not None, cid_new, status_new), (True, 305, "claimed"))
            # If the superseded claim instead aborts (wrote_comment=False), it leaves comment_id untouched and releases the lease immediately.
            tok_abort, _ = store.claim_steward_ci_comment(REPO, 10, ttl_seconds=60.0, min_snapshot_ts=2000.0, now=2001.0)
            store.record_steward_ci_observed(REPO, 10, observed_at=2005.0)
            store.finish_steward_ci_comment(REPO, 10, tok_abort or "", comment_id=999, wrote_comment=False, now=2006.0)
            self.assertIsNone(store.get_steward_ci_comment_id(REPO, 10))
            tok_next, cid_next = store.claim_steward_ci_comment(REPO, 10, min_snapshot_ts=2005.0, now=2006.0)
            self.assertEqual((tok_next is not None, cid_next), (True, None))

    def test_client_non_halting_single_file_config_read_and_comment_hooks(self) -> None:
        srv = FakeGitHubServer(profile_name="active_pr_ops")
        encoded = base64.b64encode(b"version: 2\nsteward:\n  surface_ci_failures: true\n").decode("ascii")
        calls: list[tuple[str, str]] = []
        fail_401 = [True]

        def _transport(method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float) -> RawHttpResponse:
            path = url.split("https://api.github.com", 1)[1].partition("?")[0]
            calls.append((method, path))
            if path.endswith("/contents/.code-mower/policy.yml"):
                if fail_401[0]:
                    return _json_response(401, {"message": "Bad credentials"})
                return _json_response(200, {"type": "file", "path": ".code-mower/policy.yml", "encoding": "base64", "content": encoded})
            if path.endswith("/issues/comments/404"):
                return _json_response(404, {"message": "Not Found"})
            if method == "GET" and path.endswith("/issues/comments/201"):
                return _json_response(200, {"id": 201, "body": f"old\n{steward.STEWARD_CI_COMMENT_MARKER}", "user": {"login": "code-mower-app[bot]", "type": "Bot"}})
            return srv.api_transport(method, url, headers, body, timeout)

        srv.set_pr(REPO, 1, head_sha="a" * 40, repo_private=False)
        cfg = _make_config(profile_name="active_pr_ops", repos=(REPO,), app_slug="code-mower-app")
        provider = InstallationTokenProvider(cfg, transport=srv.auth_transport, signer=_dummy_signer, clock=srv.clock)
        cli = GitHubAppClient(provider, transport=_transport, clock=srv.clock, sleep=srv.clock.sleep, allow_single_file_config_read=True)
        cli.get_pull_request(REPO, 1)
        calls.clear()
        # 401 with halt_on_unauthorized=False, allow_retry=False raises GitHubAPIError without retrying or halting!
        with self.assertRaises(GitHubAPIError) as ctx:
            cli.get_default_branch_policy_text(REPO, "main", repo_private=False, halt_on_unauthorized=False, allow_retry=False)
        self.assertEqual((ctx.exception.status, provider.is_halted_for(repo=REPO), len(calls)), (401, False, 1))
        fail_401[0] = False
        fetched = cli.get_default_branch_policy_text(REPO, "main", repo_private=False, halt_on_unauthorized=False, allow_retry=False)
        self.assertIsNotNone(fetched)
        self.assertIn("surface_ci_failures", fetched[0])
        # get_issue_comment returns None on 404; before_patch=False is invoked and raises PermissionProfileError before PATCH!
        self.assertIsNone(cli.get_issue_comment(REPO, 404, halt_on_unauthorized=False, allow_retry=False))
        hook_called: list[bool] = []
        with self.assertRaises(PermissionProfileError):
            cli.update_managed_issue_comment(REPO, 201, f"new\n{steward.STEWARD_CI_COMMENT_MARKER}", before_patch=lambda: (hook_called.append(True), False)[1])
        self.assertEqual(hook_called, [True])


if __name__ == "__main__":
    unittest.main()
