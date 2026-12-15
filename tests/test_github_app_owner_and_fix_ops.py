import hashlib
import unittest
from functools import partial
from code_mower.github_app import owner_and_fix_ops as ops, pr_ops_parity

REPO, SHA, ACTIONS = "owner/repo", "a" * 40, {"login": "github-actions[bot]"}
notify = partial(ops.plan_owner_notification, repo="Owner/Repo", number=7, label="Needs-Owner")

class OwnerAndFixOpsTests(unittest.TestCase):
    def setUp(self):
        lanes = {name: {"type": "audit", "driver": driver, "merge_authority": name != "muse", "informational": name == "muse", "adapter": adapter,
                        "labels": {"needs": f"needs-{name}-audit", "done": f"{name}-audit-done", "blocked": f"{name}-audit-blocked"}}
                 for name, driver, adapter in (("codex", "local_cli", ""), ("gitar", "saas_event", "gitar"), ("greptile", "saas_event", "greptile"), ("muse", "local_cli", ""))}
        self.identity = {"labels": {"built-by": "grok-build", "builder:cursor": "cursor"}, "fix_round_mentions": {"cursor": "@cursor"}}
        self.cfg = {"lanes": lanes, "builder_identity": self.identity, "profiles": {"local": {"lanes": ["codex"]}}, "owner_surface": {"needs_owner_label": "ask-owner"}}
        self.fix = partial(ops.plan_fix_round_dispatch, repo=REPO, pr_number=7, head_sha=SHA.upper(), cfg=self.cfg, event_label="CODEX-AUDIT-BLOCKED")
        self.extract = partial(ops.extract_trailer_and_saas_verdicts, pr_number=7, head_sha=SHA.upper(), cfg=self.cfg)

    def test_owner_assignment_and_replay_are_independent(self):
        plan = notify(kind="issue", actor="dev\nuser", cfg={"owner_surface": {"owner_login": "Ops"}})
        self.assertEqual((plan.repo, plan.to_dict()["assignees_to_add"], plan.marker), (REPO, ["Ops"], "<!-- CODE_MOWER_OWNER_NOTIFY:needs-owner:issue-7 -->"))
        self.assertTrue(plan.comment_body.startswith("@Ops - decision requested on this issue (labeled by dev user)."))
        replay = notify(existing_comments=[{"user": ACTIONS, "body": plan.comment_body}], owner_login="Ops")
        self.assertEqual((replay.already_notified, replay.comment_body, replay.has_mutations), (True, None, True))
        comments = [plan.marker, {"user": {"login": "dev"}, "body": plan.marker}]
        self.assertIsNotNone(notify(existing_comments=comments).comment_body)
        self.assertFalse(notify(existing_comments=comments, owner_login="Ops", current_assignees=["OPS"], trusted_comment_authors=[" Dev "]).has_mutations)
        for label, phrase in (("owner-decision", "owner decision is ready"), ("owner-sitting", "owner sitting needed"), ("gate:override", "gate:override was applied")):
            body = notify(label=label, head_sha=SHA.upper(), owner_login="todo_owner_login").comment_body
            self.assertTrue(body.startswith("repository owner - " + phrase) and body.endswith(f"\n\n<!-- CODE_MOWER_OWNER_NOTIFY:{label}:{SHA} -->"))

    def test_invalid_inputs(self):
        self.assertEqual(notify(label="bug").reason, "unrelated label")
        for args in (dict(number=True), dict(kind="pr"), dict(owner_login="@bad"), dict(head_sha=SHA[:7]), dict(label="bad label", cfg={"owner_surface": {"needs_owner_label": "bad label"}})):
            self.assertRaises(ValueError, notify, **args)
        for fn in (self.fix, self.extract):
            self.assertRaises(ValueError, fn, pr_number=0)
            self.assertRaises(ValueError, fn, head_sha="z" * 40)

    def test_fix_round_aliases_scope_and_deduplication(self):
        plan = self.fix(current_labels=["BUILT-BY", "builder:grok-bot"], lane_profile="local")
        self.assertEqual(plan.marker, f"<!-- CODE_MOWER_FIX_ROUND:{SHA}:codex:cursor -->")
        self.assertIn("@cursor The **codex** audit lane BLOCKED this PR (head aaaaaaa)", plan.comment_body)
        self.assertIn("re-add: `needs-codex-audit`. If a finding is wrong, reply with evidence and add `ask-owner`.", plan.comment_body)
        replay = self.fix(builder_lane="Grok", existing_comments=[{"user": ACTIONS, "body": plan.comment_body}])
        self.assertEqual((replay.status, replay.reason, replay.already_dispatched, replay.has_mutations), ("ok", "already_dispatched", True, False))
        self.assertTrue(self.fix(builder_lane="cursor", existing_comments=[plan.marker, {"user": {"login": "dev"}, "body": plan.marker}]).has_mutations)
        self.assertTrue(self.fix(builder_lane="cursor", existing_comments=[{"user": ACTIONS, "body": plan.marker}], trusted_comment_authors=[]).has_mutations)
        self.cfg["lanes"]["gitar"]["labels"]["needs"] = "needs-codex-audit"
        self.assertIn("re-add: `needs-codex-audit, needs-greptile-audit`", self.fix(builder_lane="cursor").comment_body)

    def test_dispatch_fails_closed(self):
        for args in (dict(is_fork=True), dict(base_repo="other/repo"), dict(head_repo="other/repo"), dict(event_label="bug"), dict(event_label="muse-audit-blocked")):
            self.assertEqual(self.fix(builder_lane="cursor", **args).status, "skipped")
        self.assertEqual(self.fix().reason, "no active builder vendor")
        self.assertEqual(self.fix(current_labels=["built-by", "builder:devin"]).reason, "ambiguous builder vendor")
        self.assertEqual(self.fix(builder_lane="devin").reason, "no fix-round mention configured")
        for mention in ("@other", "@x\n", "<!--", "-->", "x" * 17000):
            self.identity["fix_round_mentions"] = {"cursor": "@cursor", "grok": mention} if mention == "@other" else {"cursor": mention}
            self.assertRaises(ValueError, self.fix, builder_lane="cursor")

    def test_actions_digest_trust_and_pr_ops(self):
        body = f"Head SHA: {SHA}\n<!-- codex_audit_state: codex-audit-done -->\n<!-- CODE_MOWER_AUDIT_RUN: run_id=1 comment_id=9 -->"
        signed = body[:-4] + f" body_sha256={hashlib.sha256(body.encode()).hexdigest()} -->"
        comment = {"id": 9, "user": ACTIONS, "body": signed}
        self.assertEqual(self.extract(comments=[comment]), {})
        self.assertEqual(self.extract(reviews=[comment | {"commit_id": SHA}], attested_comment_ids={9}), {})
        for changes in (dict(id=10), dict(user={"login": "dev"}), dict(body=body), dict(body=body.lower()), dict(body=signed + "!"), dict(body=signed[:-5] + "z -->")):
            self.assertEqual(self.extract(comments=[comment | changes], attested_comment_ids={9, 10}), {})
        gitar = {"user": {"login": "gitar-ai[bot]"}, "body": f"Reviewed {SHA[:7]}\n<b>Code Review</b><kbd>Changes requested</kbd>"}
        verdicts = self.extract(comments=[comment, gitar], attested_comment_ids={9})
        self.assertEqual(verdicts, {"codex": "done", "gitar": "blocked"})
        self.assertEqual(self.extract(comments=[comment, gitar], lane_profile="local", attested_comment_ids={"9"}), {"codex": "done"})
        plan = pr_ops_parity.plan_pr_ops(repo=REPO, pr_number=7, cfg=self.cfg, event_action="poll", head_sha=SHA, head_ref="fix", base_ref="main",
                                        pr_author="dev", current_labels=["builder:cursor"], fresh_verdicts=ops.to_pr_ops_fresh_verdicts(verdicts))
        self.assertEqual(set(plan.labels_to_add), {"codex-audit-done", "gitar-audit-blocked"})
        self.assertRaises(ValueError, ops.to_pr_ops_fresh_verdicts, {"codex": "needs"})
        self.assertFalse(self.extract(comments=[gitar | {"body": "Reviewed bbbbbbb\n" + gitar["body"]}]))

    def test_review_precedence_and_inconclusive_evidence(self):
        run = {"name": "Greptile Review", "app": {"slug": "greptile-apps"}, "status": "completed", "pull_requests": [{"number": 7}],
               "head_sha": SHA, "conclusion": "success", "completed_at": "2026-01-02"}
        review = {"user": {"login": "greptile-apps[bot]"}, "id": 9, "commit_id": SHA, "submitted_at": "2026-01-01"}
        for state in ("DISMISSED", "PENDING"):
            self.assertEqual(self.extract(check_runs=[run], reviews=[review | {"state": state}]), {"greptile": "done"})
        self.assertEqual(self.extract(check_runs=[run], reviews=[review], review_comments_by_id={9: [{"body": 'alt="P1"'}]}), {"greptile": "blocked"})
        self.assertFalse(self.extract(check_runs=[run], reviews=[review]))
        self.assertFalse(self.extract(reviews=[review | {"id": "10"}, review], review_comments_by_id={9: [], 10: [{"body": "?"}]}))
        self.assertFalse(self.extract(check_runs=[run | {"conclusion": "neutral", "completed_at": "2026-01-03"}, run]))
        for change in (dict(status="queued"), dict(head_sha="b" * 40), dict(pull_requests=[]), dict(name="other"), dict(app={"slug": "dev"})):
            self.assertFalse(self.extract(check_runs=[run | change]))
        self.cfg["lanes"]["greptile"].update(adapter="", events=["check_run"], provider_config={"bot_authors": ["ci[bot]"], "check_run_names": ["Audit"]})
        check = run | {"app": {"slug": "ci"}, "name": "audit"}
        self.assertEqual(self.extract(check_runs=[check]), {"greptile": "done"})
        self.assertEqual(self.extract(check_runs=[check | {"conclusion": "failure"}, run]), {"greptile": "blocked"})
