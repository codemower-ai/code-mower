"""Offline control-plane wiring through the real App permission boundary."""
import json
import unittest
from dataclasses import replace
from unittest.mock import Mock
from urllib.parse import unquote, urlsplit

from tests.test_github_app import FakeGitHubServer, SHA_A, SHA_B, WEBHOOK_HMAC_FIXTURE, _dummy_signer, _json_response, _make_config
from tests.test_github_app_pr_ops_parity import _sample_cfg
from code_mower.github_app import GitHubAPIError, GitHubAppClient, InstallationTokenProvider, Reconciler, compute_webhook_signature, policy_parity as policy, reconciler
from code_mower.github_app.dispatcher import IdempotentAuditDispatcher, InlineTaskDispatcher, TaskDispatchError

REPO, PR = "owner/repo", 7

class OpsServer(FakeGitHubServer):
    def __init__(self, profile="active_pr_ops"):
        super().__init__(profile_name=profile, allow_actions_read=True)
        self.set_pr(REPO, PR, head_sha=SHA_A, labels=("needs-owner", "gemini-audit-done", "claude-audit-done"))
        self.pr, self.writes, self.sent = self.prs[REPO, PR], [], []
        self.pr["commits"] = 1
        self.pr["head"]["repo"] = {"full_name": REPO, "id": 101}
        self.cfg = _sample_cfg(include_gemini=True)
        self.cfg["owner_surface"]["owner_login"] = "repo-owner"
        self.cfg["builder_identity"]["fix_round_mentions"] = {"codex": "@codex"}
        self.cfg["lanes"]["claude_audit"]["provider_config"] = {"bot_authors": ["peer[bot]"]}
        self.add_attested_audit(REPO, SHA_A, lane="claude", verdict="BLOCKED")

    def reconciler(self, **kwargs):
        config = _make_config(profile_name=self.profile.name, repos=(REPO,), allow_actions_read=True, app_slug="code-mower-app")
        provider = InstallationTokenProvider(config, transport=self.auth_transport, signer=_dummy_signer, clock=self.clock)
        client = GitHubAppClient(provider, transport=self.api_transport, clock=self.clock, sleep=self.clock.sleep)
        kwargs.setdefault("audit_dispatcher", IdempotentAuditDispatcher(self.sent.append))
        kwargs.setdefault("repo_policies", {REPO: policy.parse_repo_policy_projection({"pr_ops_config": self.cfg})})
        kwargs.setdefault("trusted_audit_app_slugs", ("code-mower-app",))
        return Reconciler(client, clock=self.clock, webhook_secret=WEBHOOK_HMAC_FIXTURE, trusted_audit_creators=("peer[bot]",), **kwargs)

    def api_transport(self, method, url, headers, body, timeout):
        path = unquote(urlsplit(url).path).removeprefix(f"/repos/{REPO}/")
        if method == "GET" and path == "pulls/7/commits":
            return _json_response(200, [{"sha": SHA_A.upper(), "commit": {"message": "change\n\nCODE_MOWER_BUILDER:codex"}}])
        if method == "GET" or path.startswith("statuses/"):
            return super().api_transport(method, url, headers, body, timeout)
        self.writes.append((method, path))
        data = json.loads(body or "{}")
        if method == "DELETE" and path.startswith("issues/7/labels/"):
            self.pr["labels"].remove({"name": path.split("/")[-1]})
        elif path == "issues/7/labels":
            self.pr["labels"].extend({"name": name} for name in data["labels"])
            return _json_response(200, self.pr["labels"])
        elif path == "issues/7/assignees":
            self.pr["assignees"] = [{"login": name} for name in data["assignees"]]
        elif path == "issues/7/comments":
            self.comments.setdefault((REPO, PR), []).append(dict(data, user={"login": self.app_bot_login}))
        else:
            raise AssertionError(path)
        return _json_response(200, {})

class WiringTests(unittest.TestCase):
    def test_webhook_to_reconciliation_and_idempotent_writes(self):
        server, tasks = OpsServer(), []
        server.cfg["lanes"]["muse_cli"].pop("trigger_policy")
        server.add_attested_audit(REPO, SHA_A, lane="muse", verdict="PASS")
        server.reviews[REPO, PR] = [{"user": {"login": "peer[bot]"}, "commit_id": SHA_A, "submitted_at": "2026-12-01T00:00:00Z",
                                    "body": "<!-- claude_audit_state: claude-audit-done -->"}]
        rec = server.reconciler(dispatcher=InlineTaskDispatcher(tasks.append))
        self.assertEqual(rec.repo_publish_mode(REPO), "active")
        for action in ("synchronize", "edited"):
            raw = json.dumps(dict(repository={"full_name": REPO, "id": 101}, pull_request=server.pr, action=action,
                before=SHA_B, label={"name": "needs-owner"}, changes={"base": {"ref": {"from": "old"}}})).encode()
            rec.handle_webhook({"X-GitHub-Event": "pull_request", "X-GitHub-Delivery": action,
                "X-Hub-Signature-256": compute_webhook_signature(raw, WEBHOOK_HMAC_FIXTURE)}, raw)
        self.assertEqual((tasks[0].action, tasks[0].previous_head_sha, tasks[0].label_name), ("synchronize", SHA_B, "needs-owner"))
        self.assertTrue(tasks[1].base_ref_changed)
        self.assertEqual(rec.execute_task(tasks[0])[0].status, "published")
        self.assertEqual({row["name"] for row in server.pr["labels"]},
            {"builder:codex", "needs-owner", "needs-gemini-audit", "claude-audit-blocked", "muse-audit-done"})
        self.assertEqual(server.pr["assignees"], [{"login": "repo-owner"}])
        bodies = [c["body"] for c in server.comments[REPO, PR]]
        for marker in ("OWNER_NOTIFY:needs-owner", "FIX_ROUND:" + SHA_A + ":claude_audit:codex"):
            self.assertEqual(sum(marker in body for body in bodies), 1)
        writes = server.writes.copy()
        rec.reconcile_pr(REPO, PR)
        self.assertEqual(server.writes, writes)
        self.assertEqual([(t.lane, t.head_sha, t.source, t.delivery_id) for t in server.sent], [("gemini", SHA_A, "webhook", "synchronize")])
        rec.execute_task(tasks[1])
        self.assertIn({"name": "needs-claude-audit"}, server.pr["labels"])

    def test_transient_review_failure_retries_dispatch(self):
        server = OpsServer()
        rec = server.reconciler()
        error = GitHubAPIError("GET", "/pulls/7/reviews", 503)
        rec.client.list_pull_reviews = Mock(side_effect=[error, error, ()])
        self.assertRaises(GitHubAPIError, rec.reconcile_pr, REPO, PR)
        result = rec.poll_once().repositories[0].pr_results[0]
        self.assertEqual((result.status, result.error, server.sent), ("error", "HTTP 503", []))
        rec.poll_once()
        self.assertEqual([task.lane for task in server.sent], ["gemini"])

    def test_dispatch_isolates_sender_failure_and_retries_failed_claim(self):
        server = OpsServer()
        server.audit_check_runs.clear()
        server.pr["labels"] = [{"name": n} for n in ("builder:codex", "needs-codex-audit", "needs-claude-audit", "needs-gemini-audit")]
        server.add_attested_audit(REPO, SHA_A, lane="gemini", verdict="PASS", pr_numbers=(PR,))
        server.set_pr(REPO, 8, head_sha=SHA_B, labels=("builder:codex", "needs-claude-audit"))
        server.prs[REPO, 8]["commits"] = 1
        server.prs[REPO, 8]["head"]["repo"] = server.pr["head"]["repo"]
        orig_transport = server.api_transport

        def _transport_with_pr8(method, url, headers, body, timeout):
            path = unquote(urlsplit(url).path).removeprefix(f"/repos/{REPO}/")
            if method == "GET" and path == "pulls/8/commits":
                return _json_response(200, [{"sha": SHA_B.upper(), "commit": {"message": "change\n\nCODE_MOWER_BUILDER:codex"}}])
            if method in {"POST", "DELETE"} and path.startswith("issues/8/"):
                return _json_response(200, [])
            return orig_transport(method, url, headers, body, timeout)

        server.api_transport = _transport_with_pr8  # type: ignore[method-assign]
        send = Mock(spec_set=server.sent.append, side_effect=[RuntimeError("offline"), None, None, RuntimeError("offline"), None])
        dispatcher = IdempotentAuditDispatcher(send)
        rec = server.reconciler(audit_dispatcher=dispatcher)
        self.assertIs(rec.audit_dispatcher, dispatcher)
        self.assertRaises(TypeError, server.reconciler, audit_dispatcher=send)
        results = rec.poll_once().repositories[0].pr_results
        self.assertEqual([(r.pr_number, r.status, r.error) for r in results], [(PR, "error", "dispatch_failed"), (8, "published", None)])
        self.assertRaisesRegex(TaskDispatchError, "audit dispatch failed for claude: RuntimeError", rec.reconcile_pr, REPO, PR)
        rec.reconcile_pr(REPO, PR)
        rec.reconcile_pr(REPO, PR)
        self.assertEqual([call.args[0].lane for call in send.call_args_list], ["claude", "claude", "gemini", "claude", "claude"])
        # Without policy lanes, no raw needs-*-audit fallback dispatch occurs.
        no_pol_sent: list = []
        rec_no_pol = server.reconciler(audit_dispatcher=IdempotentAuditDispatcher(no_pol_sent.append), repo_policies={})
        rec_no_pol.reconcile_pr(REPO, PR)
        self.assertEqual(no_pol_sent, [])

    def test_pr_ops_require_active_profile_mode_and_explicit_head_repo(self):
        for profile, modes in (("shadow", None), ("active", None), ("active_pr_ops", {REPO: "shadow"}), ("active_pr_ops", None)):
            server = OpsServer(profile)
            if profile == "active_pr_ops" and modes is None:
                del server.pr["head"]["repo"]["full_name"]
            result = server.reconciler(repo_modes=modes).reconcile_pr(REPO, PR)
            self.assertEqual(result.status, "shadow_observed" if modes or profile == "shadow" else "published")
            self.assertEqual((server.writes, server.sent), ([], []))

    def test_policy_roundtrip_and_invalid_projections(self):
        for text in ("version: 1\nmerge_authority_excludes_author: false\n", "version: 1\nowner_surface: null\nauto_approve: null\n"):
            self.assertEqual(policy.parse_repo_policy_text(text).policy_error, "repo_policy_invalid")
            self.assertRaises(ValueError, policy.export_repo_policy_projection, text)
        text = "version: 2\npreset: team\nauto_approve:\n  enabled: true\n  allowed_path_prefixes: [docs/]\n"
        parsed = policy.parse_repo_policy_text(text)
        self.assertTrue(parsed.auto_approve.enabled)
        self.assertEqual(set(parsed.pr_ops_config["lanes"]), {"codex", "claude"})
        self.assertEqual(parsed, policy.parse_repo_policy_projection({"version": "2", "preset": "team", "auto_approve": {"enabled": True, "allowed_path_prefixes": ["docs/"]}}))
        self.assertEqual(parsed, policy.parse_repo_policy_projection(policy.export_repo_policy_projection(text)))
        self.assertRaises(ValueError, policy.export_repo_policy_projection, "version: 2\n")
        for bad in (None, [], {"x": 0}, {"lanes": []}, {"profiles": "x"}, {"builder_identity": {"bad": {}}}, {"owner_surface": None},
                    {"owner_surface": {"owner_login": "@bad"}}, {"merge_authority_excludes_author": 1}, {"merge_authority_excludes_author": False}):
            self.assertEqual(policy.parse_repo_policy_projection({"pr_ops_config": bad}).policy_error, "repo_policy_invalid")
        for bad in ({"version": 2}, {"auto_approve": None}, {"auto_approve": []}, {"auto_approve": {"enabled": "yes"}}):
            self.assertEqual(policy.parse_repo_policy_projection(bad).policy_error, "repo_policy_invalid")

    def test_auto_approve_is_advisory_only(self):
        server = OpsServer("active")
        enabled = policy.parse_repo_policy_projection({"auto_approve": {"enabled": True, "allowed_path_prefixes": ["docs/"]}})
        server.files[REPO, PR] = [{"filename": ".github/workflows/check.yml"}, {"filename": "tests/test_api.py", "status": "removed"}]
        off, on = [server.reconciler(repo_policies={REPO: p}).reconcile_pr(REPO, PR).verdict for p in (policy.parse_repo_policy_projection({}), enabled)]
        self.assertFalse(off.to_dict()["auto_approve_eligible"] or off.auto_approve_demoted or on.auto_approve_eligible)
        self.assertEqual((on.state, on.reasons, on.description), (off.state, off.reasons, off.description))
        self.assertTrue({"missing_calibration_scorecard", "protected_path_human_mandatory", "test_deletions_detected"} <= set(on.auto_approve["reasons"]))
        shared = reconciler.aggregate_shared_head_verdict([on, replace(off, pr_number=8, auto_approve_eligible=True)])
        self.assertEqual((shared.auto_approve_eligible, shared.auto_approve_demoted), (False, True))
        self.assertEqual(server.writes, [])

    def test_dependabot_pr_gets_external_bot_label_and_passes_gate_end_to_end(self):
        server = OpsServer("active_pr_ops")
        server.prs.clear()
        server.set_pr(REPO, 1626, head_sha=SHA_A, labels=("dependencies", "python", "codex-audit-done", "claude-audit-done"))
        dep_pr = server.prs[REPO, 1626]
        dep_pr["user"] = {"login": "dependabot[bot]", "type": "Bot"}
        dep_pr["commits"] = 1
        dep_pr["head"] = {"sha": SHA_A, "ref": "dependabot/pip/mcp-2.2.0", "repo": {"full_name": REPO, "id": 101}}
        server.files[REPO, 1626] = [{"filename": "pyproject.toml", "status": "modified", "additions": 1, "deletions": 1}]
        server.set_checks(REPO, SHA_A, [{"name": "ci/unit", "status": "completed", "conclusion": "success"}])
        server.add_attested_audit(REPO, SHA_A, lane="codex", verdict="PASS", pr_numbers=(1626,))
        server.add_attested_audit(REPO, SHA_A, lane="claude", verdict="PASS", pr_numbers=(1626,))
        server.cfg = _sample_cfg()
        dep_commits = [{
            "sha": SHA_A,
            "author": {"login": "dependabot[bot]", "type": "Bot"},
            "committer": {"login": "web-flow", "type": "User"},
            "commit": {"message": "chore(deps): bump mcp", "verification": {"verified": True, "reason": "valid"}},
        }]
        orig_transport = server.api_transport

        def dep_transport(method, url, headers, body, timeout):
            path = unquote(urlsplit(url).path).removeprefix(f"/repos/{REPO}/")
            if method == "GET" and path == "pulls/1626/commits":
                return _json_response(200, dep_commits)
            if method == "POST" and path == "issues/1626/labels":
                data = json.loads(body or "{}")
                dep_pr["labels"].extend({"name": name} for name in data["labels"])
                return _json_response(200, dep_pr["labels"])
            if method == "DELETE" and path.startswith("issues/1626/labels/"):
                dep_pr["labels"].remove({"name": path.split("/")[-1]})
                return _json_response(200, {})
            return orig_transport(method, url, headers, body, timeout)

        server.api_transport = dep_transport  # type: ignore[method-assign]
        rec = server.reconciler()

        # Pass 1: active_pr_ops labels PR #1626 with builder:external-bot.
        pass1 = rec.reconcile_pr(REPO, 1626)
        self.assertEqual(pass1.verdict.reasons, ("builder_provenance_missing",))
        self.assertIn({"name": "builder:external-bot"}, dep_pr["labels"])

        # Pass 2 (after labeled webhook/poll): gate verifies bot commits and passes with Claude + Codex.
        pass2 = rec.reconcile_pr(REPO, 1626)
        self.assertEqual((pass2.status, pass2.verdict.state, pass2.verdict.reasons), ("published", "success", ("gate_passed",)))

        # Unsigned spoofed dependabot commit fails closed IMMEDIATELY on first reconcile (never passes transiently) and strips stale label!
        dep_pr["commits"] = 2
        dep_pr["head"]["sha"] = SHA_B
        dep_commits.append({
            "sha": SHA_B,
            "author": {"login": "dependabot[bot]", "type": "Bot"},
            "committer": {"login": "octocat", "type": "User"},
            "commit": {"message": "fix: spoofed", "verification": {"verified": False, "reason": "unsigned"}},
        })
        server.set_checks(REPO, SHA_B, [{"name": "ci/unit", "status": "completed", "conclusion": "success"}])
        server.add_attested_audit(REPO, SHA_B, lane="codex", verdict="PASS", pr_numbers=(1626,))
        server.add_attested_audit(REPO, SHA_B, lane="claude", verdict="PASS", pr_numbers=(1626,))
        pass3 = rec.reconcile_pr(REPO, 1626)
        self.assertEqual((pass3.verdict.state, pass3.verdict.reasons), ("pending", ("builder_provenance_missing",)))
        self.assertNotIn({"name": "builder:external-bot"}, dep_pr["labels"])
