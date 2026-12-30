from __future__ import annotations

import io
import json
import re
import tempfile
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import yaml

from code_mower import cli, config as cm_config, init, onboarding_v2, policy_spec
from code_mower.github_app import gate_evaluator, policy_parity
from code_mower.github_app.models import PullRequestSnapshot

SHA_1, SHA_2 = "1" * 40, "2" * 40
PINNED_ACTION_RE = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")


def _audit_run(lane: str, sha: str, *, conclusion: str = "success", run_id: int = 10, started_at: str = "2026-12-20T00:00:00Z", output: dict | None = None) -> dict:
    run: dict = {
        "id": run_id, "name": f"code-mower/audit/{lane}", "head_sha": sha,
        "status": "completed", "conclusion": conclusion, "started_at": started_at, "completed_at": started_at,
        "app": {"slug": "code-mower-app"},
    }
    if output is not None:
        run["output"] = output
    return run


def _snapshot(*, repo_policy: policy_parity.RepoPolicy | None, check_runs=(), commit_statuses=(), labels=("builder:antigravity", "needs-claude-audit"), head_sha: str = SHA_1, comments=(), p2_round_diffs=None, p2_round_ci_passed=None, p2_historical_check_runs=()) -> PullRequestSnapshot:
    return PullRequestSnapshot(
        repo="acme/notes", repo_id=101, pr_number=42, head_sha=head_sha, state="open", draft=False,
        author="dev", labels=tuple(labels), head_ref="antigravity/docs", base_ref="main",
        updated_at="2026-12-20T00:01:00Z", default_branch="main", changed_files=("README.md",),
        check_runs=tuple(check_runs), commit_statuses=tuple(commit_statuses), comments=tuple(comments),
        repo_policy=repo_policy, p2_round_diffs=p2_round_diffs or {},
        p2_round_ci_passed=p2_round_ci_passed or {}, p2_historical_check_runs=tuple(p2_historical_check_runs),
    )


class CiRequiredPolicyTests(unittest.TestCase):
    def test_policy_spec_config_and_projection_round_trip(self) -> None:
        default_spec = policy_spec.parse_policy_spec({"version": 2, "preset": "team"})
        self.assertTrue(default_spec.ci_required)
        self.assertNotIn("ci_required", policy_spec.render_policy_yml("team"))
        self.assertNotIn("ci_required", policy_spec.compile_policy_spec_to_config(default_spec)["gate"])
        self.assertNotIn("ci_required", policy_spec.export_cloud_gate_projection(default_spec))
        self.assertNotIn("ci_required", policy_parity.export_repo_policy_projection("version: 2\npreset: team\n"))

        rendered = policy_spec.render_policy_yml("solo", ci_required=False)
        self.assertIn("ci_required: false\n", rendered)
        self.assertLessEqual(len(rendered.splitlines()), 18)
        spec = policy_spec.load_policy_spec_text(rendered)
        self.assertFalse(spec.ci_required)
        self.assertEqual(policy_spec.parse_policy_spec(spec.to_dict()), spec)

        compiled = policy_spec.compile_policy_spec_to_config(spec)
        self.assertEqual(compiled["gate"], {"publisher": "cloud_app", "ci_required": False})
        self.assertEqual((cm_config.validate_config(compiled), cm_config.gate_ci_required_from_config(compiled), cm_config.gate_ci_required_from_config({"gate": {"publisher": "cloud_app"}})), ([], False, True))

        for proj in (policy_spec.export_cloud_gate_projection(spec), policy_parity.export_repo_policy_projection(rendered)):
            parsed = policy_parity.parse_repo_policy_projection(proj)
            self.assertEqual((proj["ci_required"], parsed.policy_error, parsed.ci_required), (False, None, False))
        self.assertFalse(policy_parity.parse_repo_policy_text(rendered).ci_required)
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / policy_spec.POLICY_SPEC_PATH
            p.parent.mkdir(parents=True)
            p.write_text(rendered, encoding="utf-8")
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(cli.main(["policy", "show", "--repo-root", tmp, "--cloud-projection"]), 0)
            self.assertIs(json.loads(out.getvalue())["ci_required"], False)

        for bad in ("false", "true", 0, 1, None, []):
            with self.subTest(bad=bad):
                self.assertRaises(policy_spec.PolicySpecError, policy_spec.parse_policy_spec, {"version": 2, "ci_required": bad})
                self.assertRaises(policy_spec.PolicySpecError, policy_spec.render_policy_yml, "team", ci_required=bad)  # type: ignore[arg-type]
                self.assertRaises(ValueError, cm_config.gate_ci_required_from_config, {"gate": {"ci_required": bad}})
                self.assertTrue(cm_config.validate_config({**compiled, "gate": {"publisher": "cloud_app", "ci_required": bad}}))
                self.assertEqual(policy_parity.parse_repo_policy_projection({"ci_required": bad}).policy_error, "repo_policy_invalid")

    def test_gate_evaluator_ci_required_false_and_security_invariants(self) -> None:
        pass_audit = (_audit_run("claude", SHA_1),)
        v_default = gate_evaluator.default_metadata_gate_evaluator(_snapshot(repo_policy=policy_parity.RepoPolicy(ci_required=True), check_runs=pass_audit), trusted_audit_app_slugs=("code-mower-app",))
        self.assertEqual((v_default.state, v_default.reasons), ("pending", ("ci_missing",)))

        pol_no_ci = policy_parity.RepoPolicy(ci_required=False)
        v_ok = gate_evaluator.default_metadata_gate_evaluator(_snapshot(repo_policy=pol_no_ci, check_runs=pass_audit), trusted_audit_app_slugs=("code-mower-app",))
        self.assertEqual((v_ok.state, v_ok.reasons), ("success", ("gate_passed",)))

        # CRITICAL SECURITY INVARIANT: failing or pending CI checks still block even when ci_required=False.
        fail_cr = {"id": 20, "name": "lint", "head_sha": SHA_1, "status": "completed", "conclusion": "failure", "app": {"slug": "github-actions"}}
        pend_cr = {"id": 21, "name": "lint", "head_sha": SHA_1, "status": "in_progress", "conclusion": None, "app": {"slug": "github-actions"}}
        for check_runs, statuses, want in (
            ((*pass_audit, fail_cr), (), ("failure", ("ci_failed",))),
            ((*pass_audit, pend_cr), (), ("pending", ("ci_pending",))),
            (pass_audit, ({"context": "ci/build", "state": "failure"},), ("failure", ("ci_failed",))),
            (pass_audit, ({"context": "ci/build", "state": "pending"},), ("pending", ("ci_pending",))),
        ):
            v = gate_evaluator.default_metadata_gate_evaluator(_snapshot(repo_policy=pol_no_ci, check_runs=check_runs, commit_statuses=statuses), trusted_audit_app_slugs=("code-mower-app",))
            self.assertEqual((v.state, v.reasons), want)

    def test_p2_cap_graduation_and_historical_ci_with_ci_required_false(self) -> None:
        def _p2_output(fid: str, file_path: str, desc: str) -> dict:
            title = "PR #42 codex audit - blocked"
            return {"title": title, "summary": f"{title}. Findings: 1. Digest: {'a' * 64}", "text": f"### Findings\n\n| ID | Severity | File | Line | Title |\n| --- | --- | --- | --- | --- |\n| {fid} | P2 | `{file_path}` | 1 | {desc} |"}

        r1_claude = _audit_run("claude", SHA_1, run_id=101, started_at="2026-12-20T00:00:00Z", output={"title": "PR #42 claude audit - pass", "summary": f"PR #42 claude audit - pass. Digest: {'b' * 64}"})
        r1_codex = _audit_run("codex", SHA_1, conclusion="failure", run_id=102, started_at="2026-12-20T00:01:00Z", output=_p2_output("codex:" + "1" * 20, "README.md", "Clarify intro"))
        r2_claude = _audit_run("claude", SHA_2, run_id=201, started_at="2026-12-20T00:05:00Z", output={"title": "PR #42 claude audit - pass", "summary": f"PR #42 claude audit - pass. Digest: {'c' * 64}"})
        r2_codex = _audit_run("codex", SHA_2, conclusion="failure", run_id=202, started_at="2026-12-20T00:06:00Z", output=_p2_output("codex:" + "2" * 20, "README.md", "Clarify footer"))
        grad_marker = f"<!-- CODE_MOWER_P2_CAP_GRADUATED: {json.dumps({'head_sha': SHA_2, 'counted_rounds': 2, 'limit': 2, 'pr_number': 42, 'remaining_finding_ids': ['codex:' + '2' * 20], 'followup_issue': 77})} -->"
        grad_comment = {"id": 500, "user": {"login": "code-mower-app[bot]"}, "created_at": "2026-12-20T00:07:00Z", "body": grad_marker}

        snap = _snapshot(
            repo_policy=policy_parity.RepoPolicy(p2_round_limit=2, policy_profile="solo", ci_required=False),
            labels=("builder:antigravity", "needs-claude-audit", "needs-codex-audit"),
            head_sha=SHA_2, check_runs=(r2_claude, r2_codex), comments=(grad_comment,),
            p2_historical_check_runs=(r1_claude, r1_codex),
            p2_round_diffs={(SHA_1, SHA_2): (("README.md",), ())}, p2_round_ci_passed={SHA_1: True},
        )
        verdict = gate_evaluator.default_metadata_gate_evaluator(snap, trusted_audit_app_slugs=("code-mower-app",), trusted_audit_creators=("code-mower-app[bot]",))
        self.assertEqual((verdict.state, verdict.reasons), ("success", ("p2_round_limit_graduated",)))

        class _FakeClient:
            def __init__(self, statuses): self._statuses = statuses  # noqa: E701
            def list_commit_statuses(self, _slug, _sha): return self._statuses  # noqa: E701

        kw = dict(pr_number=42, base_branch="main", is_internal_check=gate_evaluator._is_internal_code_mower_check, housekeeping_re=gate_evaluator._INTERNAL_HOUSEKEEPING_CHECK_RE, passing_conclusions=gate_evaluator.PASSING_CHECK_CONCLUSIONS, verify_hk=None, touched_paths=None)
        self.assertFalse(policy_parity._check_historical_ci_passed(_FakeClient([]), "acme/notes", SHA_1, check_runs=[], ci_required=True, **kw))
        self.assertTrue(policy_parity._check_historical_ci_passed(_FakeClient([]), "acme/notes", SHA_1, check_runs=[], ci_required=False, **kw))
        self.assertFalse(policy_parity._check_historical_ci_passed(_FakeClient([]), "acme/notes", SHA_1.upper(), check_runs=[{"name": "ci", "head_sha": SHA_1, "status": "completed", "conclusion": "failure"}], ci_required=False, **kw))
        self.assertFalse(policy_parity._check_historical_ci_passed(_FakeClient([{"context": "ci", "state": "failure"}]), "acme/notes", SHA_1, check_runs=[], ci_required=False, **kw))
        self.assertFalse(policy_parity._check_historical_ci_passed(_FakeClient([{"context": "", "state": "failure"}]), "acme/notes", SHA_1, check_runs=[], ci_required=False, **kw))


class InitMissingCiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(chdir(self.root))

    def _invoke(self, *args: str, code: int = 0) -> tuple[str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(cli.main(["init", *args]), code, err.getvalue() or out.getvalue())
        return out.getvalue(), err.getvalue()

    def test_ecosystem_detection_and_pinned_starter_workflows(self) -> None:
        for marker, want_eco, want_cmd in (("pyproject.toml", "python", "unittest"), ("package.json", "node", "npm test"), ("go.mod", "go", "go test"), ("Cargo.toml", "rust", "cargo test"), (None, "generic", "git status")):
            with self.subTest(ecosystem=want_eco), tempfile.TemporaryDirectory() as tmp:
                repo = Path(tmp)
                if marker is not None:
                    (repo / marker).write_text("", encoding="utf-8")
                self.assertEqual(onboarding_v2.detect_ci_ecosystem(repo), want_eco)
                rendered = onboarding_v2.render_starter_ci_workflow(want_eco)
                parsed = yaml.safe_load(rendered)
                self.assertEqual((parsed["permissions"], "pull_request" in parsed[True], want_cmd in rendered), ({"contents": "read"}, True, True))
                for step in parsed["jobs"]["ci"]["steps"]:
                    if "uses" in step:
                        self.assertRegex(step["uses"], PINNED_ACTION_RE)
                if want_eco == "python":
                    for tok in ("compileall", "unittest discover -s tests"):
                        self.assertIn(tok, rendered)
                wf_path = repo / onboarding_v2.STARTER_CI_WORKFLOW_PATH
                wf_path.parent.mkdir(parents=True)
                wf_path.write_text(rendered, encoding="utf-8")
                self.assertEqual(init._discover_pr_ci_workflows(repo, unconditional_only=True, return_paths=True), (onboarding_v2.STARTER_CI_WORKFLOW_PATH,))
        self.assertRaises(ValueError, onboarding_v2.render_starter_ci_workflow, "cobol")

    def test_missing_ci_warning_flags_and_interactive_prompt(self) -> None:
        (self.root / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
        with mock.patch("sys.stdin.isatty", return_value=False):
            text_out, _ = self._invoke("--dry-run")
        for snippet in ("Waiting for affirmative CI evidence", "--with-starter-ci", "--no-ci-required"):
            self.assertIn(snippet, text_out)
        with mock.patch("sys.stdin.isatty", return_value=False):
            apply_warn_out, _ = self._invoke("--preset", "solo", "--apply", "--output-dir", "bare-apply")
        self.assertIn("--output-dir .code-mower.generated", apply_warn_out)
        self.assertIn("add `ci_required: false` to .code-mower/policy.yml", apply_warn_out)

        payload = json.loads(self._invoke("--dry-run", "--json")[0])
        self.assertEqual((payload["ci_required"], payload["starter_ci_ecosystem"], payload["workflows_to_write"]), (True, "python", []))
        self.assertIn("Waiting for affirmative CI evidence", payload["missing_ci_warning"])
        self.assertIn("choose either --with-starter-ci or --no-ci-required", self._invoke("--with-starter-ci", "--no-ci-required", code=1)[1])

        no_ci = json.loads(self._invoke("--apply", "--no-ci-required", "--json")[0])
        self.assertEqual((no_ci["ci_required"], no_ci["missing_ci_warning"], no_ci["workflows_to_write"]), (False, "", []))
        self.assertFalse(policy_spec.load_policy_spec(Path(policy_spec.POLICY_SPEC_PATH)).ci_required)
        self.assertFalse(Path(onboarding_v2.STARTER_CI_WORKFLOW_PATH).exists())

        starter = json.loads(self._invoke("--apply", "--with-starter-ci", "--output-dir", "staged", "--json")[0])
        self.assertEqual((starter["ci_required"], starter["missing_ci_warning"], starter["workflows_to_write"]), (True, "", [onboarding_v2.STARTER_CI_WORKFLOW_PATH]))
        self.assertIn(onboarding_v2.STARTER_CI_WORKFLOW_PATH, starter["written_files"])
        self.assertTrue((Path("staged") / onboarding_v2.STARTER_CI_WORKFLOW_PATH).is_file())
        self.assertIn("refusing to overwrite", self._invoke("--preset", "team", "--apply", "--with-starter-ci", "--output-dir", "staged", code=1)[1])

        self.assertEqual(onboarding_v2.prompt_missing_ci_choice(is_interactive=False, input_fn=self.fail), "skip")
        for reply, want in (("1", "starter"), ("2", "no_ci"), ("3", "skip"), ("", "skip")):
            self.assertEqual(onboarding_v2.prompt_missing_ci_choice(ecosystem="python", input_fn=mock.Mock(side_effect=[reply]), output=io.StringIO()), want)
        self.assertRaises(ValueError, onboarding_v2.prompt_missing_ci_choice, input_fn=mock.Mock(side_effect=["x", "y"]), output=io.StringIO())

        with mock.patch("sys.stdin.isatty", return_value=True), mock.patch("builtins.input", side_effect=["1"]):
            tty_out, _ = self._invoke("--preset", "solo", "--apply", "--output-dir", "tty-out")
        self.assertIn("Wrote .github/workflows/ci.yml", tty_out)
        self.assertTrue((Path("tty-out") / onboarding_v2.STARTER_CI_WORKFLOW_PATH).is_file())

        # Closed-only PR workflows must NOT suppress the missing-CI warning.
        closed_wf = self.root / ".github/workflows/cleanup.yml"
        closed_wf.parent.mkdir(parents=True)
        closed_wf.write_text("on:\n  pull_request:\n    types: [closed]\njobs:\n  c:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n", encoding="utf-8")
        self.assertIn("Waiting for affirmative CI evidence", json.loads(self._invoke("--dry-run", "--json")[0])["missing_ci_warning"])

        wf = self.root / ".github/workflows/existing.yml"
        wf.write_text("on: pull_request\njobs:\n  t:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n", encoding="utf-8")
        self.assertEqual(json.loads(self._invoke("--dry-run", "--json")[0])["missing_ci_warning"], "")


if __name__ == "__main__":
    unittest.main()
