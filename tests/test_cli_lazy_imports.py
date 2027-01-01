"""Regression tests for lazy subcommand imports in ``code_mower.cli``."""

from __future__ import annotations

import ast
import importlib.util
import json
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from code_mower import cli

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"

DEFERRED_MODULES = (
    "code_mower.github_app",
    "code_mower.github_app.cli",
    "code_mower.doctor_fleet",
    "code_mower.upgrade",
    "code_mower.worker_service",
    "code_mower.devin_cli_audit_pr",
    "code_mower.claude_audit_pr",
    "code_mower.codex_audit_pr",
    "code_mower.mcp_server",
    "code_mower.provider_registry",
    "code_mower.providers",
)


class CliLazyImportsTests(unittest.TestCase):
    def _loaded_modules(self, snippet: str) -> set[str]:
        output = subprocess.check_output(
            [sys.executable, "-c", snippet],
            cwd=SRC_DIR,
            text=True,
        )
        return set(json.loads(output))

    def test_import_and_help_do_not_load_subcommand_modules(self) -> None:
        snippets = (
            "import json, sys, code_mower.cli; print(json.dumps(sorted(sys.modules)))",
            (
                "import contextlib, io, json, sys, code_mower.cli; buf = io.StringIO()\n"
                "with contextlib.redirect_stdout(buf): rc = code_mower.cli.main(['--help'])\n"
                "assert rc == 0 and 'Core commands:' in buf.getvalue()\n"
                "print(json.dumps(sorted(sys.modules)))"
            ),
            (
                "import contextlib, io, json, sys, code_mower.cli; buf = io.StringIO()\n"
                "with contextlib.redirect_stdout(buf): rc = code_mower.cli.main(['--help-all'])\n"
                "assert rc == 0 and 'Optional integrations' in buf.getvalue()\n"
                "print(json.dumps(sorted(sys.modules)))"
            ),
        )
        for idx, snippet in enumerate(snippets):
            with self.subTest(case=idx):
                loaded = self._loaded_modules(snippet)
                self.assertEqual([m for m in DEFERRED_MODULES if m in loaded], [])
                loaded_cm = {m for m in loaded if m == "code_mower" or m.startswith("code_mower.")}
                self.assertEqual(
                    loaded_cm,
                    {"code_mower", "code_mower.cli", "code_mower.integration_plugins"},
                )

    def test_lazy_attribute_resolution_and_missing_attribute(self) -> None:
        self.assertFalse(hasattr(cli, "code_mower_board"))
        self.assertEqual(cli.code_mower_replay.__name__, "code_mower.replay")
        self.assertEqual(cli.code_mower_github_app.__name__, "code_mower.github_app.cli")
        self.assertEqual(cli.code_mower_worker_service.__name__, "code_mower.worker_service")
        self.assertTrue(cli.REFERENCE_PROVIDERS)
        self.assertTrue(callable(cli.build_provider_model_env_report))
        self.assertFalse(hasattr(cli, "definitely_not_a_cli_attr"))
        with self.assertRaises(AttributeError):
            _ = cli.definitely_not_a_cli_attr

    def test_all_lazy_handlers_resolve_callable_entrypoints(self) -> None:
        tree = ast.parse((SRC_DIR / "code_mower" / "cli.py").read_text(encoding="utf-8"))
        lazy_calls = [
            (n.args[0].value, n.args[1].value if len(n.args) > 1 else "main")
            for n in ast.walk(tree)
            if isinstance(n, ast.Call)
            and isinstance(n.func, ast.Name)
            and n.func.id == "_make_lazy_handler"
            and n.args
            and isinstance(n.args[0], ast.Constant)
        ]
        self.assertGreaterEqual(len(lazy_calls), 40)
        for attr_name, entrypoint in lazy_calls:
            with self.subTest(attr_name=attr_name, entrypoint=entrypoint):
                self.assertTrue(callable(getattr(getattr(cli, attr_name), entrypoint)))

    def test_mock_patch_on_lazy_attributes_intercepts_dispatch_and_restores(self) -> None:
        fake_replay = SimpleNamespace(main=mock.Mock(return_value=17))
        with mock.patch("code_mower.cli.code_mower_replay", fake_replay):
            self.assertIs(cli.code_mower_replay, fake_replay)
            self.assertEqual(cli.main(["replay", "--last", "3", "--json"]), 17)
        fake_replay.main.assert_called_once_with(["--last", "3", "--json"])
        self.assertEqual(cli.code_mower_replay.__name__, "code_mower.replay")

        fake_worker = SimpleNamespace(main=mock.Mock(return_value=23))
        with mock.patch.object(cli, "code_mower_worker_service", fake_worker):
            self.assertEqual(cli.main(["worker", "status"]), 23)
        fake_worker.main.assert_called_once_with(["status"])
        self.assertEqual(cli.code_mower_worker_service.__name__, "code_mower.worker_service")

        with mock.patch("code_mower.cli.code_mower_replay.main", return_value=29) as patched_main:
            self.assertEqual(cli.main(["replay", "--last", "1"]), 29)
        patched_main.assert_called_once_with(["--last", "1"])

    def test_classify_ci_scope_parses_cli_non_opaquely(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "classify_ci_scope_check",
            REPO_ROOT / "scripts" / "classify_ci_scope.py",
        )
        assert spec is not None and spec.loader is not None
        classifier = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(classifier)
        dispatch = classifier._build_dynamic_dispatch(SRC_DIR)
        assert dispatch is not None
        imports, top_imports, prefixes, opaque = classifier._parse_module_imports(
            SRC_DIR / "code_mower" / "cli.py",
            "code_mower.cli",
            "code_mower",
            dispatch,
        )
        self.assertFalse(opaque)
        self.assertEqual(prefixes, set())
        self.assertNotIn("code_mower.board", imports)
        self.assertIn("code_mower.worker_service", imports)
        self.assertNotIn("code_mower.worker_service", top_imports)
        self.assertIn("code_mower.integration_plugins", top_imports)


if __name__ == "__main__":
    unittest.main()
