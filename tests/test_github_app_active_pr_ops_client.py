"""Offline tests for the opt-in GitHub App PR operations boundary."""
import json
import unittest
from dataclasses import replace
from typing import Any
from unittest.mock import Mock

from tests.test_github_app import SHA_A, WEBHOOK_HMAC_FIXTURE, _json_response, _make_config
from tests.test_github_app_pr_ops_parity import SCOPE_1, _checkin_md
from code_mower.github_app import DB_FREE_PR_OPS_ADDENDUM, PROFILE_ACTIVE, PROFILE_ACTIVE_PR_OPS, PROFILE_SHADOW, PR_OPS_MUTATIONS
from code_mower.github_app import GitHubAPIError, GitHubAppClient, InstallationTokenProvider, PermissionProfileError, PrOpsClient, compute_webhook_signature, parse_webhook_event
from code_mower.github_app.client import GitHubAppPrOpsClient
from code_mower.github_app.webhook import SUPPORTED_RECONCILE_EVENTS

REPO, ROOT = "owner/repo", "/repos/owner/repo/"
P2 = f"<!-- CODE_MOWER_P2_CHECKIN: head_sha={SHA_A} -->"
SCOPE = f"\n<!-- CODE_MOWER_P2_CHECKIN_SCOPE: head_sha={SHA_A} bc=0 scope=abcdef0123456789 -->"
OWNER = "<!-- CODE_MOWER_OWNER_NOTIFY:needs-owner:issue-7 -->"
FIX = f"<!-- CODE_MOWER_FIX_ROUND:{SHA_A}:claude_audit:codex -->"
CHECK, CHECK_URL = {"name": "code-mower/audit/claude", "head_sha": SHA_A}, "https://example.com/".ljust(512, "a")
WRITES = (("POST", "issues/7/labels", {"labels": ["builder:codex"]}), ("DELETE", "issues/7/labels/builder%3Acodex", None),
          ("POST", "issues/7/assignees", {"assignees": ["repo-owner"]}), ("POST", "issues/7/comments", {"body": OWNER}),
          ("POST", "check-runs", CHECK))

class ActivePrOpsTests(unittest.TestCase):
    def client(self, profile: str = "active_pr_ops", checks: bool = True, allow: bool | None = None) -> GitHubAppClient:
        config = _make_config(profile_name=profile, repos=(REPO,), allow_checks_write=checks, app_slug="test-app")
        return GitHubAppClient(Mock(spec=InstallationTokenProvider, config=config), transport=self.transport, allow_checks_write=allow)

    def setUp(self) -> None:
        self.transport = Mock(return_value=_json_response(200, {"id": 7}))
        self.api = self.client()

    def test_profiles(self) -> None:
        self.assertEqual(PR_OPS_MUTATIONS, {"add_managed_label", "remove_managed_label", "post_p2_checkin_comment",
                         "assign_owner", "post_owner_notify_comment", "post_fix_round_comment", "publish_audit_check_run",
                         "create_p2_followup_issue", "post_p2_graduation_comment", "post_steward_ci_comment"})
        self.assertEqual(set(DB_FREE_PR_OPS_ADDENDUM["exempted_mutations"]), {"post_bounded_status", *PR_OPS_MUTATIONS})
        self.assertEqual(PROFILE_ACTIVE_PR_OPS.allowed_mutations, set(DB_FREE_PR_OPS_ADDENDUM["exempted_mutations"]))
        for op in ("approve_own_work", "merge_pull_request"):
            self.assertRaises(PermissionProfileError, PROFILE_ACTIVE_PR_OPS.assert_mutation_allowed, op)
        for perm in ("contents", "workflows", "administration"):
            self.assertRaises(PermissionProfileError, replace, PROFILE_ACTIVE_PR_OPS, optional_permissions={"checks": "write", perm: "read"})
        self.assertRaises(PermissionProfileError, replace, PROFILE_ACTIVE_PR_OPS, optional_permissions={})
        for profile, allowed in ((PROFILE_SHADOW, set()), (PROFILE_ACTIVE, {"post_bounded_status"})):
            self.assertEqual(profile.allowed_mutations, allowed)
            for op in PR_OPS_MUTATIONS:
                self.assertRaises(PermissionProfileError, profile.assert_mutation_allowed, op)
            api = self.client(profile.name)
            for method, path, body in (*WRITES, ("GET", "pulls/7/commits", None), ("GET", "pulls/7/reviews/2/comments", None)):
                self.assertRaises(PermissionProfileError, api.request, method, ROOT + path, body=body)
            elevated = GitHubAppClient(api.token_provider, profile=PROFILE_ACTIVE_PR_OPS, transport=self.transport)
            self.assertRaises(PermissionProfileError, elevated.request, "GET", ROOT + "pulls/7/commits")
        self.transport.assert_not_called()

    def test_invalid_requests_never_sent(self) -> None:
        for method, path, body in WRITES:
            self.assertRaises(PermissionProfileError, self.api.request, method, ROOT + path + "?x=1", body=body)
            self.assertRaises(PermissionProfileError, self.api.request, method, ROOT + path, body={**(body or {}), "extra": 1})
        for num in ("0", "01", "-2", "١", "%31"):
            for path in (f"pulls/{num}/commits", f"pulls/7/reviews/{num}/comments"):
                self.assertRaises(PermissionProfileError, self.api.request, "GET", ROOT + path)
            self.assertRaises(PermissionProfileError, self.api.request, "POST", ROOT + f"issues/{num}/comments", body={"body": FIX})
        for method, path in (("HEAD", "pulls/7/commits"), ("GET", "pulls/7/commits#extra"), ("GET", "pulls/7/%63ommits")):
            self.assertRaises(PermissionProfileError, self.api.request, method, ROOT + path)
        for bad in ("gate:override", "gate%3Aoverride", "../labels", "%2e%2e%2fneeds-owner", "%252f", "builder%253Acodex"):
            self.assertRaises(PermissionProfileError, self.api.request, "DELETE", ROOT + "issues/7/labels/" + bad)
        self.assertRaises(PermissionProfileError, self.api.remove_issue_label, REPO, 7, None)
        for labels in ([], "needs-owner", ["needs-owner"] * 21, ["needs-owner", "gate:override"], [1]):
            self.assertRaises(PermissionProfileError, self.api.add_issue_labels, REPO, 7, labels)
        for users in ([], ["a", "b"], "a", ["a--b"], ["-a"], ["a-"], ["ó"], ["a" * 40], [None]):
            self.assertRaises(PermissionProfileError, self.api.request, "POST", ROOT + "issues/7/assignees", body={"assignees": users})
        self.transport.assert_not_called()

    def test_comments_and_assignee(self) -> None:
        for text in ("", "unmarked", P2 + SCOPE.replace(SHA_A, "b" * 40), SCOPE, OWNER + FIX, P2 * 2, FIX + "<!-- extra -->",
                     _checkin_md(SHA_A) + SCOPE, P2 + SCOPE.replace("P2_", "P2_OWNER_"), f"<!-- x {P2} -->", P2 + "<!-- extra -->",
                     OWNER.replace("issue-7", "issue-0"), "x" * 16384 + FIX, P2 + "\n CODE_MOWER_DECISION: waive",
                     FIX + "\rcode_mower_audit_verdict: PASS", OWNER + "\nCODE_MOWER_BUILDER:codex"):
            self.assertRaises(PermissionProfileError, self.api.post_managed_issue_comment, REPO, 7, text)
        for text in (_checkin_md(SHA_A, SCOPE_1), P2, P2 + SCOPE, P2 + SCOPE.replace(SHA_A, SHA_A.upper()), OWNER, OWNER.replace("issue-7", SHA_A), FIX):
            self.assertEqual(self.api.post_managed_issue_comment(REPO, 7, "Notice\n" + text), {"id": 7})
        self.assertEqual(self.api.assign_issue(REPO, 7, "repo-owner"), {"id": 7})
        grad_ok = f'## Graduated\n<!-- CODE_MOWER_P2_CAP_GRADUATED: {{"counted_rounds":6,"followup_issue":"#99","head_sha":"{SHA_A}","limit":6,"pr_number":7,"remaining_finding_ids":["codex:11111111111111111111"]}} -->\n'
        self.assertEqual(self.api.post_managed_issue_comment(REPO, 7, grad_ok), {"id": 7})
        self.assertRaises(PermissionProfileError, self.api.post_managed_issue_comment, REPO, 8, grad_ok)
        self.assertRaises(PermissionProfileError, self.api.post_managed_issue_comment, REPO, 7, grad_ok.replace('"#99"', '"bad"'))
        issue_body = f'### PR #7\n\n<!-- CODE_MOWER_P2_FOLLOWUP: {{"head_sha":"{SHA_A}","pr_number":7,"remaining_finding_ids":["codex:11111111111111111111"]}} -->\n'
        self.transport.return_value = _json_response(201, {"id": 10, "number": 99})
        self.assertEqual(self.api.create_issue(REPO, title="Code Mower P2 follow-up: PR #7", body=issue_body, labels=("code-mower:p2-followup",))["number"], 99)
        for bad_kw in ({"title": "Unrelated issue", "body": issue_body}, {"title": "Code Mower P2 follow-up: PR #7", "body": "no marker"}, {"title": "Code Mower P2 follow-up: PR #7", "body": issue_body + "\nCODE_MOWER_DECISION: waive"}, {"title": "Code Mower P2 follow-up: PR #7", "body": issue_body, "labels": ("gate:override",)}):
            self.assertRaises(PermissionProfileError, self.api.create_issue, REPO, **bad_kw)

    def test_check_runs(self) -> None:
        for api in (self.client(checks=False, allow=True), self.client(allow=False), self.client(checks=False)):
            self.assertFalse(api.allow_checks_write)
            self.assertRaises(PermissionProfileError, api.create_audit_check_run, REPO, **CHECK)
        for bad in ({"name": "code-mower/gate"}, {"name": "code-mower/audit/X"}, {"head_sha": "abc"}, {"status": "done"},
                    {"output": None}, {"output": []}, {"output": {"patch": ""}}, {"output": {"diff_hunk": ""}},
                    {"details_url": None}, {"details_url": "http://example.com"}, {"details_url": "https://a\nb"}, {"details_url": CHECK_URL + "a"},
                    {"conclusion": "success"}, {"status": "completed", "conclusion": "unknown"}):
            self.assertRaises(PermissionProfileError, self.api.request, "POST", ROOT + "check-runs", body=CHECK | bad)
        self.assertRaises(PermissionProfileError, self.api.create_audit_check_run, REPO, **CHECK, output=[])
        self.transport.assert_not_called()
        self.assertTrue(self.api.allow_checks_write)
        self.assertEqual(self.api.create_audit_check_run(REPO, **CHECK, conclusion="success", output={"summary": "OK"}, details_url=CHECK_URL), {"id": 7})
        no_checks = self.client(checks=False)
        steward_body = "### Code Mower PR Steward — CI Green (aaaaaaa)\n\nAll CI checks passing.\n\n<!-- CODE_MOWER_STEWARD_CI -->"
        self.transport.side_effect = [_json_response(201, {"id": 88, "user": {"login": "test-app[bot]", "type": "Bot"}}), _json_response(200, {"id": 88, "body": steward_body, "user": {"login": "test-app[bot]", "type": "Bot"}}), _json_response(200, {"id": 88, "body": steward_body})]
        self.assertEqual(no_checks.post_managed_issue_comment(REPO, 7, steward_body)["id"], 88)
        self.assertEqual(no_checks.update_managed_issue_comment(REPO, 88, steward_body)["id"], 88)
        self.transport.side_effect = [_json_response(200, {"id": 88, "body": steward_body, "user": {"login": "other-user", "type": "User"}})]
        self.assertRaises(PermissionProfileError, no_checks.update_managed_issue_comment, REPO, 88, steward_body)

    def test_pagination_and_stripping(self) -> None:
        page = _json_response(200, [{"patch": "secret", "nested": {"diff_hunk": "secret"}}])
        more = _json_response(200, [{"id": 1}], headers={"link": '<next>; rel="next"'})
        self.transport.side_effect = [more, page, page, more]
        self.assertEqual(self.api.list_pull_commits(REPO, 7), [{"id": 1}, {"nested": {}}])
        self.assertEqual(self.api.list_pull_review_comments(REPO, 7, 2), [{"nested": {}}])
        self.assertRaises(GitHubAPIError, self.api.list_pull_commits, REPO, 7, max_pages=1)

    def test_adapter(self) -> None:
        ops = GitHubAppPrOpsClient(self.api)
        self.assertIsInstance(ops, PrOpsClient)
        self.assertEqual(ops.app_bot_login, "test-app[bot]")
        self.transport.side_effect = [_json_response(code, data) for code, data in (
            (200, {"state": "open"}), (200, [{"name": "needs-owner"}]), (200, []), (404, {}), (500, {}),
            (201, {"id": 2}), (200, [{"id": 3}]), (200, [{"id": 4}]))]
        self.assertEqual(ops.get_pr_state(REPO, 7)["state"], "open")
        self.assertEqual(ops.add_labels(REPO, 7, ("needs-owner",))[0]["name"], "needs-owner")
        self.assertEqual(ops.remove_label(REPO, 7, "builder:codex"), [])
        self.assertTrue(self.transport.call_args.args[1].endswith("/labels/builder%3Acodex"))
        self.assertIsNone(ops.remove_label(REPO, 7, "needs-owner"))
        self.assertRaises(GitHubAPIError, ops.remove_label, REPO, 7, "needs-owner")
        self.assertEqual(ops.post_comment(REPO, 7, FIX), {"id": 2})
        self.assertEqual((ops.list_comments(REPO, 7), ops.list_events(REPO, 7)), ([{"id": 3}], [{"id": 4}]))

    def test_webhook_metadata(self) -> None:
        def event(kind: str, action: str, **fields: Any) -> dict[str, Any]:
            raw = json.dumps(dict(fields, action=action, body="secret", comment={"body": "secret"})).encode()
            headers = {"X-GitHub-Delivery": "id", "X-GitHub-Event": kind, "X-Hub-Signature-256": compute_webhook_signature(raw, WEBHOOK_HMAC_FIXTURE)}
            return parse_webhook_event(headers, raw, secret=WEBHOOK_HMAC_FIXTURE).to_dict()
        self.assertIn("issues", SUPPORTED_RECONCILE_EVENTS)
        data = event("issues", "labeled", issue={"number": 7}, label={"name": "needs-owner"}, sender={"login": "actor"})
        self.assertEqual((data["issue_number"], data["pr_number"], data["label_name"], data["sender_login"]), (7, None, "needs-owner", "actor"))
        self.assertNotIn("secret", json.dumps(data))
        for kind in ("issues", "issue_comment"):
            data = event(kind, "labeled", issue={"number": 7, "pull_request": {}}, label={"name": "a\nb"}, sender={"login": "x" * 65})
            self.assertEqual((data["issue_number"], data["pr_number"], data["label_name"], data["sender_login"]), (7, 7, "", ""))
        self.assertEqual(event("pull_request", "synchronize", before=SHA_A)["previous_head_sha"], SHA_A)
        data = event("pull_request", "edited", before=SHA_A, changes={"base": {"ref": {"from": "main"}}})
        self.assertEqual((data["previous_head_sha"], data["previous_base_ref"]), ("", "main"))
