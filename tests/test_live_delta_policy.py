"""Focused tests for live delta re-auditing activation and path-aware policy profiles (#1210)."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from code_mower import audit_publication, claude_audit_pr, codex_audit_pr, delta_audit, policy_profiles
from lineage_consumer_fixtures import complete_pr, pinned_repo

SHA = "a" * 40


def _verdict_payload(schema: str, *, verdict: str, severity: str, file_path: str = "docs/readme.md") -> dict:
    return {
        "schema": schema, "verdict": verdict,
        "summary": "Reviewed pull request diff and recorded structured findings.",
        "findings": [{"severity": severity, "title": f"Sample {severity} finding", "file": file_path,
                      "line": 12 if severity != "P3" else 0,
                      "detail": "Concrete actionable detail explaining the regression and expected behavior."}],
    }


class LiveDeltaPolicyTests(unittest.TestCase):
    def test_path_aware_policy_lattice_critical_defaults_and_fail_closed(self) -> None:
        rules = {**policy_profiles.DEFAULT_CRITICAL_REGULATED_PATH_PROFILES, "docs/": "solo"}
        for paths, default_prof, expected in (
            (["docs/readme.md", "docs/guide/intro.md"], "team", ("solo", False)),
            (["docs/readme.md", "src/app.py"], "team", ("team", False)),
            (["docs/readme.md", "src/code_mower/builder_lineage.py"], "solo", ("regulated", False)),
            ([".github/workflows/code-mower-gate.yml"], "solo", ("regulated", False)),
            (["SRC/CODE_MOWER/BUILDER_LINEAGE_PRODUCER.PY"], "solo", ("regulated", False)),
            (["src/code_mower/operator_store.py"], "solo", ("regulated", False)),
            (["src/code_mower/policy_profiles.py"], "solo", ("regulated", False)),
            (["migrations/001_init.sql"], "solo", ("regulated", False)),
            (["db/migrations/002_idx.sql"], "solo", ("regulated", False)),
            (["auth/jwt.py"], "solo", ("regulated", False)),
            (["src/auth/middleware.py"], "solo", ("regulated", False)),
            (["docs/security/keys.md"], "solo", ("regulated", False)),
        ):
            res = policy_profiles.resolve_effective_profile_for_paths(paths, default_profile=default_prof, path_profiles=rules)
            self.assertEqual((res.profile.name, res.failed_closed), expected, msg=repr(paths))

        for bad_paths in ([], None, [""], ["docs/readme.md", "../escape.py"], ["docs\\win.md"], ["/abs/file.py"], ["bad\x00.py"]):
            res = policy_profiles.resolve_effective_profile_for_paths(bad_paths, default_profile="solo", path_profiles=rules)
            self.assertEqual((res.profile.name, res.failed_closed), ("regulated", True), msg=repr(bad_paths))
        self.assertEqual(policy_profiles.resolve_effective_profile_for_paths([], default_profile="team").profile.name, "team")

        for bad_prof in ("enterprise", "", "   ", 123, None):
            with self.assertRaises(ValueError):
                policy_profiles.resolve_effective_profile_for_paths(["docs/a.md"], default_profile=bad_prof)  # type: ignore[arg-type]
            with self.assertRaises(ValueError):
                policy_profiles.resolve_effective_profile_for_paths(["docs/a.md"], path_profiles={"docs/": bad_prof})  # type: ignore[arg-type]
        for bad_pat in ("", "  ", " docs/", "../escape", "a/../b", "docs\\a.md", "/etc/passwd", "a//b", "a\x00b", "docs/*"):
            with self.assertRaises(ValueError, msg=repr(bad_pat)):
                policy_profiles.resolve_effective_profile_for_paths(["docs/a.md"], path_profiles={bad_pat: "solo"})

        self.assertEqual(
            policy_profiles.parse_path_profile_rules("docs/=SOLO, src/code_mower/builder_lineage=regulated"),
            {"docs/": "solo", "src/code_mower/builder_lineage": "regulated"},
        )
        self.assertEqual(policy_profiles.parse_path_profile_rules('{"docs/": "solo", "auth/": "regulated"}'), {"docs/": "solo", "auth/": "regulated"})
        for bad_spec in ("", "docs/", "docs/=solo,DOCS/=regulated", '{"docs/": "solo", "docs/": "regulated"}', "[]"):
            with self.assertRaises(ValueError, msg=repr(bad_spec)):
                policy_profiles.parse_path_profile_rules(bad_spec)

    def test_delta_context_env_and_cli_override_both_runners(self) -> None:
        for mod in (claude_audit_pr, codex_audit_pr):
            with mock.patch.dict(os.environ, {}, clear=False) as env:
                env.pop("CODE_MOWER_DELTA_CONTEXT", None)
                env.pop("CODE_MOWER_DELTA_AUDIT_CONTEXT", None)
                self.assertFalse(mod._parse_args(["--repo", "o/r", "--pr", "1"]).delta_context)
                self.assertTrue(mod._parse_args(["--repo", "o/r", "--pr", "1", "--delta-context"]).delta_context)
            with mock.patch.dict(os.environ, {"CODE_MOWER_DELTA_CONTEXT": "1"}, clear=False) as env:
                env.pop("CODE_MOWER_DELTA_AUDIT_CONTEXT", None)
                self.assertTrue(mod._parse_args(["--repo", "o/r", "--pr", "1"]).delta_context)
                self.assertFalse(mod._parse_args(["--repo", "o/r", "--pr", "1", "--no-delta-context"]).delta_context)
            with mock.patch.dict(os.environ, {"CODE_MOWER_DELTA_CONTEXT": "0", "CODE_MOWER_DELTA_AUDIT_CONTEXT": "1"}, clear=False):
                self.assertFalse(mod._parse_args(["--repo", "o/r", "--pr", "1"]).delta_context)
                self.assertTrue(mod._parse_args(["--repo", "o/r", "--pr", "1", "--delta-context"]).delta_context)

    def test_policy_profile_verdict_evaluation_and_comment_markers(self) -> None:
        for mod, schema, parse_fn in (
            (claude_audit_pr, claude_audit_pr.CLAUDE_AUDIT_SCHEMA_ID, claude_audit_pr.parse_structured_claude_verdict),
            (codex_audit_pr, codex_audit_pr.CODEX_AUDIT_SCHEMA_ID, codex_audit_pr.parse_structured_codex_verdict),
        ):
            legacy = parse_fn(_verdict_payload(schema, verdict="blocked", severity="P2"))
            self.assertEqual((legacy.verdict, legacy.blocker_count, legacy.policy_profile), ("BLOCKED", 1, None))
            self.assertIn("blocker policy: any P0/P1/P2", mod.format_comment(legacy, SHA))
            for strict_prof in ("regulated", "team"):
                strict_v = parse_fn(_verdict_payload(schema, verdict="blocked", severity="P2"), policy_profile=strict_prof)
                self.assertEqual((strict_v.verdict, strict_v.blocker_count), ("BLOCKED", 1))
            solo_p2 = parse_fn(_verdict_payload(schema, verdict="blocked", severity="P2"), policy_profile="solo")
            self.assertEqual((solo_p2.verdict, solo_p2.blocker_count, solo_p2.policy_profile), ("PASS", 0, "solo"))
            comment = mod.format_comment(solo_p2, SHA)
            self.assertIn("(policy profile: solo \u2014 P0/P1 block; P2/P3 advisory)", comment)
            self.assertIn("CODE_MOWER_AUDIT_FINDINGS:", comment)
            self.assertIsNotNone(audit_publication.FINDING_COUNTS_HEADER_RE.search(comment))
            self.assertIn(mod.DONE_TRAILER, comment)
            for sev in ("P0", "P1"):
                v_block = parse_fn(_verdict_payload(schema, verdict="pass", severity=sev), policy_profile="solo")
                self.assertEqual((v_block.verdict, v_block.blocker_count), ("BLOCKED", 1))
            self.assertEqual(parse_fn(_verdict_payload(schema, verdict="blocked", severity="P3"), policy_profile="solo").verdict, "UNKNOWN")
            # Round-trip delta history preserves PASS for solo P2-only comments and fails closed on P1/BLOCKED.
            lane = "claude" if mod is claude_audit_pr else "codex"
            prior_pass = delta_audit.extract_prior_findings_from_comments(
                [{"user": {"login": f"{lane}-audit-bot[bot]"}, "body": comment}], lane=lane, current_head_sha="b" * 40
            )
            self.assertEqual((prior_pass.prev_head_sha, prior_pass.prior_verdict, len(prior_pass.findings), prior_pass.findings[0].severity), (SHA, "PASS", 1, "P2"))
            prior_blocked = delta_audit.extract_prior_findings_from_comments(
                [{"user": {"login": f"{lane}-audit-bot[bot]"}, "body": mod.format_comment(legacy, SHA)}], lane=lane, current_head_sha="b" * 40
            )
            self.assertEqual(prior_blocked.prior_verdict, "BLOCKED")
            tampered_p1 = mod.format_comment(parse_fn(_verdict_payload(schema, verdict="blocked", severity="P1"), policy_profile="solo"), SHA).replace(mod.BLOCKED_TRAILER, mod.DONE_TRAILER)
            self.assertEqual(
                delta_audit.extract_prior_findings_from_comments([{"user": {"login": f"{lane}-audit-bot[bot]"}, "body": tampered_p1}], lane=lane, current_head_sha="b" * 40).prior_verdict,
                "BLOCKED",
            )
            # Legacy and team P2 comments stay BLOCKED even with a stray PASS trailer.
            team_v = parse_fn(_verdict_payload(schema, verdict="blocked", severity="P2"), policy_profile="team")
            for non_solo_body in (
                mod.format_comment(legacy, SHA).replace(mod.BLOCKED_TRAILER, mod.DONE_TRAILER),
                mod.format_comment(team_v, SHA).replace(mod.BLOCKED_TRAILER, mod.DONE_TRAILER),
            ):
                self.assertEqual(
                    delta_audit.extract_prior_findings_from_comments([{"user": {"login": f"{lane}-audit-bot[bot]"}, "body": non_solo_body}], lane=lane, current_head_sha="b" * 40).prior_verdict,
                    "BLOCKED",
                )
            with mock.patch.dict(os.environ, {"CODE_MOWER_POLICY_PROFILE": "solo", "CODE_MOWER_PATH_PROFILE_RULES": "docs/=solo"}, clear=False):
                args = mod._parse_args(["--repo", "o/r", "--pr", "1"])
                self.assertEqual((args.policy_profile, args.path_profile_rules), ("solo", "docs/=solo"))
            custom_prof = policy_profiles.PolicyProfile(name="custom", blocking_severities=("P0",), advisory_severities=("P1", "P2", "P3"), default_fail_on="P0", require_independent_peers=1)
            mismatched_solo = policy_profiles.PolicyProfile(name="solo", blocking_severities=("P0",), advisory_severities=("P1", "P2", "P3"), default_fail_on="P0", require_independent_peers=1)
            for bad_obj in ("invalid", custom_prof, mismatched_solo):
                with self.assertRaises(ValueError):
                    parse_fn(_verdict_payload(schema, verdict="pass", severity="P3"), policy_profile=bad_obj)
            for bad_prof_obj in (custom_prof, mismatched_solo):
                with self.assertRaises(ValueError):
                    policy_profiles.apply_policy_profile_to_verdict(legacy, bad_prof_obj)
                with self.assertRaises(ValueError):
                    policy_profiles.format_policy_profile_summary(bad_prof_obj)

    def test_live_audit_pr_applies_path_aware_profile_for_claude_and_codex(self) -> None:
        rules = {"docs/": "solo", "src/code_mower/builder_lineage": "regulated"}
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            base_sha = pinned_repo(repo)
            pr_meta = complete_pr(number=7, head=base_sha, base_sha=base_sha)
            for changed_files, expected in ((("docs/readme.md",), ("PASS", "solo")), (("docs/readme.md", "src/code_mower/builder_lineage.py"), ("BLOCKED", "regulated"))):
                p2 = claude_audit_pr.parse_structured_claude_verdict(_verdict_payload(claude_audit_pr.CLAUDE_AUDIT_SCHEMA_ID, verdict="blocked", severity="P2"))
                diff_ctx = claude_audit_pr.DiffContext("1 file", "+hi\n", changed_files, False, 1000, 1000, 4, 4, fetched_base_ref=base_sha)
                cfg = claude_audit_pr.ClaudeAuditConfig("tok", {"owner/repo": repo}, dry_run=True, include_plan_context=False, include_decision_context=False, policy_profile="team", path_profile_rules=rules)
                with (
                    mock.patch.object(claude_audit_pr, "fetch_pull_request", return_value=pr_meta),
                    mock.patch.object(claude_audit_pr, "fetch_issue_comments", return_value=[]),
                    mock.patch.object(claude_audit_pr, "_build_diff_context", return_value=diff_ctx),
                    mock.patch.object(claude_audit_pr, "run_claude_audit", return_value=(p2, "{}", "")),
                ):
                    res = claude_audit_pr.audit_pr(cfg, "owner/repo", 7)
                self.assertEqual((res.verdict, res.parsed.policy_profile if res.parsed else None), expected)

            for review_ctx, expected in (
                (codex_audit_pr.ReviewContextDiagnostics(base_sha, base_sha, 1, 10, changed_files=("docs/readme.md",)), ("PASS", "solo")),
                (None, ("BLOCKED", "regulated")),
            ):
                p2 = codex_audit_pr.parse_structured_codex_verdict(_verdict_payload(codex_audit_pr.CODEX_AUDIT_SCHEMA_ID, verdict="blocked", severity="P2"))
                cfg = codex_audit_pr.AuditConfig("tok", {"owner/repo": repo}, dry_run=True, disable_venv=True, include_plan_context=False, include_decision_context=False, policy_profile="solo", path_profile_rules=rules)
                with (
                    mock.patch.object(codex_audit_pr, "fetch_pull_request", return_value=pr_meta),
                    mock.patch.object(codex_audit_pr, "fetch_issue_comments", return_value=[]),
                    mock.patch.object(codex_audit_pr, "preflight_codex_cli", return_value="codex-test"),
                    mock.patch.object(codex_audit_pr, "_fetch_pr_head"),
                    mock.patch.object(codex_audit_pr, "_fetch_base_ref", return_value=base_sha),
                    mock.patch.object(codex_audit_pr, "_build_review_context_diagnostics", return_value=review_ctx, side_effect=OSError("git diff failed") if review_ctx is None else None),
                    mock.patch.object(codex_audit_pr, "_create_temp_worktree", return_value=repo),
                    mock.patch.object(codex_audit_pr, "_remove_worktree"),
                    mock.patch.object(codex_audit_pr, "run_codex_review", return_value=("review prose", "")),
                    mock.patch.object(codex_audit_pr, "run_codex_verdict_structuring", return_value=(p2, "{}", "")),
                ):
                    res = codex_audit_pr.audit_pr(cfg, "owner/repo", 7)
                self.assertEqual((res.verdict, res.parsed.policy_profile if res.parsed else None), expected)

    def test_renames_include_both_paths_for_policy_resolution_in_both_runners(self) -> None:
        rules = {"docs/": "solo", "auth/": "regulated"}
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            def _git(*args: str) -> str:
                return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()
            _git("init", "-q", "-b", "main")
            _git("config", "user.name", "Test")
            _git("config", "user.email", "test@example.invalid")
            _git("config", "diff.renames", "true")
            (repo / "auth").mkdir()
            (repo / "auth" / "jwt.py").write_text("TOKEN_TTL = 60\n", encoding="utf-8")
            _git("add", "auth/jwt.py")
            _git("commit", "-q", "-m", "base")
            base_sha = _git("rev-parse", "HEAD")
            (repo / "docs").mkdir()
            _git("mv", "auth/jwt.py", "docs/jwt.md")
            _git("commit", "-q", "-m", "move auth to docs")
            head_sha = _git("rev-parse", "HEAD")

            with (
                mock.patch.object(claude_audit_pr, "_fetch_base_sha_for_diff", return_value=base_sha),
                mock.patch.object(claude_audit_pr, "_fetch_pr_head_sha_for_diff", return_value=head_sha),
            ):
                claude_diff = claude_audit_pr._build_diff_context(repo, 9, base_sha, 10_000, head_sha)
            codex_diag = codex_audit_pr._build_review_context_diagnostics(repo, base_ref=base_sha, head_sha=head_sha)

            for changed in (claude_diff.changed_files, codex_diag.changed_files):
                self.assertEqual(set(changed), {"auth/jwt.py", "docs/jwt.md"})
                resolved = policy_profiles.resolve_live_audit_profile("team", rules, changed)
                self.assertIsNotNone(resolved)
                assert resolved is not None
                self.assertEqual(resolved.profile.name, "regulated")

            # NUL-delimited parsing preserves filenames with Unicode line separators and fails closed on embedded newlines.
            ls_name = "docs/guide\u2028note.md"
            (repo / ls_name).write_text("hi\n", encoding="utf-8")
            _git("add", ls_name)
            _git("commit", "-q", "-m", "add unicode line separator file")
            ls_sha = _git("rev-parse", "HEAD")
            with (
                mock.patch.object(claude_audit_pr, "_fetch_base_sha_for_diff", return_value=head_sha),
                mock.patch.object(claude_audit_pr, "_fetch_pr_head_sha_for_diff", return_value=ls_sha),
            ):
                cl_ls = claude_audit_pr._build_diff_context(repo, 10, head_sha, 10_000, ls_sha)
            cx_ls = codex_audit_pr._build_review_context_diagnostics(repo, base_ref=head_sha, head_sha=ls_sha)
            self.assertEqual(cl_ls.changed_files, (ls_name,))
            self.assertEqual(cx_ls.changed_files, (ls_name,))
            self.assertEqual(policy_profiles.resolve_live_audit_profile("team", rules, cl_ls.changed_files).profile.name, "solo")  # type: ignore[union-attr]

            nl_name = "docs/bad\nname.md"
            (repo / nl_name).write_text("hi\n", encoding="utf-8")
            _git("add", nl_name)
            _git("commit", "-q", "-m", "add newline filename")
            nl_sha = _git("rev-parse", "HEAD")
            with (
                mock.patch.object(claude_audit_pr, "_fetch_base_sha_for_diff", return_value=ls_sha),
                mock.patch.object(claude_audit_pr, "_fetch_pr_head_sha_for_diff", return_value=nl_sha),
            ):
                cl_nl = claude_audit_pr._build_diff_context(repo, 11, ls_sha, 10_000, nl_sha)
            cx_nl = codex_audit_pr._build_review_context_diagnostics(repo, base_ref=ls_sha, head_sha=nl_sha)
            self.assertEqual(cl_nl.changed_files, (nl_name,))
            self.assertEqual(cx_nl.changed_files, (nl_name,))
            nl_res = policy_profiles.resolve_live_audit_profile("team", rules, cl_nl.policy_changed_files)
            self.assertIsNotNone(nl_res)
            assert nl_res is not None
            self.assertEqual((nl_res.profile.name, nl_res.failed_closed), ("regulated", True))

            # Undecodable non-UTF-8 git -z bytes never crash and fail closed to regulated for both runners.
            with (
                mock.patch.object(claude_audit_pr, "_fetch_base_sha_for_diff", return_value=ls_sha),
                mock.patch.object(claude_audit_pr, "_fetch_pr_head_sha_for_diff", return_value=nl_sha),
                mock.patch.object(claude_audit_pr, "_run_git_bytes", return_value=b"docs/\xff.md\x00"),
                mock.patch.object(codex_audit_pr, "_run_git_bytes", return_value=b"docs/\xff.md\x00"),
            ):
                cl_raw = claude_audit_pr._build_diff_context(repo, 12, ls_sha, 10_000, nl_sha)
                cx_raw = codex_audit_pr._build_review_context_diagnostics(repo, base_ref=ls_sha, head_sha=nl_sha)
            for ctx_obj in (cl_raw, cx_raw):
                self.assertFalse(ctx_obj.changed_files_decodable)
                self.assertIsNone(ctx_obj.policy_changed_files)
                raw_res = policy_profiles.resolve_live_audit_profile("solo", rules, ctx_obj.policy_changed_files)
                self.assertIsNotNone(raw_res)
                assert raw_res is not None
                self.assertEqual((raw_res.profile.name, raw_res.failed_closed), ("regulated", True))

    def test_live_audit_auto_applies_default_critical_regulated_paths(self) -> None:
        self.assertIsNone(policy_profiles.resolve_live_audit_profile(None, None, ["auth/jwt.py"]))
        for paths, rules, expected in (
            (["src/app.py"], None, ("solo", False)),
            ([".github/workflows/ci.yml"], None, ("regulated", False)),
            (["auth/jwt.py"], None, ("regulated", False)),
            (["auth/jwt.py"], {"auth/": "solo"}, ("regulated", False)),
            (["auth/jwt.py"], {"AUTH/": "solo"}, ("regulated", False)),
            ([], None, ("regulated", True)),
            (None, None, ("regulated", True)),
        ):
            res = policy_profiles.resolve_live_audit_profile("solo", rules, paths)
            self.assertIsNotNone(res)
            assert res is not None
            self.assertEqual((res.profile.name, res.failed_closed), expected, msg=repr((paths, rules)))

        # End-to-end live runners auto-upgrade solo -> regulated on critical paths with no explicit rules.
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            base_sha = pinned_repo(repo)
            pr_meta = complete_pr(number=8, head=base_sha, base_sha=base_sha)
            for changed_files, file_path, expected in (
                (("src/app.py",), "src/app.py", ("PASS", "solo")),
                ((".github/workflows/ci.yml",), ".github/workflows/ci.yml", ("BLOCKED", "regulated")),
            ):
                p2_cl = claude_audit_pr.parse_structured_claude_verdict(
                    _verdict_payload(claude_audit_pr.CLAUDE_AUDIT_SCHEMA_ID, verdict="blocked", severity="P2", file_path=file_path)
                )
                diff_ctx = claude_audit_pr.DiffContext("1 file", "+hi\n", changed_files, False, 1000, 1000, 4, 4, fetched_base_ref=base_sha)
                cfg_cl = claude_audit_pr.ClaudeAuditConfig("tok", {"owner/repo": repo}, dry_run=True, include_plan_context=False, include_decision_context=False, policy_profile="solo")
                with (
                    mock.patch.object(claude_audit_pr, "fetch_pull_request", return_value=pr_meta),
                    mock.patch.object(claude_audit_pr, "fetch_issue_comments", return_value=[]),
                    mock.patch.object(claude_audit_pr, "_build_diff_context", return_value=diff_ctx),
                    mock.patch.object(claude_audit_pr, "run_claude_audit", return_value=(p2_cl, "{}", "")),
                ):
                    res_cl = claude_audit_pr.audit_pr(cfg_cl, "owner/repo", 8)
                self.assertEqual((res_cl.verdict, res_cl.parsed.policy_profile if res_cl.parsed else None), expected)

                p2_cx = codex_audit_pr.parse_structured_codex_verdict(
                    _verdict_payload(codex_audit_pr.CODEX_AUDIT_SCHEMA_ID, verdict="blocked", severity="P2", file_path=file_path)
                )
                diag = codex_audit_pr.ReviewContextDiagnostics(base_sha, base_sha, 1, 10, changed_files=changed_files)
                cfg_cx = codex_audit_pr.AuditConfig("tok", {"owner/repo": repo}, dry_run=True, disable_venv=True, include_plan_context=False, include_decision_context=False, policy_profile="solo")
                with (
                    mock.patch.object(codex_audit_pr, "fetch_pull_request", return_value=pr_meta),
                    mock.patch.object(codex_audit_pr, "fetch_issue_comments", return_value=[]),
                    mock.patch.object(codex_audit_pr, "preflight_codex_cli", return_value="codex-test"),
                    mock.patch.object(codex_audit_pr, "_fetch_pr_head"),
                    mock.patch.object(codex_audit_pr, "_fetch_base_ref", return_value=base_sha),
                    mock.patch.object(codex_audit_pr, "_build_review_context_diagnostics", return_value=diag),
                    mock.patch.object(codex_audit_pr, "_create_temp_worktree", return_value=repo),
                    mock.patch.object(codex_audit_pr, "_remove_worktree"),
                    mock.patch.object(codex_audit_pr, "run_codex_review", return_value=("review prose", "")),
                    mock.patch.object(codex_audit_pr, "run_codex_verdict_structuring", return_value=(p2_cx, "{}", "")),
                ):
                    res_cx = codex_audit_pr.audit_pr(cfg_cx, "owner/repo", 8)
                self.assertEqual((res_cx.verdict, res_cx.parsed.policy_profile if res_cx.parsed else None), expected)


if __name__ == "__main__":
    unittest.main()
