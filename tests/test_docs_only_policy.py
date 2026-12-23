"""Unit tests for opt-in `blocking.docs_only_severities` policy and fail-closed Cloud Gate evaluation (Ref #1467)."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
from typing import Any
import unittest

from code_mower import cli as code_mower_cli, config as cm_config, policy_profiles, policy_spec
from code_mower.github_app import GitHubAppClient, InstallationTokenProvider, Reconciler, audit_dispatch, policy_parity
from code_mower.github_app.reconciler import PullRequestSnapshot, default_metadata_gate_evaluator
from tests.test_github_app import _dummy_signer, _make_config
from tests.test_github_app_policy_parity import CI_OK, FID_A, FID_B, SHAS, _PolicyFakeServer, _dec, _make_pub_comment

HEAD = SHAS[0]
DOCS_POLICY_YML = "version: 2\npreset: team\nblocking:\n  severities: [P0, P1, P2]\n  docs_only_severities: [P0, P1]\n  p2_round_limit: 6\nlanes: [claude, codex]\ngate_publisher: cloud_app\nprotected_paths: [docs/security/]\n"


def _run_policy(argv: list[str]) -> tuple[int, str, str]:
    out, err = StringIO(), StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = code_mower_cli.main(["policy", *argv])
    return rc, out.getvalue(), err.getvalue()


def _mk_cr(*, pr: int = 10, sha: str = HEAD, lane: str = "codex", verdict: str = "blocked", findings: list[dict[str, Any]] | None = None, count: int | None = None, trunc: bool = False, cid: int = 100, ts: str = "2026-12-14T00:05:00Z") -> dict[str, Any]:
    pl = audit_dispatch.AuditVerdictPayload(repo="acme/widget", pr_number=pr, head_sha=sha, lane=lane, verdict=verdict, digest="a" * 64, summary="Structured check run", findings_count=(len(findings) if count is None and findings is not None else count), findings=tuple(findings) if findings is not None else None, findings_truncated=trunc).to_check_run_payload()
    return {**pl, "id": cid, "app": {"slug": "code-mower-app"}, "started_at": ts, "completed_at": ts}


def _doc_file(path: str, status: str = "modified", *, additions: int = 2, deletions: int = 1, mode: str | None = "100644", old_mode: str | None = None, **extra: Any) -> dict[str, Any]:
    resolved_old = ("000000" if status == "added" else "100644") if old_mode is None else old_mode
    return {"filename": path, "status": status, "additions": additions, "deletions": deletions, **({"mode": mode} if mode is not None else {}), **({"old_mode": resolved_old} if resolved_old is not None else {}), **extra}


def _mk_snap(*, files: tuple[Any, ...] | None = ({"filename": "docs/guide.md", "status": "modified", "additions": 2, "deletions": 1, "old_mode": "100644", "new_mode": "100644"},), incomplete: bool = False, files_count: int | None = None, pr_files: int | None = None, base_ref: str = "main", default_branch: str = "main", policy: policy_parity.RepoPolicy | None = None, labels: tuple[str, ...] = ("builder:antigravity", "needs-codex-audit", "codex-audit-blocked"), runs: tuple[dict[str, Any], ...] = (), statuses: tuple[dict[str, Any], ...] = (), comments: tuple[dict[str, Any], ...] = (), pub_runs: dict[int, dict[str, Any]] | None = None, latest_base_change_at: str = "") -> PullRequestSnapshot:
    return PullRequestSnapshot(repo="acme/widget", repo_id=101, pr_number=10, head_sha=HEAD, state="open", draft=False, author="builder-bot", labels=labels, head_ref="antigravity/docs-update", base_ref=base_ref, updated_at="2026-12-14T00:00:00Z", default_branch=default_branch, changed_files=files, changed_files_incomplete=incomplete, changed_files_count=files_count, pr_changed_files=pr_files, check_runs=(CI_OK, *runs), commit_statuses=statuses, comments=comments, publication_runs=pub_runs or {}, actions_read_enabled=bool(pub_runs), decision_authorities=("triage-bot",), owner_logins=("repo-owner",), repo_policy=policy, latest_base_change_at=latest_base_change_at)


class DocsOnlyBlockingPolicyTests(unittest.TestCase):
    def test_policy_spec_defaults_valid_values_round_trip_and_projection(self) -> None:
        default_spec = policy_spec.load_policy_spec_text("version: 2\npreset: team\n")
        self.assertIsNone(default_spec.docs_only_severities)
        self.assertNotIn("docs_only_severities", default_spec.to_dict()["blocking"])
        self.assertNotIn("docs_only_severities", policy_spec.export_cloud_gate_projection(default_spec))
        self.assertIsNone(policy_spec.load_policy_spec_text("version: 2\npreset: team\nblocking:\n  docs_only_severities: null\n").docs_only_severities)

        for vals, want in ((["P0", "P1"], ("P0", "P1")), (["P1", "P0"], ("P0", "P1")), (["P0", "P1", "P2"], ("P0", "P1", "P2"))):
            spec = policy_spec.parse_policy_spec({"version": 2, "preset": "team", "blocking": {"severities": ["P0", "P1", "P2"], "docs_only_severities": vals}})
            compiled = policy_spec.compile_policy_spec_to_config(spec)
            proj = policy_spec.export_cloud_gate_projection(spec)
            parsed_proj = policy_parity.parse_repo_policy_projection(proj)
            self.assertEqual((spec.docs_only_severities, policy_spec.parse_policy_spec(spec.to_dict()), compiled["audit"]["docs_only_severities"], cm_config.validate_config(compiled), proj["docs_only_severities"], parsed_proj.policy_error, parsed_proj.docs_only_severities), (want, spec, list(want), [], list(want), None, want))

        spec, parsed_text = policy_spec.load_policy_spec_text(DOCS_POLICY_YML), policy_parity.parse_repo_policy_text(DOCS_POLICY_YML)
        self.assertEqual(policy_parity.parse_repo_policy_projection(policy_spec.export_cloud_gate_projection(spec)), parsed_text)
        self.assertEqual(policy_parity.parse_repo_policy_projection(policy_parity.export_repo_policy_projection(DOCS_POLICY_YML)), parsed_text)
        rendered = policy_spec.render_policy_yml("team", docs_only_severities=["P0", "P1"])
        self.assertLessEqual(len(rendered.splitlines()), 18)
        self.assertEqual(policy_spec.load_policy_spec_text(rendered).docs_only_severities, ("P0", "P1"))

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / policy_spec.POLICY_SPEC_PATH
            p.parent.mkdir(parents=True)
            p.write_text(DOCS_POLICY_YML, encoding="utf-8")
            (rc_p, out_p, err_p), (rc_s, out_s, err_s), (rc_j, out_j, err_j) = (_run_policy(["show", "--repo-root", tmp, *extra]) for extra in (["--cloud-projection"], [], ["--json"]))
            proj_cli = json.loads(out_p)
            self.assertEqual((rc_p, err_p, rc_s, err_s, rc_j, err_j, proj_cli["docs_only_severities"], policy_parity.parse_repo_policy_projection(proj_cli).docs_only_severities, json.loads(out_j)["severities"]["docs_only_blocking"]), (0, "", 0, "", 0, "", ["P0", "P1"], ("P0", "P1"), ["P0", "P1"]))
            self.assertIn("docs_only=P0, P1", out_s)
            self.assertLessEqual(len(out_s.splitlines()), 15)

    def test_fail_closed_validation_rejects_weakening_and_invalid_values(self) -> None:
        for raw, pat in (
            ({"version": 2, "preset": "team", "blocking": {"docs_only_severities": []}}, "must not be empty"),
            ({"version": 2, "preset": "team", "blocking": {"docs_only_severities": ["P0"]}}, "always include P0 and P1"),
            ({"version": 2, "preset": "team", "blocking": {"docs_only_severities": ["P1"]}}, "always include P0 and P1"),
            ({"version": 2, "preset": "team", "blocking": {"docs_only_severities": ["P0", "P2"]}}, "always include P0 and P1"),
            ({"version": 2, "preset": "team", "blocking": {"docs_only_severities": ["P0", "P1", "P3"]}}, "invalid severity"),
            ({"version": 2, "preset": "team", "blocking": {"docs_only_severities": "P0,P1"}}, "must be a list"),
            ({"version": 2, "preset": "team", "blocking": {"docs_only_severities": True}}, "must be a list"),
            ({"version": 2, "preset": "solo", "blocking": {"docs_only_severities": ["P0", "P1", "P2"]}}, "subset of blocking.severities"),
            ({"version": 2, "preset": "team", "gate_publisher": "github_actions", "blocking": {"docs_only_severities": ["P0", "P1"]}}, "requires gate_publisher: cloud_app"),
        ):
            with self.subTest(raw=raw), self.assertRaisesRegex(policy_spec.PolicySpecError, pat):
                policy_spec.parse_policy_spec(raw)
        for bad_proj in ({"docs_only_severities": []}, {"docs_only_severities": ["P0"]}, {"docs_only_severities": ["P0", "P1", "P3"]}, {"docs_only_severities": "P0,P1"}, {"blocker_severities": ["P0", "P1"], "docs_only_severities": ["P0", "P1", "P2"]}, {"gate_publisher": "actions", "docs_only_severities": ["P0", "P1"]}):
            with self.subTest(bad_proj=bad_proj):
                self.assertEqual(policy_parity.parse_repo_policy_projection(bad_proj).policy_error, "repo_policy_invalid")
        self.assertEqual(policy_parity.parse_repo_policy_text("version: 1\naudit:\n  docs_only_severities: [P0, P1]\ngate:\n  publisher: actions\n").policy_error, "repo_policy_invalid")
        with self.assertRaisesRegex(policy_spec.PolicySpecError, "always include P0 and P1"):
            policy_spec.PolicySpec(2, "team", ("P0", "P1", "P2"), 6, ("codex", "claude"), "cloud_app", cm_config.DEFAULT_PROTECTED_PATHS, 180000, 600, docs_only_severities=("P0",))
        self.assertTrue(cm_config.validate_config({"version": 1, "audit": {"docs_only_severities": ["P0"]}}))
        self.assertTrue(cm_config.validate_config({"version": 1, "gate": {"publisher": "actions"}, "audit": {"docs_only_severities": ["P0", "P1"]}}))
        with self.assertRaises(ValueError):
            policy_profiles.build_control_knobs_view({"audit": {"policy_profile": "solo", "docs_only_severities": ["P0", "P1", "P2"]}})
        with self.assertRaisesRegex(ValueError, "requires gate.publisher: cloud_app"):
            policy_profiles.build_control_knobs_view({"gate": {"publisher": "actions"}, "audit": {"docs_only_severities": ["P0", "P1"]}})

    def test_docs_only_path_classifier_matches_strict_fail_closed_contract(self) -> None:
        for ok in ("README.md", "CHANGELOG.md", "LICENSE", "NOTICE", "docs/guide.md", "docs/a/b/spec.md", "docs/docs-manifest.yml"):
            self.assertTrue(policy_parity.is_docs_only_path(ok), ok)
        for bad in ("", " ", " README.md", ".md", ".hidden.md", "docs/.md", "docs/.hidden.md", "docs/.sub/a.md", "docs/guide.MD", "docs/script.py", "docs/sub/docs-manifest.yml", "docs/CODEOWNERS", "CODEOWNERS", ".github/README.md", ".github/workflows/ci.yml", ".code-mower/policy.yml", "src/README.md", "docs/../README.md", "docs\\guide.md", "docs/guide.md\n", "LICENSE.txt"):
            self.assertFalse(policy_parity.is_docs_only_path(bad), repr(bad))
        self.assertFalse(policy_parity.is_docs_only_path(None))  # type: ignore[arg-type]
        self.assertEqual((policy_parity.is_strictly_docs_only_pr(None), policy_parity.is_strictly_docs_only_pr(()), policy_parity.is_strictly_docs_only_pr(("docs/security/runbook.md",), protected_paths=("docs/security/",)), policy_parity.is_strictly_docs_only_pr(("README.md",), protected_paths=("README.md",)), policy_parity.is_strictly_docs_only_pr(("README.md", "LICENSE", "docs/guide.md", "docs/docs-manifest.yml"), protected_paths=("docs/security/",))), (False, False, False, False, True))

    def test_cloud_gate_check_run_and_publication_docs_only_evaluation(self) -> None:
        docs_pol, default_pol = policy_parity.parse_repo_policy_text(DOCS_POLICY_YML), policy_parity.parse_repo_policy_text("version: 2\npreset: team\n")
        p2_only = [{"finding_id": FID_A, "severity": "P2", "file": "docs/guide.md", "line": 12, "title": "Clarify wording"}]
        p1_and_p2 = [{"finding_id": FID_B, "severity": "P1", "file": "docs/guide.md", "line": 4, "title": "Broken command"}, p2_only[0]]
        cr_p2, cr_p1, cr_p0, cr_p3 = _mk_cr(findings=p2_only), _mk_cr(findings=p1_and_p2), _mk_cr(findings=[{"finding_id": FID_B, "severity": "P0", "file": "docs/guide.md", "line": 1, "title": "Secret leaked"}]), _mk_cr(findings=[{"finding_id": "F1", "severity": "P3", "file": "docs/guide.md", "line": 8, "title": "Malformed P3-only block"}])
        cr_trunc, cr_no_text = _mk_cr(findings=p2_only, trunc=True), {**cr_p2, "output": {**cr_p2["output"], "text": ""}}
        ev = lambda s, **kw: default_metadata_gate_evaluator(s, trusted_audit_app_slugs=("code-mower-app",), trusted_audit_creators=("trusted-auditor[bot]",), **kw)  # noqa: E731

        self.assertEqual(ev(_mk_snap(files=(_doc_file("README.md"), _doc_file("docs/guide.md", "added"), _doc_file("docs/docs-manifest.yml"), _doc_file("LICENSE"), _doc_file("NOTICE")), policy=docs_pol, runs=(_mk_cr(findings=[*p2_only, {"finding_id": "F2", "severity": "P3", "file": "docs/guide.md", "line": 20, "title": "Advisory nit"}]),))).state, "success")
        self.assertEqual(ev(_mk_snap(policy=default_pol, runs=(cr_p2,))).reasons, ("audit_blocked",))
        self.assertEqual((ev(_mk_snap(policy=docs_pol, runs=(cr_p1,))).reasons, ev(_mk_snap(policy=docs_pol, runs=(cr_p0,))).reasons), (("audit_blocked",), ("audit_blocked",)))
        waive_p1 = _dec(910, "triage-bot", {"id": "D-P1", "scope": "finding", "finding_id": FID_B, "by": "owner", "head_sha": HEAD})
        self.assertEqual(ev(_mk_snap(policy=docs_pol, runs=(cr_p1,), comments=(waive_p1,))).state, "success")
        for label, snap in (
            ("mixed_code", _mk_snap(files=(_doc_file("docs/guide.md"), _doc_file("src/app.py")), policy=docs_pol, runs=(cr_p2,))),
            ("protected_doc", _mk_snap(files=(_doc_file("docs/security/runbook.md"),), policy=docs_pol, runs=(cr_p2,))),
            ("removed_doc", _mk_snap(files=(_doc_file("docs/guide.md", "removed"),), policy=docs_pol, runs=(cr_p2,))),
            ("mode_only_doc", _mk_snap(files=(_doc_file("docs/guide.md", additions=0, deletions=0),), policy=docs_pol, runs=(cr_p2,))),
            ("missing_line_counts_doc", _mk_snap(files=({"filename": "docs/guide.md", "status": "modified", "old_mode": "100644", "new_mode": "100644"},), policy=docs_pol, runs=(cr_p2,))),
            ("missing_mode_doc", _mk_snap(files=({"filename": "docs/guide.md", "status": "modified", "additions": 2, "deletions": 1},), policy=docs_pol, runs=(cr_p2,))),
            ("modified_missing_old_mode", _mk_snap(files=({"filename": "docs/guide.md", "status": "modified", "additions": 2, "deletions": 1, "mode": "100644"},), policy=docs_pol, runs=(cr_p2,))),
            ("mode_transition_doc", _mk_snap(files=(_doc_file("docs/guide.md", old_mode="100755"),), policy=docs_pol, runs=(cr_p2,))),
            ("inconsistent_changes_count", _mk_snap(files=(_doc_file("docs/guide.md", changes=99),), policy=docs_pol, runs=(cr_p2,))),
            ("symlink_mode_doc", _mk_snap(files=(_doc_file("docs/guide.md", "added", mode="120000"),), policy=docs_pol, runs=(cr_p2,))),
            ("exec_mode_doc", _mk_snap(files=(_doc_file("docs/guide.md", "added", mode=None, new_mode="100755"),), policy=docs_pol, runs=(cr_p2,))),
            ("renamed_doc", _mk_snap(files=({"filename": "docs/new.md", "status": "renamed", "previous_filename": "docs/old.md"},), policy=docs_pol, runs=(cr_p2,))),
            ("copied_doc", _mk_snap(files=({"filename": "docs/copy.md", "status": "copied", "previous_filename": "docs/orig.md"},), policy=docs_pol, runs=(cr_p2,))),
            ("missing_status", _mk_snap(files=({"filename": "docs/guide.md"},), policy=docs_pol, runs=(cr_p2,))),
            ("bare_string_no_status", _mk_snap(files=("docs/guide.md",), policy=docs_pol, runs=(cr_p2,))),
            ("rename_code_to_doc", _mk_snap(files=({"filename": "docs/guide.md", "status": "renamed", "previous_filename": "src/app.py"},), policy=docs_pol, runs=(cr_p2,))),
            ("empty_files", _mk_snap(files=(), policy=docs_pol, runs=(cr_p2,))),
            ("duplicate_files", _mk_snap(files=(_doc_file("docs/guide.md"), _doc_file("docs/guide.md")), policy=docs_pol, runs=(cr_p2,))),
            ("case_duplicate_files", _mk_snap(files=(_doc_file("docs/guide.md"), _doc_file("docs/Guide.md")), policy=docs_pol, runs=(cr_p2,))),
            ("missing_files", _mk_snap(files=None, policy=docs_pol, runs=(cr_p2,))),
            ("incomplete_files", _mk_snap(incomplete=True, policy=docs_pol, runs=(cr_p2,))),
            ("count_mismatch", _mk_snap(files_count=2, policy=docs_pol, runs=(cr_p2,))),
            ("pr_files_mismatch", _mk_snap(pr_files=2, policy=docs_pol, runs=(cr_p2,))),
            ("non_default_base", _mk_snap(base_ref="release/3.1", policy=docs_pol, runs=(cr_p2,))),
            ("missing_check_run_head_sha", _mk_snap(policy=docs_pol, runs=({k: v for k, v in cr_p2.items() if k != "head_sha"},))),
            ("empty_check_run_head_sha", _mk_snap(policy=docs_pol, runs=({**cr_p2, "head_sha": ""},))),
            ("waived_mixed_missing_head_sha", _mk_snap(policy=docs_pol, runs=({k: v for k, v in cr_p1.items() if k != "head_sha"},), comments=(waive_p1,))),
            ("waived_mixed_empty_head_sha", _mk_snap(policy=docs_pol, runs=({**cr_p1, "head_sha": ""},), comments=(waive_p1,))),
            ("truncated_findings", _mk_snap(policy=docs_pol, runs=(cr_trunc,))),
            ("missing_findings_table", _mk_snap(policy=docs_pol, runs=(cr_no_text,))),
            ("malformed_p3_only", _mk_snap(policy=docs_pol, runs=(cr_p3,))),
            ("p3_mixed_check_run", _mk_snap(policy=docs_pol, runs=(_mk_cr(findings=[*p2_only, {"finding_id": "codex:" + "9" * 20, "severity": "P3", "file": "docs/guide.md", "line": 3, "title": "Possible delta P3 blocker"}]),))),
            ("waived_p1_with_p3_check_run", _mk_snap(policy=docs_pol, runs=(_mk_cr(findings=[*p1_and_p2, {"finding_id": "codex:" + "9" * 20, "severity": "P3", "file": "docs/guide.md", "line": 3, "title": "Possible delta P3 blocker"}]),), comments=(waive_p1,))),
            ("waived_p1_with_display_id_p2", _mk_snap(policy=docs_pol, runs=(_mk_cr(findings=[p1_and_p2[0], {"finding_id": "F2", "severity": "P2", "file": "docs/guide.md", "line": 12, "title": "Non-stable P2"}]),), comments=(waive_p1,))),
            ("stale_before_base_change", _mk_snap(policy=docs_pol, runs=(cr_p2,), latest_base_change_at="2026-12-14T00:06:00Z")),
            ("failing_commit_status", _mk_snap(policy=docs_pol, runs=(cr_p2,), statuses=({"context": "code-mower/audit/codex", "state": "failure", "creator": {"login": "trusted-auditor[bot]"}},))),
            ("direct_bogus_policy", _mk_snap(policy=policy_parity.RepoPolicy(docs_only_severities=("P0",), gate_publisher="cloud_app"), runs=(cr_p2,))),
            ("pinned_actions_policy", _mk_snap(policy=policy_parity.RepoPolicy(docs_only_severities=("P0", "P1"), gate_publisher="actions"), runs=(cr_p2,))),
        ):
            with self.subTest(case=label):
                self.assertEqual(ev(snap).reasons, ("audit_blocked",))
        self.assertEqual(ev(_mk_snap(policy=docs_pol, runs=(cr_p2,)), protected_path_prefixes=("docs/guide.md",)).reasons, ("audit_blocked",))

        fid_p3 = "codex:" + "9" * 20
        pub_p2_c, pub_p2_r, _ = _make_pub_comment(repo_id=101, repo="acme/widget", pr_number=10, head_sha=HEAD, lane="codex", verdict="BLOCKED", run_id=601, comment_id=961, created_at=1_797_206_640, findings=p2_only, delta_envelope={"schema_version": "code_mower.deltaEnvelope.v1", "lane": "codex", "head_sha": HEAD, "base_sha": "e" * 40, "verdict": "BLOCKED", "policy_digest": "a" * 64, "blocker_severities": ["P0", "P1", "P2"], "finding_ids": [FID_A], "findings_complete": True, "created_at": "2026-12-14T00:00:00Z"})
        pub_p3id_c, pub_p3id_r, _ = _make_pub_comment(repo_id=101, repo="acme/widget", pr_number=10, head_sha=HEAD, lane="codex", verdict="BLOCKED", run_id=603, comment_id=963, created_at=1_797_206_640, findings=[*p2_only, {"finding_id": fid_p3, "severity": "P3", "file": "docs/guide.md", "line": 2, "title": "Explicit delta P3 blocker"}], delta_envelope={"schema_version": "code_mower.deltaEnvelope.v1", "lane": "codex", "head_sha": HEAD, "base_sha": "e" * 40, "verdict": "BLOCKED", "policy_digest": "a" * 64, "blocker_severities": ["P0", "P1", "P2"], "finding_ids": [FID_A, fid_p3], "findings_complete": True, "created_at": "2026-12-14T00:00:00Z"})
        pub_p1d_c, pub_p1d_r, _ = _make_pub_comment(repo_id=101, repo="acme/widget", pr_number=10, head_sha=HEAD, lane="codex", verdict="BLOCKED", run_id=602, comment_id=962, created_at=1_797_206_640, findings=p1_and_p2, delta_envelope={"schema_version": "code_mower.deltaEnvelope.v1", "lane": "codex", "head_sha": HEAD, "base_sha": "e" * 40, "verdict": "BLOCKED", "policy_digest": "a" * 64, "blocker_severities": ["P0", "P1", "P2"], "finding_ids": [FID_B, FID_A], "findings_complete": True, "created_at": "2026-12-14T00:00:00Z"})
        pub_p3noenv_c, pub_p3noenv_r, _ = _make_pub_comment(repo_id=101, repo="acme/widget", pr_number=10, head_sha=HEAD, lane="codex", verdict="BLOCKED", run_id=604, comment_id=964, created_at=1_797_206_640, findings=[*p2_only, {"finding_id": fid_p3, "severity": "P3", "file": "docs/guide.md", "line": 2, "title": "Ambiguous stable-ID P3"}])
        pub_p2desig_c, pub_p2desig_r, _ = _make_pub_comment(repo_id=101, repo="acme/widget", pr_number=10, head_sha=HEAD, lane="codex", verdict="BLOCKED", run_id=605, comment_id=965, created_at=1_797_206_640, findings=p2_only, delta_envelope={"schema_version": "code_mower.deltaEnvelope.v1", "lane": "codex", "head_sha": HEAD, "base_sha": "e" * 40, "verdict": "BLOCKED", "policy_digest": "a" * 64, "blocker_severities": ["P0", "P1"], "finding_ids": [FID_A], "findings_complete": True, "created_at": "2026-12-14T00:00:00Z"})
        waive_p3 = _dec(911, "triage-bot", {"id": "D-P3", "scope": "finding", "finding_id": fid_p3, "by": "owner", "head_sha": HEAD})
        self.assertEqual((ev(_mk_snap(policy=docs_pol, comments=(pub_p2_c,), pub_runs={601: pub_p2_r})).state, ev(_mk_snap(files=(_doc_file("docs/guide.md"), _doc_file("src/app.py")), policy=docs_pol, comments=(pub_p2_c,), pub_runs={601: pub_p2_r})).reasons, ev(_mk_snap(policy=docs_pol, comments=(pub_p1d_c,), pub_runs={602: pub_p1d_r})).reasons, ev(_mk_snap(policy=docs_pol, comments=(pub_p1d_c, waive_p1), pub_runs={602: pub_p1d_r})).state, ev(_mk_snap(policy=docs_pol, comments=(pub_p3id_c,), pub_runs={603: pub_p3id_r})).reasons, ev(_mk_snap(policy=docs_pol, comments=(pub_p3id_c, waive_p3), pub_runs={603: pub_p3id_r})).state, ev(_mk_snap(policy=docs_pol, comments=(pub_p3noenv_c,), pub_runs={604: pub_p3noenv_r})).reasons, ev(_mk_snap(policy=docs_pol, comments=(pub_p2desig_c,), pub_runs={605: pub_p2desig_r})).reasons), ("success", ("audit_blocked",), ("audit_blocked",), "success", ("audit_blocked",), "success", ("audit_blocked",), ("audit_blocked",)))

        # 7. Private repo Reconciler fetches timeline for docs-only blocked checks so base_ref_changed blocks stale pre-change audits, and rejects inconsistent `changes` counts.
        srv = _PolicyFakeServer(profile_name="active", allow_actions_read=False)
        srv.set_pr("acme/widget", 10, head_sha=HEAD, labels=("builder:antigravity", "needs-codex-audit", "codex-audit-blocked"), repo_private=True)
        srv.files[("acme/widget", 10)] = [{"filename": "docs/guide.md", "status": "modified", "additions": 2, "deletions": 1, "changes": 3, "old_mode": "100644", "new_mode": "100644"}]
        srv.set_checks("acme/widget", HEAD, [CI_OK, cr_p2])
        srv.timelines[("acme/widget", 10)] = [{"event": "base_ref_changed", "created_at": "2026-12-14T00:06:00Z"}]
        cli = GitHubAppClient(InstallationTokenProvider(_make_config(profile_name="active", repos=("acme/widget",), allow_actions_read=False, app_slug="code-mower-app"), transport=srv.auth_transport, signer=_dummy_signer, clock=srv.clock), transport=srv.api_transport, clock=srv.clock, sleep=srv.clock.sleep)
        rec = Reconciler(cli, clock=srv.clock, trusted_audit_app_slugs=("code-mower-app",), repo_policies={"acme/widget": docs_pol})
        v_stale = rec.reconcile_pr("acme/widget", 10).verdict
        srv.set_checks("acme/widget", HEAD, [CI_OK, _mk_cr(findings=p2_only, ts="2026-12-14T00:07:00Z")])
        v_fresh = rec.reconcile_pr("acme/widget", 10).verdict
        srv.files[("acme/widget", 10)] = [{"filename": "docs/guide.md", "status": "modified", "additions": 2, "deletions": 1, "changes": 99, "old_mode": "100644", "new_mode": "100644"}]
        v_bad_chg = rec.reconcile_pr("acme/widget", 10).verdict
        self.assertEqual((v_stale.reasons, v_fresh.state, v_bad_chg.reasons), (("audit_blocked",), "success", ("audit_blocked",)))


if __name__ == "__main__":
    unittest.main()
