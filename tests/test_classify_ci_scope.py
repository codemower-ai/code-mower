from __future__ import annotations

import contextlib
import importlib.util
import io
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "classify_ci_scope.py"
SPEC = importlib.util.spec_from_file_location("classify_ci_scope", SCRIPT_PATH)
assert SPEC is not None and SPEC.loader is not None
classifier = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(classifier)

SHA, ZERO_SHA = "a" * 40, "0" * 40
ALL_PREFIXES = (
    "test_acp", "test_board", "test_context_graph", "test_devin",
    "test_github_app", "test_jira", "test_release_campaigns", "test_slack",
)


def _without(*excluded: str) -> tuple[str, ...]:
    return tuple(p for p in ALL_PREFIXES if p not in excluded)


def _raw_diff(*entries: tuple[str, str, str, str]) -> bytes:
    return b"".join(
        f":{old} {new} {ZERO_SHA if st == 'A' else SHA} {ZERO_SHA if st == 'D' else SHA} {st}\x00{path}\x00".encode("utf-8")
        for old, new, st, path in entries
    )


def _build_synthetic_repo(root: Path) -> None:
    for rel, content in {
        "src/code_mower/__init__.py": '__version__ = "3.0.0"\n', "src/code_mower/isolated.py": "VALUE = 1\n",
        "src/code_mower/versioning.py": "VER = 1\n", "src/code_mower/cli.py": "from . import versioning\n",
        "src/code_mower/board_helper.py": "B = 1\n", "src/code_mower/sandbox_helper.py": "S = 1\n",
        "src/code_mower/jira_dep.py": "DEP = 1\n", "src/code_mower/plugins/__init__.py": "",
        "src/code_mower/jira_cloud.py": "import importlib\nfrom . import jira_dep\nPKG = 'code_mower.plugins'\ndef load(): return importlib.import_module(f'{PKG}.p1')\n",
        "src/code_mower/plugins/p1.py": "P = 1\n", "src/code_mower/acp/__init__.py": "from .client import run\n",
        "src/code_mower/acp/client.py": "def run(): return 1\n", "src/code_mower/slack_ingress.py": "X = 1\n",
        "src/code_mower/context_graph.py": "from . import sandbox_helper\n", "src/code_mower/release_campaigns.py": "R = 1\n",
        "src/code_mower/devin_review.py": "D = 1\n", "src/code_mower/github_app/__init__.py": "from .reconciler import X\n",
        "src/code_mower/github_app/reconciler.py": "X = 1\n",
        "src/code_mower/policy_profiles.py": "def helper():\n    from .github_app.reconciler import X\n    return X\n",
        "scripts/qualify_board.py": "X = 1\n", "scripts/rehearse_release.py": "Y = 1\n",
        "tests/board_qualification_fixtures.py": "from code_mower import board_helper\n", "tests/test_board.py": "from code_mower import board_helper\n",
        "tests/test_acp_client.py": "from code_mower.acp import run\n", "tests/test_context_graph_lifecycle.py": "import code_mower.context_graph\n",
        "tests/test_devin_review.py": "from code_mower import devin_review\n", "tests/test_github_app.py": "from code_mower.github_app import reconciler\n",
        "tests/test_jira_cloud.py": "from code_mower import jira_cloud\n", "tests/test_release_campaigns.py": "from code_mower import release_campaigns\n",
        "tests/test_slack_ingress.py": "from code_mower import slack_ingress\n",
    }.items():
        (target := root / rel).parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")


class ClassifyCiScopeTests(unittest.TestCase):
    def _assert_full_run(self, scope: classifier.CIScope) -> None:
        self.assertEqual((scope.docs_only, scope.run_board, scope.run_graph_containment, scope.run_release_rehearsal, scope.exclude_test_prefixes), (False, True, True, True, ()))

    def test_full_run_events_refs_deletions_and_mode_changes_fail_closed(self) -> None:
        for event in ("push", "schedule", "workflow_dispatch", ""):
            self._assert_full_run(classifier.classify_ci_scope(event, "feat/x", SHA, "main"))
        for kwargs in (
            {"head_ref": "release/v3.0.0", "base_ref": "main"}, {"head_ref": "feat/x", "base_ref": "release-3.0.0"},
            {"head_ref": "V3.0.0", "base_ref": "main"}, {"head_ref": "feat/x", "base_ref": "main", "github_ref": "refs/tags/v3.0.0"},
            {"head_ref": "feat/x", "base_ref": "main", "github_ref_type": "tag", "github_ref_name": "v3.0.0"}, {"head_ref": "feat/x", "base_ref": "main", "pr_head_sha": "bad-sha"},
        ):
            self._assert_full_run(classifier.classify_ci_scope(**{"event_name": "pull_request", "pr_head_sha": SHA, **kwargs}))
        with tempfile.TemporaryDirectory() as non_repo:
            self._assert_full_run(classifier.classify_ci_scope("pull_request", "feat/x", SHA, "main", Path(non_repo)))
        for bad_raw in (b"", b"no-nul", _raw_diff(("000000", "120000", "A", "src/code_mower/link.py")), _raw_diff(("100644", "100644", "M", "../escape.py")), _raw_diff(("100644", "000000", "D", "src/code_mower/isolated.py")), _raw_diff(("100644", "100755", "M", "src/code_mower/isolated.py"))):
            self._assert_full_run(classifier.classify_raw_diff_scope(bad_raw, REPO_ROOT))

    def test_real_repo_and_synthetic_ast_reachability(self) -> None:
        for path, jobs, excluded in (
            ("src/code_mower/upgrade_fleet.py", (False, False, False), ALL_PREFIXES),
            ("src/code_mower/doctor_fleet.py", (False, False, False), ALL_PREFIXES),
            ("src/code_mower/fleet_health_checks.py", (False, False, False), ALL_PREFIXES),
            ("src/code_mower/fleet_heartbeat.py", (False, False, False), ALL_PREFIXES),
            ("src/code_mower/worker_service.py", (False, False, False), ALL_PREFIXES),
            ("src/code_mower/devin_review.py", (False, False, False), _without("test_devin")),
            ("src/code_mower/slack_ingress.py", (False, False, False), _without("test_slack")),
            ("src/code_mower/container_entrypoint.py", (False, False, False), ALL_PREFIXES),
            ("src/code_mower/acp/client.py", (False, False, False), _without("test_acp")),
            ("src/code_mower/github_app/reconciler.py", (False, False, False), _without("test_github_app")),
        ):
            sc = classifier.classify_raw_diff_scope(_raw_diff(("100644", "100644", "M", path)), REPO_ROOT)
            self.assertEqual((sc.docs_only, sc.run_board, sc.run_graph_containment, sc.run_release_rehearsal, sc.exclude_test_prefixes), (False, *jobs, excluded), msg=path)
        sc_cli = classifier.classify_raw_diff_scope(_raw_diff(("100644", "100644", "M", "src/code_mower/cli.py")), REPO_ROOT)
        self.assertEqual((sc_cli.run_board, sc_cli.run_graph_containment, sc_cli.run_release_rehearsal), (True, True, True))
        for startup_path in (
            "src/code_mower/init.py", "src/code_mower/doctor.py", "src/code_mower/smoke.py",
            "src/code_mower/release_readiness.py", "src/code_mower/versioning.py", "src/code_mower/integration_plugins.py",
        ):
            sc_startup = classifier.classify_raw_diff_scope(_raw_diff(("100644", "100644", "M", startup_path)), REPO_ROOT)
            self.assertTrue(sc_startup.run_release_rehearsal, msg=startup_path)
        sc_board = classifier.classify_raw_diff_scope(_raw_diff(("100644", "100644", "M", "src/code_mower/board.py")), REPO_ROOT)
        self.assertTrue(sc_board.run_board and "test_board" not in sc_board.exclude_test_prefixes)
        sc_added_req = classifier.classify_raw_diff_scope(_raw_diff(("000000", "100644", "A", "src/code_mower/container_entrypoint.py")), REPO_ROOT)
        self.assertEqual((sc_added_req.run_board, sc_added_req.run_graph_containment, sc_added_req.run_release_rehearsal, sc_added_req.exclude_test_prefixes), (False, False, True, ()))
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _build_synthetic_repo(repo)
            (repo / "release.yml").write_text("required_modules:\n  - isolated.py\nrequired_docs:\n  - docs/a.md\n", encoding="utf-8")
            sc_mod_req = classifier.classify_raw_diff_scope(_raw_diff(("100644", "100644", "M", "src/code_mower/isolated.py")), repo)
            self.assertEqual((sc_mod_req.run_board, sc_mod_req.run_graph_containment, sc_mod_req.run_release_rehearsal), (False, False, False))
            sc_add_req = classifier.classify_raw_diff_scope(_raw_diff(("000000", "100644", "A", "src/code_mower/isolated.py")), repo)
            self.assertEqual((sc_add_req.run_board, sc_add_req.run_graph_containment, sc_add_req.run_release_rehearsal), (False, False, True))
            self._assert_full_run(classifier.classify_raw_diff_scope(_raw_diff(("100644", "100644", "M", "release.yml")), repo))
            (repo / "release.yml").write_text('required_modules:\n  - "other.py"\n', encoding="utf-8")
            sc_bad_rel = classifier.classify_raw_diff_scope(_raw_diff(("100644", "100644", "M", "src/code_mower/isolated.py")), repo)
            self.assertEqual((sc_bad_rel.run_board, sc_bad_rel.run_graph_containment, sc_bad_rel.run_release_rehearsal), (False, False, True))
            (repo / "release.yml").unlink()
            for path, jobs, excluded in (
                ("src/code_mower/board_helper.py", (True, False, False), _without("test_board")),
                ("src/code_mower/sandbox_helper.py", (False, True, False), _without("test_context_graph")),
                ("src/code_mower/versioning.py", (False, False, True), ALL_PREFIXES),
                ("src/code_mower/jira_dep.py", (False, False, False), _without("test_jira")),
                ("src/code_mower/plugins/p1.py", (False, False, False), _without("test_jira")),
                ("src/code_mower/plugins/__init__.py", (False, False, False), _without("test_jira")),
                ("pyproject.toml", (True, True, True), ()), ("tests/fixtures/fake_acp_agent.py", (True, True, True), ()),
            ):
                sc = classifier.classify_raw_diff_scope(_raw_diff(("100644", "100644", "M", path)), repo)
                self.assertEqual((sc.docs_only, sc.run_board, sc.run_graph_containment, sc.run_release_rehearsal, sc.exclude_test_prefixes), (False, *jobs, excluded), msg=path)
            # Lazy boundary prunes function-local edge, but fails closed if promoted to top-level or boundary modified.
            (repo / "src" / "code_mower" / "board_helper.py").write_text("from . import policy_profiles\nB = 1\n", encoding="utf-8")
            sc_lazy = classifier.classify_raw_diff_scope(_raw_diff(("100644", "100644", "M", "src/code_mower/github_app/reconciler.py")), repo)
            self.assertEqual((sc_lazy.run_board, sc_lazy.exclude_test_prefixes), (False, _without("test_github_app")))
            sc_boundary_mod = classifier.classify_raw_diff_scope(_raw_diff(("100644", "100644", "M", "src/code_mower/policy_profiles.py")), repo)
            self.assertEqual((sc_boundary_mod.run_board, sc_boundary_mod.exclude_test_prefixes), (True, _without("test_board")))
            (repo / "src" / "code_mower" / "policy_profiles.py").write_text("from .github_app.reconciler import X\n", encoding="utf-8")
            sc_top_fail_closed = classifier.classify_raw_diff_scope(_raw_diff(("100644", "100644", "M", "src/code_mower/github_app/reconciler.py")), repo)
            self.assertEqual((sc_top_fail_closed.run_board, sc_top_fail_closed.exclude_test_prefixes), (True, _without("test_board", "test_github_app")))
            (repo / "src" / "code_mower" / "board_helper.py").write_text("B = 1\n", encoding="utf-8")
            # Lazy cli boundary prunes function-local subcommand import, but fails closed on cli edit or top-level import.
            (repo / "src" / "code_mower" / "cli.py").write_text("from . import versioning\ndef load():\n    from . import github_app\n    return github_app\n", encoding="utf-8")
            (repo / "tests" / "test_context_graph_lifecycle.py").write_text("import code_mower.cli\nimport code_mower.context_graph\n", encoding="utf-8")
            sc_cli_lazy = classifier.classify_raw_diff_scope(_raw_diff(("100644", "100644", "M", "src/code_mower/github_app/reconciler.py")), repo)
            self.assertEqual((sc_cli_lazy.run_graph_containment, sc_cli_lazy.run_release_rehearsal, sc_cli_lazy.exclude_test_prefixes), (False, False, _without("test_github_app")))
            sc_cli_mod = classifier.classify_raw_diff_scope(_raw_diff(("100644", "100644", "M", "src/code_mower/cli.py")), repo)
            self.assertEqual((sc_cli_mod.run_graph_containment, sc_cli_mod.run_release_rehearsal, sc_cli_mod.exclude_test_prefixes), (True, True, _without("test_context_graph")))
            (repo / "src" / "code_mower" / "cli.py").write_text("from . import versioning\nfrom . import github_app\n", encoding="utf-8")
            sc_cli_top = classifier.classify_raw_diff_scope(_raw_diff(("100644", "100644", "M", "src/code_mower/github_app/reconciler.py")), repo)
            self.assertEqual((sc_cli_top.run_graph_containment, sc_cli_top.run_release_rehearsal, sc_cli_top.exclude_test_prefixes), (True, True, _without("test_context_graph", "test_github_app")))
            (repo / "tests" / "test_context_graph_lifecycle.py").write_text("import code_mower.context_graph\n", encoding="utf-8")
            # Escaped/exported dynamic import alias, match-case shadowed constant, fromlist dynamic, and prefix parents
            self.assertEqual(classifier._resolve_imports(set(), {"code_mower.plugins.sub"}, {"code_mower", "code_mower.plugins", "code_mower.plugins.sub", "code_mower.plugins.sub.x"}), {"code_mower", "code_mower.plugins", "code_mower.plugins.sub", "code_mower.plugins.sub.x"})
            (repo / "src" / "code_mower" / "cli.py").write_text("import importlib\nFNS = [importlib.import_module]\n", encoding="utf-8")
            (repo / "src" / "code_mower" / "slack_ingress.py").write_text("import importlib\nimp: object = importlib.import_module\n", encoding="utf-8")
            (repo / "src" / "code_mower" / "release_campaigns.py").write_text("import importlib\nMOD = 'code_mower.cli'\ndef f(x):\n    match x:\n        case MOD: return importlib.import_module(MOD)\n", encoding="utf-8")
            (repo / "src" / "code_mower" / "acp" / "client.py").write_text("def run(): return __import__('code_mower', fromlist=['isolated'])\n", encoding="utf-8")
            sc_dyn = classifier.classify_raw_diff_scope(_raw_diff(("100644", "100644", "M", "src/code_mower/isolated.py")), repo)
            self.assertEqual((sc_dyn.run_release_rehearsal, sc_dyn.exclude_test_prefixes), (True, _without("test_acp", "test_slack", "test_release_campaigns")))
            with mock.patch.object(classifier, "_classify_code_scope", side_effect=AssertionError("legacy mode should skip AST")):
                self.assertFalse(classifier.classify_raw_diff_scope(_raw_diff(("100644", "100644", "M", "src/code_mower/isolated.py")), repo, include_all=False).docs_only)
            self._assert_full_run(classifier.classify_raw_diff_scope(_raw_diff(("100644", "100644", "M", "src/code_mower/isolated.py"))))
            self.assertEqual(classifier.classify_raw_diff_scope(_raw_diff(("100644", "100644", "M", "docs/guide.md")))[:4], (True, False, False, False))

    def test_git_merge_commit_and_main_cli_modes(self) -> None:
        self.assertEqual(subprocess.run([sys.executable, "-I", str(SCRIPT_PATH), "--help"], capture_output=True, text=True, check=False).returncode, 0)
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _build_synthetic_repo(repo)
            git = lambda *a: subprocess.check_output(["git", *a], cwd=repo, stderr=subprocess.DEVNULL, text=True).strip()  # noqa: E731
            for cmd in (("init", "-b", "main"), ("config", "user.email", "test@example.com"), ("config", "user.name", "Test"), ("add", "."), ("commit", "-m", "init"), ("checkout", "-b", "antigravity/v300-isolated")):
                git(*cmd)
            (repo / "src" / "code_mower" / "isolated.py").write_text("VALUE = 2\n", encoding="utf-8")
            git("commit", "-am", "edit")
            pr_sha = git("rev-parse", "HEAD")
            git("checkout", "main")
            git("merge", "--no-ff", "antigravity/v300-isolated", "-m", "merge-exact")
            sc_exact = classifier.classify_ci_scope("pull_request", "antigravity/v300-isolated", pr_sha, "main", repo)
            self.assertEqual((sc_exact.docs_only, sc_exact.run_board, sc_exact.run_graph_containment, sc_exact.run_release_rehearsal, sc_exact.exclude_test_prefixes), (False, False, False, False, ALL_PREFIXES))
            git("reset", "--hard", "HEAD~1")
            (repo / "README.md").write_text("main\n", encoding="utf-8")
            for cmd in (("add", "README.md"), ("commit", "-m", "main"), ("merge", "--no-ff", "antigravity/v300-isolated", "-m", "merge-behind")):
                git(*cmd)
            sc_behind = classifier.classify_ci_scope("pull_request", "antigravity/v300-isolated", pr_sha, "main", repo)
            self.assertEqual((sc_behind.docs_only, sc_behind.run_board, sc_behind.run_graph_containment, sc_behind.run_release_rehearsal, sc_behind.exclude_test_prefixes), (False, True, False, True, ALL_PREFIXES))
        full_lines = ["docs_only=false", "run_board=true", "run_graph_containment=true", "run_release_rehearsal=true", "exclude_test_prefixes="]
        for argv, expected in (([], ["docs_only=false"]), (["--all-outputs"], full_lines)):
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.dict("os.environ", {"EVENT_NAME": "schedule"}, clear=True), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                self.assertEqual(classifier.main(argv), 0)
            self.assertEqual(out.getvalue().splitlines(), expected)
        self.assertEqual(classifier.format_github_outputs(classifier.CIScope(False, False, False, False, ("../evil",), "bad")), full_lines)


if __name__ == "__main__":
    unittest.main()
