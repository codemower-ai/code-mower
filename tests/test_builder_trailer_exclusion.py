"""Focused tests for PR-side CODE_MOWER_BUILDER commit trailer author-exclusion (#1206)."""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

from code_mower import lane_delivery, lane_status, preflight
from code_mower.audit_labeler_lib import lineage_commit_messages, lineage_identity
from code_mower.builder_lineage import (
    Chain, ContractError, Identity, MAX_COMMIT_MESSAGES, Target,
    admit, commit_builder_lanes, extract_commit_builder_trailers, resolve, resolve_identity_only,
)
from code_mower.provider_runners.lineage import acquire
from lineage_consumer_fixtures import HEAD, REPO, complete_pr, git, pinned_repo, policy
from tests.legacy_config_fixtures import materialize_workflows

ROOT = Path(__file__).resolve().parents[1]


class BuilderTrailerExclusionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.identity = lineage_identity(policy())

    def test_non_prefix_branch_trailers_exclude_same_vendor_and_admit_cross_vendor(self) -> None:
        for branch, msg, excluded, admitted in (
            ("iter/fix-1", "Fix bug\n\nCODE_MOWER_BUILDER:claude", "claude", "codex"),
            ("feat/demo", "Add feature\r\n\r\ncode_mower_builder: codex-cli", "codex", "claude"),
        ):
            dec = resolve(Chain.from_arrivals(Target(REPO, 42, branch, HEAD), []),
                          self.identity, "human", [], commit_messages=[msg])
            self.assertEqual((dec.status, dec.current_writer), ("ready", excluded))
            self.assertFalse(admit(dec, excluded))
            self.assertTrue(admit(dec, admitted))

    def test_aliases_human_prose_disabled_identity_and_preflight_parity(self) -> None:
        for token, expected in (
            ("claude-code", {"claude"}), ("claude_code", {"claude"}), ("anthropic", {"claude"}),
            ("openai", {"codex"}), ("cursor", {"cursor"}), ("gemini", {"gemini"}),
            ("devin", {"devin"}), ("antigravity", {"antigravity"}),
            ("grok", {"cursor"}), ("grok-bot", {"cursor"}), ("xai", {"cursor"}),
            ("human", set()),
        ):
            msg = f"Subject\n\nCODE_MOWER_BUILDER:{token}"
            self.assertEqual(commit_builder_lanes([msg]), frozenset(expected))
            self.assertEqual(preflight._extract_commit_builder_trailers(msg), list(extract_commit_builder_trailers(msg)))

        prose = "Subject\n\nThis paragraph mentions CODE_MOWER_BUILDER:claude:\nCODE_MOWER_BUILDER:claude"
        self.assertEqual(extract_commit_builder_trailers(prose), ())
        body_and_trailer = "Subject\n\nBody:\nCODE_MOWER_BUILDER:claude\n\nCODE_MOWER_BUILDER:\n  codex"
        self.assertEqual(commit_builder_lanes([body_and_trailer]), frozenset({"codex"}))
        self.assertEqual(preflight._extract_commit_builder_trailers(body_and_trailer), ["codex"])

        dec = resolve_identity_only(Identity({"enabled": False}), "human", [], "iter/x",
                                    commit_messages=["S\n\nCODE_MOWER_BUILDER:claude"])
        self.assertEqual((dec.status, dec.contributors), ("ready", ()))

        grok_cfg = policy()
        grok_cfg["builder_identity"]["labels"]["builder:grok-bot"] = "cursor"
        grok_cfg["builder_identity"]["labels"]["builder:custom"] = "claude"
        grok_cfg["builder_identity"]["trailers"] = {
            "CODE_MOWER_BUILDER:grok-bot": "cursor",
            "CODE_MOWER_BUILDER:custom": "codex",
        }
        grok_id = lineage_identity(grok_cfg)
        self.assertEqual(dict(grok_id.labels)["builder:custom"], "claude")
        self.assertEqual(dict(grok_id.trailers)["custom"], "codex")
        self.assertEqual(dict(grok_id.trailers)["grok-bot"], "cursor")
        for labels, msg, expected_lane in (
            (["builder:grok-bot"], "Fix\n\nCODE_MOWER_BUILDER:grok", "cursor"),
            ([], "Fix\n\nCODE_MOWER_BUILDER:grok", "cursor"),
            (["builder:custom"], "Plain commit", "claude"),
            ([], "Fix\n\nCODE_MOWER_BUILDER:custom", "codex"),
        ):
            resolved = resolve(Chain.from_arrivals(Target(REPO, 42, "iter/grok", HEAD), []),
                               grok_id, "human", labels, commit_messages=[msg])
            self.assertEqual((resolved.status, resolved.contributors), ("ready", (expected_lane,)))
            self.assertFalse(admit(resolved, expected_lane))
        both = resolve(Chain.from_arrivals(Target(REPO, 42, "iter/grok", HEAD), []),
                       grok_id, "human", ["builder:custom"], commit_messages=["Fix\n\nCODE_MOWER_BUILDER:custom"])
        self.assertEqual((both.status, both.contributors), ("conflict", ("claude", "codex")))

        bad_cfg = policy()
        bad_cfg["builder_identity"]["trailers"] = {"CODE_MOWER_BUILDER:foo_bar": "claude", "CODE_MOWER_BUILDER:foo-bar": "codex"}
        with self.assertRaises(ContractError):
            lineage_identity(bad_cfg)

    def test_conflicting_malformed_and_unbounded_trailers_fail_closed(self) -> None:
        chain = Chain.from_arrivals(Target(REPO, 42, "iter/multi", HEAD), [])
        for labels, messages in (
            ([], ["C1\n\nCODE_MOWER_BUILDER:claude", "C2\n\nCODE_MOWER_BUILDER:codex"]),
            ([], ["C1\n\nCODE_MOWER_BUILDER: codex,\n  claude"]),
            (["builder:codex"], ["C1\n\nCODE_MOWER_BUILDER:claude"]),
        ):
            dec = resolve(chain, self.identity, "human", labels, commit_messages=messages)
            self.assertEqual((dec.status, dec.reason), ("conflict", "identity_branch_conflict"))
            self.assertFalse(admit(dec, "claude") or admit(dec, "codex"))

        for bad in (["S\n\nCODE_MOWER_BUILDER: !!!"], ["S\n\nCODE_MOWER_BUILDER:"],
                    ["S\n\nCODE_MOWER_BUILDER: claude, "], "not-a-list", ["ok"] * (MAX_COMMIT_MESSAGES + 1)):
            with self.assertRaises(ContractError):
                resolve(chain, self.identity, "human", [], commit_messages=bad)

    def test_acquire_reads_git_commit_trailers_and_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            base = pinned_repo(repo, policy())
            git(repo, "checkout", "-qb", "iter/test")
            (repo / "a.txt").write_text("hello\n", encoding="utf-8")
            git(repo, "add", "a.txt")
            git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                "-c", "commit.gpgsign=false", "commit", "-qm", "Iter change\n\nCODE_MOWER_BUILDER:claude")
            head = git(repo, "rev-parse", "HEAD")
            pr = complete_pr({"base": {"repo": {"full_name": REPO}, "sha": base}},
                             branch="iter/test", head=head, labels=[])
            with self.assertRaises(ContractError):
                acquire(REPO, 42, pr, checkout=repo, base_sha=base, fetch_comments=lambda: [], reviewer="claude")
            _, decision = acquire(REPO, 42, pr, checkout=repo, base_sha=base, fetch_comments=lambda: [], reviewer="codex")
            self.assertEqual((decision.status, decision.contributors), ("ready", ("claude",)))
            with self.assertRaises(ContractError):
                acquire(REPO, 42, complete_pr({"base": {"repo": {"full_name": REPO}, "sha": base}},
                                              branch="iter/test", head="f" * 40, labels=[]),
                        checkout=repo, base_sha=base, fetch_comments=lambda: [], reviewer="codex")

    def test_lineage_commit_messages_pagination_and_gate_workflow(self) -> None:
        pages = {1: [{"sha": HEAD, "commit": {"message": "Work\n\nCODE_MOWER_BUILDER:claude"}}]}
        self.assertEqual(lineage_commit_messages(lambda p, _s: pages.get(p, []), expected_count=1, expected_head_sha=HEAD),
                         ("Work\n\nCODE_MOWER_BUILDER:claude",))
        for kwargs in (
            {"expected_count": 251},
            {"expected_count": 2, "expected_head_sha": HEAD},
            {"expected_count": 1, "expected_head_sha": "c" * 40},
        ):
            with self.assertRaises(ContractError):
                lineage_commit_messages(lambda p, _s: pages.get(p, []), **kwargs)
        for bad_page in (
            [],
            [{"commit": {"message": "missing sha"}}],
            [{"sha": "not-a-sha", "commit": {"message": "bad sha"}}],
        ):
            with self.assertRaises(ContractError):
                lineage_commit_messages(lambda p, _s, bp=bad_page: bp if p == 1 else [], expected_head_sha=HEAD)

        lanes = [{"id": lane, "author_lane": lane, "done": f"{lane}-audit-done",
                  "blocked": f"{lane}-audit-blocked", "bot_authors": f"{lane}-audit-bot"}
                 for lane in ("codex", "claude")]
        codex_pass = {"user": {"login": "codex-audit-bot"},
                      "body": f"Head SHA: `{HEAD}`\n<!-- CODEX_AUDIT_STATE: codex-audit-done -->"}
        marker = 'python3 - "${labels_file}" "${comments_file}" "${events_file}" "${pr_file}" "${audit_runs_file}" <<\'PY\'\n'
        mat_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(mat_tmp.cleanup)
        rendered_gate = materialize_workflows(Path(mat_tmp.name)) / ".github/workflows/code-mower-gate.yml"
        for source in (rendered_gate,
                       ROOT / "src/code_mower/templates/workflows/code-mower-gate.yml.j2"):
            script = textwrap.dedent(source.read_text(encoding="utf-8").split(marker, 1)[1].split("\n          PY", 1)[0])
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                pr = complete_pr(branch="iter/fix-1", labels=["codex-audit-done"])
                paths = []
                for name, data in (("labels", pr["labels"]), ("comments", [[codex_pass]]),
                                   ("events", []), ("pr", pr), ("runs", [])):
                    p = tmp_path / f"{name}.json"
                    p.write_text(json.dumps(data), encoding="utf-8")
                    paths.append(str(p))
                base_env = os.environ | {
                    "PYTHONPATH": str(ROOT / "src"),
                    "CODE_MOWER_AUTHOR_EXCLUSION_JSON": json.dumps(self.identity.to_mapping()),
                    "CODE_MOWER_GATE_LANES_JSON": json.dumps(lanes), "CODE_MOWER_DECISION_AUTHORITIES": "",
                    "HEAD_SHA": HEAD, "PR_NUMBER": "42", "GITHUB_REPOSITORY": REPO,
                    "CODE_MOWER_OWNER_LOGIN": "", "CODE_MOWER_OWNER_LOGIN_OVERRIDE": "",
                    "CODE_MOWER_DECISION_AUTHORITIES_OVERRIDE": "",
                }
                for commits_payload, extra, expected_state, expected_text in (
                    (["Fix\n\nCODE_MOWER_BUILDER:claude"], {}, "success", "passed"),
                    (["C1\n\nCODE_MOWER_BUILDER:claude", "C2\n\nCODE_MOWER_BUILDER:codex"], {}, "failure", "identity_branch_conflict"),
                    ({"code": "bounded_commit_messages", "message": "PR commits truncated"}, {}, "failure", "PR commits truncated"),
                    (None, {"GITHUB_ACTIONS": "true"}, "failure", "missing"),
                ):
                    env = dict(base_env) | extra
                    if commits_payload is not None:
                        cpath = tmp_path / "commits.json"
                        cpath.write_text(json.dumps(commits_payload), encoding="utf-8")
                        env["COMMITS_FILE"] = str(cpath)
                    else:
                        env.pop("COMMITS_FILE", None)
                    res = subprocess.run([sys.executable, "-c", script, *paths], env=env, capture_output=True, text=True, timeout=15)
                    self.assertEqual(res.returncode, 0, res.stderr)
                    out = {k: shlex.split(v)[0] for line in res.stdout.splitlines() if "=" in line for k, v in (line.split("=", 1),) if v}
                    self.assertEqual(out["gate_state"], expected_state, out)
                    self.assertIn(expected_text, out["gate_description"])

                # When exclusion is disabled, >250 commits / missing COMMITS_FILE must not fail the gate.
                disabled_pr = complete_pr(branch="iter/fix-1", labels=["codex-audit-done", "claude-audit-done"])
                claude_pass = {"user": {"login": "claude-audit-bot"},
                               "body": f"Head SHA: `{HEAD}`\n<!-- CLAUDE_AUDIT_STATE: claude-audit-done -->"}
                disabled_paths = []
                for name, data in (("labels", disabled_pr["labels"]), ("comments", [[codex_pass, claude_pass]]),
                                   ("events", []), ("pr", disabled_pr), ("runs", [])):
                    p = tmp_path / f"disabled-{name}.json"
                    p.write_text(json.dumps(data), encoding="utf-8")
                    disabled_paths.append(str(p))
                disabled_env = dict(base_env) | {
                    "CODE_MOWER_AUTHOR_EXCLUSION_JSON": json.dumps({"enabled": False}),
                    "GITHUB_ACTIONS": "true",
                }
                for commits_payload in (
                    {"code": "bounded_commit_messages", "message": "PR commit count invalid or exceeds bounded trailer limit"},
                    None,
                ):
                    env = dict(disabled_env)
                    if commits_payload is not None:
                        cpath = tmp_path / "disabled-commits.json"
                        cpath.write_text(json.dumps(commits_payload), encoding="utf-8")
                        env["COMMITS_FILE"] = str(cpath)
                    else:
                        env.pop("COMMITS_FILE", None)
                    res = subprocess.run([sys.executable, "-c", script, *disabled_paths], env=env, capture_output=True, text=True, timeout=15)
                    self.assertEqual(res.returncode, 0, res.stderr)
                    out = {k: shlex.split(v)[0] for line in res.stdout.splitlines() if "=" in line for k, v in (line.split("=", 1),) if v}
                    self.assertEqual(out["gate_state"], "success", out)

    def test_disabled_exclusion_skips_commit_lookup_in_status_and_acquire(self) -> None:
        from test_controller import _config

        cfg = _config()
        cfg["merge_authority_excludes_author"] = False
        cfg["builder_identity"] = policy()["builder_identity"]
        cfg["decisions"] = policy()["decisions"]

        def gh_status(args):
            if args[:2] == ["pr", "list"]:
                return [{"number": 42, "headRefName": "iter/huge", "headRefOid": HEAD,
                         "author": {"login": "human"}, "labels": [], "isDraft": False,
                         "mergeStateStatus": "CLEAN", "statusCheckRollup": [{"context": "code-mower/gate", "state": "SUCCESS"}]}]
            if args[:2] == ["run", "list"]:
                return []
            if args[0] == "api" and "/commits?" in args[1]:
                raise AssertionError("commits should not be fetched when exclusion is disabled")
            return []

        report = lane_status.collect_status(
            repo=REPO, gh_json_runner=gh_status, lineage_config=cfg,
            command_runner=lambda args: subprocess.CompletedProcess(args, 0, "", ""),
        )
        self.assertEqual(report["remote"]["pull_requests"][0]["lineage"]["status"], "ready")

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            disabled_policy = policy() | {"merge_authority_excludes_author": False}
            base = pinned_repo(repo, disabled_policy)
            # Fabricated head SHA would fail git log if commit lookup ran, proving lookup is skipped.
            _, decision = acquire(REPO, 42, complete_pr(branch="iter/huge", head="f" * 40, labels=[]),
                                  checkout=repo, base_sha=base, fetch_comments=lambda: [])
            self.assertEqual((decision.status, decision.contributors), ("ready", ()))

    def test_lane_status_and_lane_delivery_agree_with_gate_on_trailer_pr(self) -> None:
        import argparse
        import base64
        import io
        from contextlib import redirect_stdout
        from unittest.mock import patch
        from lineage_consumer_fixtures import BASE, policy_text
        from test_controller import _config

        cfg = _config()
        cfg["builder_identity"] = policy()["builder_identity"]
        cfg["decisions"] = policy()["decisions"]
        commit_item = {"sha": HEAD, "commit": {"message": "Iter work\n\nCODE_MOWER_BUILDER:claude"}}

        def gh_status(args):
            if args[:2] == ["pr", "list"]:
                return [{"number": 42, "headRefName": "iter/feature", "headRefOid": HEAD,
                         "author": {"login": "human"}, "labels": [], "isDraft": False,
                         "mergeStateStatus": "CLEAN", "statusCheckRollup": []}]
            if args[:2] == ["run", "list"]:
                return []
            if args[0] == "api" and "/commits?" in args[1]:
                return [commit_item]
            return []

        report = lane_status.collect_status(
            repo=REPO, gh_json_runner=gh_status, lineage_config=cfg,
            command_runner=lambda args: subprocess.CompletedProcess(args, 0, "", ""),
        )
        status_lin = report["remote"]["pull_requests"][0]["lineage"]
        self.assertEqual((status_lin["status"], status_lin["current_writer"], status_lin["contributors"]),
                         ("ready", "claude", ["claude"]))
        self.assertEqual(status_lin["admitted_reviewers"], ["codex"])

        pr_payload = complete_pr(branch="iter/feature", head=HEAD, labels=[]) | {"commits": 1}

        class FakeIO:
            def _json(self, endpoint):
                if endpoint == f"repos/{REPO}/pulls/42":
                    return pr_payload
                if endpoint == f"repos/{REPO}/git/trees/{BASE}":
                    return {"truncated": False, "tree": [{"path": "code-mower.yml", "type": "blob", "sha": "d" * 40}]}
                if endpoint == f"repos/{REPO}/git/blobs/{'d' * 40}":
                    return {"encoding": "base64", "content": base64.b64encode(policy_text(cfg).encode()).decode()}
                if "/commits?" in endpoint:
                    return [commit_item]
                raise AssertionError(endpoint)

            def history(self, _target):
                from code_mower.builder_lineage import History
                return History([])

            def commit_messages(self, target, *, expected_count=None):
                return lineage_commit_messages(
                    lambda page, size: self._json(f"repos/{target.repo}/pulls/{target.pr_number}/commits?per_page={size}&page={page}"),
                    expected_count=expected_count, expected_head_sha=target.head_sha,
                )

        stdout = io.StringIO()
        with patch("code_mower.builder_lineage_producer.GitHub", return_value=FakeIO()), redirect_stdout(stdout):
            rc = lane_delivery._lineage_owner_main(argparse.Namespace(repo=REPO, pr=42, lineage_store=None))
        self.assertEqual(rc, 0)
        owner_lin = json.loads(stdout.getvalue())
        self.assertEqual((owner_lin["status"], owner_lin["current_writer"], owner_lin["contributors"]),
                         ("ready", "claude", ["claude"]))

    def test_identity_trailer_token_normalizes_underscores_and_rejects_collisions(self) -> None:
        identity = Identity({"enabled": True, "trailers": {"custom_builder": "claude"}})
        self.assertEqual(identity.trailers, (("custom-builder", "claude"),))
        for raw in ("custom_builder", "custom-builder", "CUSTOM__BUILDER"):
            decision = resolve_identity_only(
                identity, "human", [], "iter/custom",
                commit_messages=[f"Work\n\nCODE_MOWER_BUILDER: {raw}"],
            )
            self.assertEqual((decision.status, decision.contributors), ("ready", ("claude",)))
        with self.assertRaises(ContractError):
            Identity({"enabled": True, "trailers": {"custom_builder": "claude", "custom-builder": "codex"}})

    def test_staged_record_attributes_commit_trailers_and_skips_when_disabled(self) -> None:
        from code_mower.builder_lineage import History, Target
        from code_mower.builder_lineage_producer import Snapshot, staged_record
        from lineage_consumer_fixtures import BASE
        from lineage_producer_fixtures import AUTHORITY, TRANSPORT

        target = Target(REPO, 42, "iter/trailer-staged", HEAD)

        class StagedIO:
            def __init__(self, *, allow_commits: bool) -> None:
                self.allow_commits = allow_commits
                self.commit_calls = 0

            def snapshot(self, _target):
                return Snapshot(target, "human", ())

            def history(self, _target):
                return History([])

            def commit_messages(self, _target):
                self.commit_calls += 1
                if not self.allow_commits:
                    raise AssertionError("commit_messages must not be called when identity is disabled")
                return ("Work\n\nCODE_MOWER_BUILDER:claude",)

        with tempfile.TemporaryDirectory() as tmp:
            out_enabled = Path(tmp) / "enabled.json"
            roles = policy()
            env_enabled = {
                "LINEAGE_TARGET_JSON": json.dumps({"repo": target.repo, "pr_number": target.pr_number,
                                                   "branch": target.branch, "head_sha": target.head_sha}),
                "LINEAGE_POLICY_JSON": json.dumps({"base_sha": BASE, "identity": lineage_identity(roles).to_mapping(),
                                                   "roles": roles}),
                "LINEAGE_AUTHORITY_JSON": json.dumps(sorted(AUTHORITY.accounts)),
                "LINEAGE_TRANSPORT_JSON": json.dumps(TRANSPORT.__dict__),
                "LINEAGE_OUTPUT": str(out_enabled),
            }
            io_enabled = StagedIO(allow_commits=True)
            staged_record(env_enabled, io=io_enabled, clock=lambda: "2026-01-01T00:00:00+00:00")
            event = json.loads(out_enabled.read_text(encoding="utf-8"))
            self.assertEqual(io_enabled.commit_calls, 1)
            self.assertEqual(event["dimensions"]["lineage"]["current_writer"], "claude")
            self.assertEqual(event["dimensions"]["lineage"]["contributors"], ["claude"])

            out_disabled = Path(tmp) / "disabled.json"
            disabled_roles = roles | {"merge_authority_excludes_author": False}
            env_disabled = env_enabled | {
                "LINEAGE_POLICY_JSON": json.dumps({"base_sha": BASE,
                                                   "identity": lineage_identity(disabled_roles).to_mapping(),
                                                   "roles": disabled_roles}),
                "LINEAGE_OUTPUT": str(out_disabled),
            }
            io_disabled = StagedIO(allow_commits=False)
            from code_mower.builder_lineage_producer import ProducerRefusal
            with self.assertRaises(ProducerRefusal):
                staged_record(env_disabled, io=io_disabled, clock=lambda: "2026-01-01T00:00:00+00:00")
            self.assertEqual(io_disabled.commit_calls, 0)
            self.assertFalse(out_disabled.exists())

    def test_acquire_rejects_shallow_checkout_and_commit_count_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src"
            base = pinned_repo(src, policy())
            git(src, "checkout", "-qb", "iter/count-check")
            (src / "work.txt").write_text("one\n", encoding="utf-8")
            git(src, "add", "work.txt")
            git(src, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                "-c", "commit.gpgsign=false", "commit", "-qm", "Trailer work\n\nCODE_MOWER_BUILDER:claude")
            head = git(src, "rev-parse", "HEAD")

            # Matching commit count succeeds and attributes the claude trailer.
            pr_base = {"base": {"repo": {"full_name": REPO}, "sha": base}}
            _, decision = acquire(
                REPO, 42,
                complete_pr(pr_base, branch="iter/count-check", head=head, labels=[]) | {"commits": 1},
                checkout=src, base_sha=base, fetch_comments=lambda: [], reviewer="codex",
            )
            self.assertEqual((decision.status, decision.contributors), ("ready", ("claude",)))

            # Mismatched PR metadata commits count fails closed.
            with self.assertRaisesRegex(ContractError, "count"):
                acquire(
                    REPO, 42,
                    complete_pr(pr_base, branch="iter/count-check", head=head, labels=[]) | {"commits": 2},
                    checkout=src, base_sha=base, fetch_comments=lambda: [], reviewer="codex",
                )

            # Shallow clone fails closed even when HEAD contains trusted policy.
            shallow = Path(tmp) / "shallow"
            subprocess.run(
                ["git", "clone", "-q", "--depth=1", f"file://{src}", str(shallow)],
                check=True,
            )
            with self.assertRaisesRegex(ContractError, "Shallow"):
                acquire(
                    REPO, 42,
                    complete_pr({"base": {"repo": {"full_name": REPO}, "sha": head}},
                                branch="iter/count-check", head=head, labels=[]),
                    checkout=shallow, base_sha=head, fetch_comments=lambda: [], reviewer="codex",
                )

    def test_codex_audit_pr_recovers_stale_head_on_force_push_and_fails_closed_if_unchanged(self) -> None:
        from unittest.mock import patch
        from code_mower import codex_audit_pr as cap
        from code_mower.provider_runners.lineage import MissingCommitObjectError

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            base = pinned_repo(repo, policy())
            stale_head = "d" * 40
            moved_head = "e" * 40
            start_meta = complete_pr(branch="iter/force-push", head=stale_head, labels=[]) | {"commits": 1}
            moved_meta = complete_pr(branch="iter/force-push", head=moved_head, labels=[]) | {"commits": 1}
            config = cap.AuditConfig(
                "token",
                {REPO: repo},
                base_ref=base,
                dry_run=True,
                include_plan_context=False,
                include_decision_context=False,
            )

            with (
                patch.object(cap, "preflight_codex_cli", return_value="fixture"),
                patch.object(cap, "fetch_pull_request", side_effect=[start_meta, moved_meta]),
                patch.object(cap, "fetch_issue_comments", return_value=[]),
                patch.object(cap, "_fetch_base_ref", return_value=base),
                patch.object(cap, "_fetch_pr_head", return_value=None),
            ):
                result = cap.audit_pr(config, REPO, 42)
            self.assertEqual(result.verdict, "STALE")
            self.assertEqual(result.head_sha_start, stale_head)
            self.assertEqual(result.head_sha_end, moved_head)

            with (
                patch.object(cap, "preflight_codex_cli", return_value="fixture"),
                patch.object(cap, "fetch_pull_request", side_effect=[start_meta, start_meta]),
                patch.object(cap, "fetch_issue_comments", return_value=[]),
                patch.object(cap, "_fetch_base_ref", return_value=base),
                patch.object(cap, "_fetch_pr_head", return_value=None),
                self.assertRaises(MissingCommitObjectError),
            ):
                cap.audit_pr(config, REPO, 42)

    def test_start_lineage_round_uses_actual_pr_base_not_default_policy_base(self) -> None:
        import argparse
        from code_mower.builder_lineage import History, Target
        from code_mower.builder_lineage_producer import Snapshot

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "repo"
            default_base = pinned_repo(repo, policy())
            git(repo, "checkout", "-qb", "release/1.0")
            (repo / "release.txt").write_text("base\n", encoding="utf-8")
            git(repo, "add", "release.txt")
            # Unrelated commit between default_base and release/1.0 carries a DIFFERENT builder trailer.
            git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                "-c", "commit.gpgsign=false", "commit", "-qm", "Release prep\n\nCODE_MOWER_BUILDER:claude")
            release_base = git(repo, "rev-parse", "HEAD")

            git(repo, "checkout", "-qb", "codex/stacked-fix")
            (repo / "fix.txt").write_text("v1\n", encoding="utf-8")
            git(repo, "add", "fix.txt")
            git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                "-c", "commit.gpgsign=false", "commit", "-qm", "PR commit 1\n\nCODE_MOWER_BUILDER:codex")
            head1 = git(repo, "rev-parse", "HEAD")

            before_file = root / "before.json"
            before_file.write_text(json.dumps({
                "snapshot_complete": True, "kind": "pr", "number": "42", "pr_number": "42",
                "pr_state": "OPEN", "branch": "codex/stacked-fix", "head_sha": head1,
                "author": "human", "labels": ["builder:codex"],
            }), encoding="utf-8")

            class StackedGitFallbackIO:
                def target(self):
                    return Target(REPO, 42, "codex/stacked-fix", git(repo, "rev-parse", "HEAD"))

                def snapshot(self, _target):
                    return Snapshot(self.target(), "human", ("builder:codex",))

                def history(self, _target):
                    return History([])

                def _json(self, endpoint):
                    assert endpoint == f"repos/{REPO}/pulls/42"
                    return complete_pr(
                        {"base": {"repo": {"full_name": REPO}, "sha": release_base}},
                        branch="codex/stacked-fix", head=self.target().head_sha,
                        author="human", labels=["builder:codex"],
                    )

            class StackedApiIO(StackedGitFallbackIO):
                def __init__(self) -> None:
                    self.commit_calls = 0

                def commit_messages(self, target, *, expected_count=None):
                    self.commit_calls += 1
                    from code_mower.provider_runners.lineage import _git_commit_messages
                    return _git_commit_messages(repo, release_base, target.head_sha, expected_count=expected_count)

            for index, io_obj in enumerate((StackedGitFallbackIO(), StackedApiIO())):
                git(repo, "reset", "--hard", "-q", head1)
                output = root / f"event-{index}.json"
                args = argparse.Namespace(
                    cwd=str(repo),
                    writer_repo=REPO,
                    writer_lane="codex",
                    writer=f"round-{index}",
                    writer_state_dir=str(root / f"state-{index}"),
                    lineage_before=before_file,
                    lineage_base=default_base,
                    lineage_writer="codex-writer",
                    lineage_output=output,
                    lineage_handoff=None,
                    lineage_handoff_root=None,
                    lineage_store=None,
                    lineage_create=False,
                    lineage_branch=None,
                    lineage_created=None,
                )
                observer, finish = lane_delivery._start_lineage_round(
                    args, io=io_obj, runtime_observation=lambda: "ready",
                )
                observer.started(100 + index, 100 + index)
                (repo / "fix.txt").write_text(f"v2-{index}\n", encoding="utf-8")
                git(repo, "add", "fix.txt")
                git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                    "-c", "commit.gpgsign=false", "commit", "-qm", "PR commit 2\n\nCODE_MOWER_BUILDER:codex")
                observer.finish(quiescent=True)
                finish(argparse.Namespace(exit_code=0, reason="completed"))
                event = json.loads(output.read_text(encoding="utf-8"))
                self.assertEqual(event["dimensions"]["lineage"]["current_writer"], "codex")
                self.assertEqual(event["dimensions"]["lineage"]["contributors"], ["codex"])
                if isinstance(io_obj, StackedApiIO):
                    self.assertEqual(io_obj.commit_calls, 2)

    def test_validate_config_rejects_malformed_and_conflicting_builder_trailers(self) -> None:
        from copy import deepcopy
        from code_mower import config as cm_config

        base_cfg = policy()
        self.assertEqual(cm_config.validate_config(base_cfg), [])

        # Valid custom trailer token and equivalent alias/case-variant mappings pass.
        valid_cfg = deepcopy(base_cfg)
        valid_cfg["builder_identity"]["trailers"] = {
            "CODE_MOWER_BUILDER:my_bot": "claude_audit",
            "CODE_MOWER_BUILDER:my-bot": "claude",
            "CODE_MOWER_BUILDER:foo_bar": "Codex",
            "CODE_MOWER_BUILDER:foo-bar": "codex",
        }
        self.assertEqual(cm_config.validate_config(valid_cfg), [])
        self.assertEqual(dict(lineage_identity(valid_cfg).trailers)["foo-bar"], "codex")

        # Non-CODE_MOWER_BUILDER keys, empty tokens, and invalid token characters fail upfront.
        for bad_key in ("my-bot", "CODE_MOWER_BUILDER:", "CODE_MOWER_BUILDER:!!!", "CODE_MOWER_BUILDER:a:b"):
            bad_cfg = deepcopy(base_cfg)
            bad_cfg["builder_identity"]["trailers"] = {bad_key: "claude"}
            issues = cm_config.validate_config(bad_cfg)
            self.assertTrue(
                any(issue.path == f"builder_identity.trailers.{bad_key}" for issue in issues),
                (bad_key, issues),
            )

        # Conflicting normalized aliases (underscore vs hyphen) fail upfront.
        conflict_cfg = deepcopy(base_cfg)
        conflict_cfg["builder_identity"]["trailers"] = {
            "CODE_MOWER_BUILDER:my_bot": "claude",
            "CODE_MOWER_BUILDER:my-bot": "codex",
        }
        issues = cm_config.validate_config(conflict_cfg)
        self.assertTrue(
            any("conflicts with normalized trailer alias" in issue.message for issue in issues),
            issues,
        )

    def test_acquire_uses_pr_base_sha_when_policy_base_differs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            policy_base = pinned_repo(repo, policy())
            git(repo, "checkout", "-qb", "release/2.0")
            (repo / "release.txt").write_text("release base\n", encoding="utf-8")
            git(repo, "add", "release.txt")
            # Commit on release/2.0 ahead of policy_base carries an unrelated codex trailer.
            git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                "-c", "commit.gpgsign=false", "commit", "-qm", "Release prep\n\nCODE_MOWER_BUILDER:codex")
            release_base = git(repo, "rev-parse", "HEAD")

            git(repo, "checkout", "-qb", "iter/release-fix")
            (repo / "fix.txt").write_text("fix\n", encoding="utf-8")
            git(repo, "add", "fix.txt")
            git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                "-c", "commit.gpgsign=false", "commit", "-qm", "PR fix\n\nCODE_MOWER_BUILDER:claude")
            head = git(repo, "rev-parse", "HEAD")

            pr = complete_pr(
                {"base": {"repo": {"full_name": REPO}, "sha": release_base}},
                branch="iter/release-fix", head=head, labels=[],
            ) | {"commits": 1}
            # Codex is admitted (only claude is in release_base..head) and commits==1 matches.
            _, decision = acquire(
                REPO, 42, pr, checkout=repo, base_sha=policy_base,
                fetch_comments=lambda: [], reviewer="codex",
            )
            self.assertEqual((decision.status, decision.contributors), ("ready", ("claude",)))
            # Claude is excluded because the PR commit carries CODE_MOWER_BUILDER:claude.
            with self.assertRaises(ContractError):
                acquire(
                    REPO, 42, pr, checkout=repo, base_sha=policy_base,
                    fetch_comments=lambda: [], reviewer="claude",
                )

    def test_ensure_pr_base_commit_fetches_unfetched_remote_base_for_acquire(self) -> None:
        from code_mower.provider_runners.lineage import MissingCommitObjectError
        from code_mower.provider_runners.pr_worktree import ensure_pr_base_commit

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            origin = root / "origin"
            policy_base = pinned_repo(origin, policy())
            # Create a PR branch off policy_base with a claude trailer commit.
            git(origin, "checkout", "-qb", "iter/release-3-fix")
            (origin / "fix.txt").write_text("fix\n", encoding="utf-8")
            git(origin, "add", "fix.txt")
            git(origin, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                "-c", "commit.gpgsign=false", "commit", "-qm", "PR fix\n\nCODE_MOWER_BUILDER:claude")
            pr_head = git(origin, "rev-parse", "HEAD")

            # Advance release/3.0 independently of pr_head (so fetching pr_head does NOT fetch release_base).
            git(origin, "checkout", "-qb", "release/3.0", policy_base)
            (origin / "release.txt").write_text("release commit\n", encoding="utf-8")
            git(origin, "add", "release.txt")
            git(origin, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                "-c", "commit.gpgsign=false", "commit", "-qm", "Release advance\n\nCODE_MOWER_BUILDER:codex")
            release_base = git(origin, "rev-parse", "HEAD")

            # Clone only main into local and fetch only the PR branch (release_base is absent locally).
            local = root / "local"
            subprocess.run(
                ["git", "clone", "-q", "--single-branch", "--branch", "main", f"file://{origin}", str(local)],
                check=True,
            )
            git(local, "fetch", "-q", "origin", "refs/heads/iter/release-3-fix:refs/remotes/origin/iter/release-3-fix")

            pr = complete_pr(
                {"base": {"repo": {"full_name": REPO}, "ref": "release/3.0", "sha": release_base}},
                branch="iter/release-3-fix", head=pr_head, labels=[],
            ) | {"commits": 1}

            # Before fetching the PR base, acquire fails closed with plain ContractError (not MissingCommitObjectError).
            with self.assertRaisesRegex(ContractError, "PR base commit object is missing") as ctx:
                acquire(REPO, 42, pr, checkout=local, base_sha=policy_base,
                        fetch_comments=lambda: [], reviewer="codex")
            self.assertNotIsInstance(ctx.exception, MissingCommitObjectError)

            # After ensure_pr_base_commit fetches release/3.0, acquire succeeds and enforces claude exclusion.
            ensure_pr_base_commit(local, pr)
            _, decision = acquire(REPO, 42, pr, checkout=local, base_sha=policy_base,
                                  fetch_comments=lambda: [], reviewer="codex")
            self.assertEqual((decision.status, decision.contributors), ("ready", ("claude",)))
            with self.assertRaises(ContractError):
                acquire(REPO, 42, pr, checkout=local, base_sha=policy_base,
                        fetch_comments=lambda: [], reviewer="claude")

    def test_git_commit_messages_enforces_stdout_byte_budget(self) -> None:
        from code_mower.provider_runners.lineage import _git_commit_messages

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            base = pinned_repo(repo, policy())
            git(repo, "checkout", "-qb", "iter/large-msg")
            (repo / "work.txt").write_text("data\n", encoding="utf-8")
            git(repo, "add", "work.txt")
            large_msg = "Large commit\n\n" + ("x" * 200) + "\n\nCODE_MOWER_BUILDER:claude"
            git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                "-c", "commit.gpgsign=false", "commit", "-qm", large_msg)
            head = git(repo, "rev-parse", "HEAD")

            with self.assertRaisesRegex(ContractError, "byte budget"):
                _git_commit_messages(repo, base, head, max_bytes=64)
            msgs = _git_commit_messages(repo, base, head, max_bytes=1024)
            self.assertEqual(len(msgs), 1)
            self.assertIn("CODE_MOWER_BUILDER:claude", msgs[0])

    def test_git_commit_messages_forces_utf8_despite_latin1_log_encoding(self) -> None:
        from code_mower.provider_runners.lineage import _git_commit_messages

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            base = pinned_repo(repo, policy())
            git(repo, "checkout", "-qb", "iter/utf8-msg")
            git(repo, "config", "i18n.logOutputEncoding", "latin1")
            (repo / "work.txt").write_text("cafe\n", encoding="utf-8")
            git(repo, "add", "work.txt")
            git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                "-c", "commit.gpgsign=false", "commit", "-qm",
                "Caf\u00e9 fix \u2014 resum\u00e9\n\nCODE_MOWER_BUILDER:claude")
            head = git(repo, "rev-parse", "HEAD")

            msgs = _git_commit_messages(repo, base, head)
            self.assertEqual(len(msgs), 1)
            self.assertIn("Caf\u00e9", msgs[0])
            self.assertIn("CODE_MOWER_BUILDER:claude", msgs[0])


if __name__ == "__main__":
    unittest.main()
