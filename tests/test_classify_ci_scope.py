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

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "classify_ci_scope.py"
SPEC = importlib.util.spec_from_file_location("classify_ci_scope", SCRIPT_PATH)
assert SPEC is not None and SPEC.loader is not None
classifier = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(classifier)

SHA, ZERO_SHA = "a" * 40, "0" * 40
ALL_PREFIXES = ("test_acp", "test_context_graph", "test_jira", "test_release_campaigns", "test_slack")


def _without(*excluded: str) -> tuple[str, ...]:
    return tuple(p for p in ALL_PREFIXES if p not in excluded)


def _raw_diff(*entries: tuple[str, str, str, str]) -> bytes:
    return b"".join(
        f":{old} {new} {ZERO_SHA if st == 'A' else SHA} {ZERO_SHA if st == 'D' else SHA} {st}\x00{path}\x00".encode("utf-8")
        for old, new, st, path in entries
    )


def _build_synthetic_repo(root: Path) -> None:
    for rel, content in {
        "src/code_mower/__init__.py": "",
        "src/code_mower/isolated.py": "VALUE = 1\n",
        "src/code_mower/jira_dep.py": "DEP = 1\n",
        "src/code_mower/jira_cloud.py": "from . import jira_dep\n",
        "src/code_mower/acp/__init__.py": "from .client import run\n",
        "src/code_mower/acp/client.py": "def run(): return 1\n",
        "src/code_mower/slack_ingress.py": "X = 1\n",
        "src/code_mower/context_graph.py": "G = 1\n",
        "src/code_mower/release_campaigns.py": "R = 1\n",
        "tests/test_acp_client.py": "from code_mower.acp import run\n",
        "tests/test_context_graph.py": "import code_mower.context_graph\n",
        "tests/test_jira_cloud.py": "from code_mower import jira_cloud\n",
        "tests/test_release_campaigns.py": "from code_mower import release_campaigns\n",
        "tests/test_slack_ingress.py": "from code_mower import slack_ingress\n",
    }.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")


class ClassifyCiScopeTests(unittest.TestCase):
    def _assert_full_run(self, scope: classifier.CIScope) -> None:
        self.assertEqual((scope.docs_only, scope.run_board, scope.run_graph_containment, scope.run_release_rehearsal), (False, True, True, True))
        self.assertEqual(scope.exclude_test_prefixes, ())

    def test_full_run_events_refs_and_errors_fail_closed(self) -> None:
        for event in ("push", "schedule", "workflow_dispatch", ""):
            self._assert_full_run(classifier.classify_ci_scope(event, "feat/x", SHA, "main"))
        for kwargs in (
            {"head_ref": "release/v3.0.0", "base_ref": "main"},
            {"head_ref": "feat/x", "base_ref": "release-3.0.0"},
            {"head_ref": "v3.0.0", "base_ref": "main"},
            {"head_ref": "feat/x", "base_ref": "main", "github_ref": "refs/tags/v3.0.0"},
            {"head_ref": "feat/x", "base_ref": "main", "github_ref_type": "tag", "github_ref_name": "v3.0.0"},
            {"head_ref": "feat/x", "base_ref": "main", "pr_head_sha": "bad-sha"},
        ):
            self._assert_full_run(classifier.classify_ci_scope(**{"event_name": "pull_request", "pr_head_sha": SHA, **kwargs}))
        with tempfile.TemporaryDirectory() as non_repo:
            self._assert_full_run(classifier.classify_ci_scope("pull_request", "feat/x", SHA, "main", Path(non_repo)))
        for bad_raw in (b"", b"no-nul", _raw_diff(("000000", "120000", "A", "src/code_mower/link.py")), _raw_diff(("100644", "100644", "M", "../escape.py"))):
            self._assert_full_run(classifier.classify_raw_diff_scope(bad_raw))

    def test_ast_reachability_excludes_only_unreached_optional_buckets(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _build_synthetic_repo(repo)
            isolated = classifier.classify_raw_diff_scope(_raw_diff(("100644", "100644", "M", "src/code_mower/isolated.py")), repo)
            self.assertEqual(
                classifier.format_github_outputs(isolated),
                ["docs_only=false", "run_board=false", "run_graph_containment=false", "run_release_rehearsal=false",
                 "exclude_test_prefixes=test_acp test_context_graph test_jira test_release_campaigns test_slack"],
            )
            self.assertEqual(classifier.classify_raw_diff_scope(_raw_diff(("100644", "100644", "M", "src/code_mower/jira_dep.py")), repo).exclude_test_prefixes, _without("test_jira"))
            self.assertEqual(classifier.classify_raw_diff_scope(_raw_diff(("100644", "100644", "M", "src/code_mower/acp/client.py")), repo).exclude_test_prefixes, _without("test_acp"))
            self.assertEqual(classifier.classify_raw_diff_scope(_raw_diff(("100644", "000000", "D", "src/code_mower/jira_dep.py")), repo).exclude_test_prefixes, _without("test_jira"))
            for path in ("src/code_mower/templates/slack/app-manifest.json", "pyproject.toml", "tests/fixtures/fake_acp_agent.py"):
                self.assertEqual(classifier.classify_raw_diff_scope(_raw_diff(("100644", "100644", "M", path)), repo).exclude_test_prefixes, (), msg=path)
            (repo / "tests" / "test_slack_ingress.py").write_text("import importlib\nimportlib.import_module(target)\n", encoding="utf-8")
            self.assertEqual(classifier.classify_raw_diff_scope(_raw_diff(("100644", "100644", "M", "src/code_mower/isolated.py")), repo).exclude_test_prefixes, _without("test_slack"))

    def test_area_jobs_docs_only_and_calibration_rehearsal(self) -> None:
        docs = classifier.classify_raw_diff_scope(_raw_diff(("100644", "100644", "M", "docs/guide.md")))
        self.assertEqual((docs.docs_only, docs.run_board, docs.run_graph_containment, docs.run_release_rehearsal), (True, False, False, False))
        for path, expected in (
            ("src/code_mower/board_service.py", (True, False, False)),
            ("scripts/qualify_board.py", (True, False, False)),
            ("src/code_mower/context_graph.py", (False, True, False)),
            ("scripts/rehearse_release.py", (False, False, True)),
            ("src/code_mower/calibration_suite.py", (False, False, True)),
            ("src/code_mower/templates/calibration-corpus.json", (False, False, True)),
            ("templates/calibration-corpus.json", (False, False, True)),
            ("src/code_mower/templates/slack/app-manifest.json", (False, False, True)),
            (".github/workflows/ci.yml", (True, True, True)),
            ("scripts/classify_ci_scope.py", (True, True, True)),
            ("pyproject.toml", (True, True, True)),
        ):
            with self.subTest(path=path):
                scope = classifier.classify_raw_diff_scope(_raw_diff(("100644", "100644", "M", path)))
                self.assertEqual((scope.docs_only, scope.run_board, scope.run_graph_containment, scope.run_release_rehearsal), (False, *expected))
                self.assertEqual(scope.exclude_test_prefixes, ())

    def test_git_merge_commit_and_main_cli_modes(self) -> None:
        self.assertEqual(subprocess.run([sys.executable, "-I", str(SCRIPT_PATH), "--help"], capture_output=True, text=True, check=False).returncode, 0)
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _build_synthetic_repo(repo)
            def git(*args: str) -> str:
                return subprocess.check_output(["git", *args], cwd=repo, stderr=subprocess.DEVNULL, text=True).strip()
            git("init", "-b", "main")
            git("config", "user.email", "test@example.com")
            git("config", "user.name", "Test")
            git("add", ".")
            git("commit", "-m", "init")
            git("checkout", "-b", "antigravity/v300-isolated")
            (repo / "src" / "code_mower" / "isolated.py").write_text("VALUE = 2\n", encoding="utf-8")
            git("commit", "-am", "edit")
            pr_sha = git("rev-parse", "HEAD")
            git("checkout", "main")
            (repo / "README.md").write_text("main\n", encoding="utf-8")
            git("add", "README.md")
            git("commit", "-m", "main")
            git("merge", "--no-ff", "antigravity/v300-isolated", "-m", "merge")
            scope = classifier.classify_ci_scope("pull_request", "antigravity/v300-isolated", pr_sha, "main", repo)
            self.assertEqual((scope.docs_only, scope.run_board, scope.run_graph_containment, scope.run_release_rehearsal), (False, False, False, False))
            self.assertEqual(scope.exclude_test_prefixes, ALL_PREFIXES)
        legacy_out, full_out, err = io.StringIO(), io.StringIO(), io.StringIO()
        with mock.patch.dict("os.environ", {"EVENT_NAME": "schedule"}, clear=True), contextlib.redirect_stdout(legacy_out), contextlib.redirect_stderr(err):
            self.assertEqual(classifier.main([]), 0)
        self.assertEqual(legacy_out.getvalue().splitlines(), ["docs_only=false"])
        with mock.patch.dict("os.environ", {"EVENT_NAME": "schedule"}, clear=True), contextlib.redirect_stdout(full_out), contextlib.redirect_stderr(err):
            self.assertEqual(classifier.main(["--all-outputs"]), 0)
        full_lines = ["docs_only=false", "run_board=true", "run_graph_containment=true", "run_release_rehearsal=true", "exclude_test_prefixes="]
        self.assertEqual(full_out.getvalue().splitlines(), full_lines)
        self.assertEqual(classifier.format_github_outputs(classifier.CIScope(False, False, False, False, ("../evil",), "bad")), full_lines)


if __name__ == "__main__":
    unittest.main()
