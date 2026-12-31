"""Metadata-only size enforcement through the active GitHub App reconciler."""
import json
import unittest
from dataclasses import replace

from code_mower.github_app import default_metadata_gate_evaluator, policy_parity as policy, reconciler
from tests.test_github_app import SHA_A, SHA_B
from tests.test_github_app_p0_reconciler_wiring import OpsServer, PR, REPO

V2 = "version: 2\npreset: team\nbudgets:\n  max_pr_lines: 600\n"
LIMIT = policy.parse_repo_policy_text(V2)
BLOCKED = ("pr_size_exceeded",)


def active(repo_policy, lines=1769, files=1):
    server = OpsServer()
    server.audit_check_runs.clear()
    server.pr.update(labels=[{"name": "builder:codex"}, {"name": "needs-claude-audit"}],
                     additions=lines - 100, deletions=100, changed_files=files)
    server.files[REPO, PR] = [{"filename": f"src/{i}.py"} for i in range(files)]
    server.comments[REPO, PR] = []
    server.set_checks(REPO, SHA_A, [dict(name="ci", status="completed", conclusion="success")])
    return server, server.reconciler(repo_policies={REPO: repo_policy}, owner_logins=("owner",),
                                     decision_authorities=("delegate",))


class PrSizeGuardrailTests(unittest.TestCase):
    def test_policy_formats(self):
        for data in ({}, {"max_pr_lines": None, "max_pr_files": None}, {"max_pr_lines": 600, "max_pr_files": 15}):
            self.assertEqual(policy.parse_repo_policy_projection(data), policy.RepoPolicy(from_default_branch_config=True, **data))
        v1 = "version: 1\naudit:\n  max_pr_lines: 600\n"
        self.assertEqual(policy.parse_repo_policy_text(v1).policy_error, "repo_policy_invalid")
        self.assertEqual(policy.parse_repo_policy_text(v1 + "  max_pr_files: 15\n").policy_error, "repo_policy_invalid")
        for text, lines in (("version: 2\npreset: team\n", None), (V2, 600)):
            parsed = policy.parse_repo_policy_text(text)
            self.assertEqual((parsed.policy_error, parsed.max_pr_lines, parsed.max_pr_files), (None, lines, None))
            exported = json.loads(json.dumps(policy.export_repo_policy_projection(text)))
            self.assertEqual(policy.parse_repo_policy_projection(exported), parsed)
        self.assertEqual(policy.parse_repo_policy_text(V2 + "  max_pr_files: 15\n").policy_error, "repo_policy_invalid")
        for key in ("max_pr_lines", "max_pr_files"):
            invalid = (False, True, "invalid", 1.5, 0, -1)
            for bad in (*invalid, None):
                v2 = {"version": 2, "budgets": {key: bad}}
                self.assertEqual(policy.parse_repo_policy_projection(v2).policy_error, "repo_policy_invalid")
            for bad in (*invalid, "15"):
                self.assertEqual(policy.parse_repo_policy_projection({key: bad}).policy_error, "repo_policy_invalid")

    def test_unset_and_within_budget_dispatch_then_pass(self):
        unset_pol = policy.parse_repo_policy_text("version: 2\npreset: team\n")
        for cfg, lines, files in ((unset_pol, 1769, 40), (LIMIT, 400, 1),
                                  (policy.parse_repo_policy_text(V2), 400, 1), (LIMIT, 600, 1)):
            server, rec = active(cfg, lines, files)
            self.assertEqual(rec.reconcile_pr(REPO, PR).verdict.reasons, ("audit_pending",))
            self.assertEqual([task.lane for task in server.sent], ["claude"])
            server.add_attested_audit(REPO, SHA_A, lane="claude")
            self.assertEqual(rec.reconcile_pr(REPO, PR).verdict.state, "success")

    def test_excess_stops_dispatch(self):
        for cfg, message in ((policy.parse_repo_policy_text(V2), "1769 LOC exceeds max_pr_lines=600"),
                             (LIMIT, "1769 LOC exceeds max_pr_lines=600"),
                             (policy.parse_repo_policy_projection({"max_pr_files": 15}), "40 files exceeds max_pr_files=15")):
            server, rec = active(cfg, files=40)
            server.set_checks(REPO, SHA_A, [dict(name="ci", status="completed", conclusion="failure")])
            verdict = rec.reconcile_pr(REPO, PR).verdict
            self.assertEqual((verdict.context, verdict.state, verdict.reasons), ("code-mower/gate", "failure", BLOCKED))
            self.assertIn(message, verdict.description)
            self.assertEqual(server.sent, [])
        for draft, reason in ((False, "owner_hold_label"), (True, "pr_draft")):
            server, rec = active(LIMIT)
            server.pr["draft"] = draft
            if not draft:
                server.pr["labels"].append({"name": "needs-owner"})
            self.assertEqual(rec.reconcile_pr(REPO, PR).verdict.reasons, (reason,))
            self.assertEqual(server.sent, [])

    def test_metadata_fallbacks_and_drift(self):
        server, rec = active(replace(LIMIT, max_pr_files=1))
        snap = rec._build_snapshot(REPO, server.pr)
        self.assertEqual((snap.pr_changed_lines, snap.pr_changed_files), (1769, 1))
        for key in ("additions", "deletions"):
            fingerprint = reconciler._pr_metadata_fingerprint
            self.assertNotEqual(fingerprint(server.pr), fingerprint({**server.pr, key: 0}))
        snap = replace(snap, pr_changed_lines=None, pr_changed_files=None)
        self.assertEqual(default_metadata_gate_evaluator(snap).reasons, BLOCKED)
        snap = replace(snap, additions=True, changed_files_count=None)
        for entries in ((("a", "modified", 500, 101),), ("a", "b")):
            self.assertEqual(default_metadata_gate_evaluator(replace(snap, changed_files=entries)).reasons, BLOCKED)
        for item in (snap, replace(snap, changed_files_incomplete=True, pr_changed_lines=1)):
            verdict = default_metadata_gate_evaluator(item)
            self.assertEqual((verdict.state, verdict.reasons), ("pending", ("pr_size_metadata_unavailable",)))
        del server.pr["deletions"]
        self.assertEqual(rec.reconcile_pr(REPO, PR).verdict.reasons, ("pr_size_metadata_unavailable",))
        self.assertEqual([task.lane for task in server.sent], ["claude"])
        server.pr["labels"].append({"name": "gate:override"})
        verdict = rec.reconcile_pr(REPO, PR).verdict
        self.assertEqual((verdict.state, verdict.reasons), ("failure", ("gate_override_invalid_or_stale",)))

    def test_owner_override(self):
        for login, sha, changes in (("owner", SHA_A, False), ("delegate", SHA_A, False),
                                    ("owner", SHA_B, False), ("owner", SHA_A, True)):
            server, rec = active(LIMIT)
            label = {"name": "gate:override"}
            server.pr["labels"].append(label)
            server.timelines[REPO, PR] = [dict(event="committed", sha=sha),
                                          dict(event="labeled", actor={"login": login}, label=label)]
            if changes:
                server.reviews[REPO, PR] = [dict(user={"login": "owner"}, state="CHANGES_REQUESTED", commit_id=SHA_A)]
            allowed = login == "owner" and sha == SHA_A and not changes
            self.assertEqual(rec.reconcile_pr(REPO, PR).verdict.reasons, ("audit_pending",) if allowed else BLOCKED)
            self.assertEqual(len(server.sent), int(allowed))

    def test_custom_override_label_ignores_unvalidated_default_label(self):
        owner_review = [dict(user={"login": "owner"}, state="APPROVED", commit_id=SHA_A)]
        for name, actor, allowed in (("gate:override", "mallory", False), ("gate:override", "owner", False),
                                     ("owner:override", "owner", True)):
            server = OpsServer()
            server.audit_check_runs.clear()
            server.pr.update(labels=[{"name": "builder:codex"}, {"name": "needs-claude-audit"}],
                             additions=1669, deletions=100, changed_files=1)
            server.files[REPO, PR] = [{"filename": "src/0.py"}]
            server.comments[REPO, PR] = []
            server.set_checks(REPO, SHA_A, [dict(name="ci", status="completed", conclusion="success")])
            server.reviews[REPO, PR] = owner_review
            label = {"name": name}
            server.pr["labels"].append(label)
            server.timelines[REPO, PR] = [dict(event="committed", sha=SHA_A),
                                          dict(event="labeled", actor={"login": actor}, label=label)]
            rec = server.reconciler(repo_policies={REPO: LIMIT}, owner_logins=("owner",),
                                    decision_authorities=("delegate",), gate_override_label="owner:override")
            snap = rec._build_snapshot(REPO, server.pr)
            self.assertTrue(snap.owner_approved)
            self.assertEqual(rec.reconcile_pr(REPO, PR).verdict.reasons, ("audit_pending",) if allowed else BLOCKED)
            self.assertEqual(len(server.sent), int(allowed))
        snap = replace(snap, labels=("builder:codex", "gate:override"), gate_override_label="")
        self.assertEqual(default_metadata_gate_evaluator(snap).reasons, BLOCKED)

    def test_solo_owner_needs_agent_provenance_and_explicit_waiver(self):
        server, rec = active(LIMIT)
        snap = replace(rec._build_snapshot(REPO, server.pr), author="owner", owner_approved=True)
        self.assertEqual(default_metadata_gate_evaluator(snap).reasons, BLOCKED)
        marker = f"<!-- CODE_MOWER_DECISION: id=D by=owner scope=topic resolves=pr_size_exceeded head_sha={SHA_A} -->"
        snap = replace(snap, comments=({"user": {"login": "owner"}, "body": marker},))
        self.assertEqual(default_metadata_gate_evaluator(snap).reasons, ("audit_pending",))
        for change in (dict(labels=("builder:human",)), dict(owner_changes_requested=True), dict(repo="org/repo"),
                       dict(decision_authorities_override=True, decision_authorities=("delegate",))):
            self.assertEqual(default_metadata_gate_evaluator(replace(snap, **change)).reasons, BLOCKED)

    def test_solo_org_preset_pr_size_waiver(self):
        solo_limit = policy.parse_repo_policy_projection({"max_pr_lines": 600, "policy_profile": "solo"})
        server, rec = active(solo_limit)
        marker = f"<!-- CODE_MOWER_DECISION: id=D by=owner scope=topic resolves=pr_size_exceeded head_sha={SHA_A} -->"
        snap = replace(
            rec._build_snapshot(REPO, server.pr), repo="codemower-ai/code-mower", repo_owner_type="organization",
            author="owner", labels=("builder:antigravity", "needs-claude-audit"),
            comments=({"user": {"login": "owner"}, "body": marker},),
        )
        self.assertEqual(default_metadata_gate_evaluator(snap).reasons, ("audit_pending",))
        for change in (
            dict(repo_policy=policy.parse_repo_policy_projection({"max_pr_lines": 600, "policy_profile": "team"})),
            dict(repo_policy=policy.parse_repo_policy_projection({"max_pr_lines": 600, "policy_profile": "regulated"})),
            dict(repo_policy=policy.RepoPolicy(from_default_branch_config=True, max_pr_lines=600, policy_profile="")),
            dict(repo_policy=policy.RepoPolicy(from_default_branch_config=False, max_pr_lines=600, policy_profile="solo")),
            dict(repo_owner_type="user"),
            dict(repo_owner_type=""),
            dict(owner_logins=("owner", "co-owner")),
            dict(labels=("builder:human", "needs-claude-audit")),
            dict(labels=("needs-claude-audit",)),
            dict(comments=({"user": {"login": "intruder"}, "body": marker},)),
        ):
            self.assertEqual(default_metadata_gate_evaluator(replace(snap, **change)).reasons, BLOCKED)

    def test_owner_decisions(self):
        decision = dict(id="D", scope="pr_size", head_sha=SHA_A, by="owner")
        for login, fields in (("delegate", {}), ("owner", {"head_sha": SHA_B}), ("owner", {"scope": "protected_path"}),
                              ("owner", {"base_ref": "old"}), ("owner", {"base_sha": SHA_B}), ("owner", {"by": "orchestrator"})):
            server, rec = active(LIMIT)
            body = f"<!-- CODE_MOWER_DECISION: {json.dumps(decision | fields)} -->"
            server.comments[REPO, PR].append(dict(user={"login": login}, body=body))
            self.assertEqual(rec.reconcile_pr(REPO, PR).verdict.reasons, BLOCKED)
            self.assertEqual(server.sent, [])
        for marker in (json.dumps(decision), json.dumps(dict(decision, scope="topic", resolves="PR-SIZE")),
                       f"id=D by=owner scope=topic resolves=max_pr_lines ref={SHA_A}"):
            server, rec = active(LIMIT)
            server.timelines[REPO, PR] = [dict(event="base_ref_changed", created_at="2026-12-01T00:00:00Z")]
            comment = dict(user={"login": "owner"}, body=f"<!-- CODE_MOWER_DECISION: {marker} -->",
                           created_at="2026-11-30T00:00:00Z")
            server.comments[REPO, PR].append(comment)
            self.assertEqual(rec.reconcile_pr(REPO, PR).verdict.reasons, BLOCKED)
            self.assertEqual(server.sent, [])
            comment["created_at"] = "2026-12-02T00:00:00Z"
            self.assertEqual(rec.reconcile_pr(REPO, PR).verdict.reasons, ("audit_pending",))
            self.assertEqual([task.lane for task in server.sent], ["claude"])

    def test_pure_file_deletions_exempt_from_pr_size_while_preserving_guardrails(self):
        # Pure deletion cleanup PR (> max_pr_lines and > max_pr_files) dispatches audits and passes.
        cfg = replace(LIMIT, max_pr_files=2)
        server, rec = active(cfg, lines=100, files=3)
        server.pr.update(additions=0, deletions=2400, changed_files=3)
        server.files[REPO, PR] = [
            {"filename": f"src/legacy_{i}.py", "status": "removed", "additions": 0, "deletions": 800}
            for i in range(3)
        ]
        self.assertEqual(rec.reconcile_pr(REPO, PR).verdict.reasons, ("audit_pending",))
        self.assertEqual([task.lane for task in server.sent], ["claude"])
        server.add_attested_audit(REPO, SHA_A, lane="claude")
        verdict = rec.reconcile_pr(REPO, PR).verdict
        self.assertEqual(verdict.state, "success")

        # Mixed cleanup PR: removed files exempted, modified files <= 600 pass; modified > 600 still blocked.
        server, rec = active(LIMIT, lines=100, files=2)
        server.pr.update(additions=40, deletions=2060, changed_files=2)
        server.files[REPO, PR] = [
            {"filename": "src/legacy.py", "status": "removed", "additions": 0, "deletions": 2000},
            {"filename": "src/cli.py", "status": "modified", "additions": 40, "deletions": 60},
        ]
        self.assertEqual(rec.reconcile_pr(REPO, PR).verdict.reasons, ("audit_pending",))

        server, rec = active(LIMIT, lines=100, files=2)
        server.pr.update(additions=500, deletions=2101, changed_files=2)
        server.files[REPO, PR] = [
            {"filename": "src/legacy.py", "status": "removed", "additions": 0, "deletions": 2000},
            {"filename": "src/cli.py", "status": "modified", "additions": 500, "deletions": 101},
        ]
        v_over = rec.reconcile_pr(REPO, PR).verdict
        self.assertEqual((v_over.state, v_over.reasons), ("failure", BLOCKED))
        self.assertIn("601 non-deletion LOC (2000 deleted-file LOC excluded) exceeds max_pr_lines=600", v_over.description)
        self.assertEqual(server.sent, [])

        # Deleted test file does not trip pr_size, but STILL triggers test_integrity_guard_triggered.
        server, rec = active(LIMIT, lines=100, files=1)
        server.pr.update(additions=0, deletions=1500, changed_files=1)
        server.files[REPO, PR] = [{"filename": "tests/test_legacy.py", "status": "removed", "additions": 0, "deletions": 1500}]
        self.assertEqual(rec.reconcile_pr(REPO, PR).verdict.reasons, ("audit_pending",))
        server.add_attested_audit(REPO, SHA_A, lane="claude")
        v_test = rec.reconcile_pr(REPO, PR).verdict
        self.assertEqual((v_test.state, v_test.reasons), ("failure", ("test_integrity_guard_triggered",)))

        # Fail closed when per-file metadata is missing, inconsistent, duplicated, or removed has additions/previous_filename.
        for files_payload, adds, dels, count in (
            ([{"filename": "src/legacy.py", "status": "removed"}], 0, 1500, 1),
            ([{"filename": "src/legacy.py", "status": "removed", "additions": 1, "deletions": 1500}], 1, 1500, 1),
            ([{"filename": "src/legacy.py", "status": "removed", "additions": 0, "deletions": 1500, "previous_filename": "src/old.py"}], 0, 1500, 1),
            ([{"filename": "src/legacy.py", "status": "removed", "additions": 0, "deletions": 900}], 0, 1500, 1),
            ([{"filename": "src/legacy.py", "status": "modified", "additions": 0, "deletions": 1500}], 0, 1500, 1),
            ([{"filename": "src/legacy.py", "status": "removed", "additions": 0, "deletions": 750},
              {"filename": "./src/legacy.py", "status": "removed", "additions": 0, "deletions": 750}], 0, 1500, 2),
        ):
            server, rec = active(LIMIT, lines=100, files=count)
            server.pr.update(additions=adds, deletions=dels, changed_files=count)
            server.files[REPO, PR] = files_payload
            self.assertEqual(rec.reconcile_pr(REPO, PR).verdict.reasons, BLOCKED)
            self.assertEqual(server.sent, [])
