import ast
import subprocess
import sys
import unittest
from contextlib import redirect_stderr
from dataclasses import FrozenInstanceError, replace
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from code_mower import cli, integration_plugins as plugins

TARGETS = {
    "slack": ("slack", "slack_setup", "code_mower_slack"),
    "tracker": ("jira", "jira_mutations", "code_mower_jira_mutations"),
    "context-graph": ("graphify", "context_graph_command", "context_graph_command"),
    "context-packs": ("graphify", "code_mower_context_packs", "code_mower_context_packs"),
    "cloud": ("campaigns", "cloud", "code_mower_cloud"),
    "calibration": ("campaigns", "code_mower_calibration", "code_mower_calibration"),
    "release": ("campaigns", "release_qualify", "code_mower_release_qualify"),
    "builder-experiment": ("campaigns", "builder_experiment", "code_mower_builder_experiment"),
    "telemetry": ("campaigns", "code_mower_telemetry", "code_mower_telemetry"),
    "productivity": ("campaigns", "productivity_report", "code_mower_productivity_report"),
    "reviewer-metrics": ("campaigns", "reviewer_metrics", "reviewer_metrics"),
}


class IntegrationPluginTests(unittest.TestCase):
    def test_registry_contract(self):
        self.assertIs(plugins.LEGACY_LOCAL_DAEMON_ASSUMPTIONS_RETIRED, True)
        specs = plugins.list_integration_plugins()
        self.assertIs(specs, plugins.INTEGRATION_PLUGINS)
        self.assertEqual(tuple(p.name for p in specs), ("slack", "jira", "graphify", "campaigns"))
        self.assertEqual(tuple(c for p in specs for c in p.commands), tuple(TARGETS))
        self.assertIs(cli.OPTIONAL_INTEGRATION_COMMANDS, plugins.OPTIONAL_INTEGRATION_COMMANDS)
        self.assertEqual(cli.OPTIONAL_INTEGRATION_COMMANDS, tuple(TARGETS))
        self.assertTrue(TARGETS.keys() <= cli.COMMAND_HANDLERS.keys())
        for cmd, (family, module, _) in TARGETS.items():
            spec = plugins.resolve_plugin_for_command(cmd)
            self.assertEqual((spec.name, spec.optional_extra), (family, family))
            self.assertEqual(spec.target_for_command(cmd), (f"code_mower.{module}", "main"))
        self.assertIsNone(plugins.resolve_plugin_for_command("doctor"))
        self.assertRaises(KeyError, specs[0].target_for_command, "doctor")
        self.assertRaises(KeyError, plugins.load_integration_handler, "doctor")
        with self.assertRaises(FrozenInstanceError):
            specs[0].name = "other"

    def test_invalid_specs(self):
        spec = plugins.INTEGRATION_PLUGINS[0]
        target = ("slack", "module", "main")
        for field in ("name", "module_path", "entrypoint", "description", "optional_extra"):
            self.assertRaises(ValueError, replace, spec, **{field: " "})
        for commands in ((), ("",), ("a", "a"), ["a"], (None,)):
            self.assertRaises(ValueError, replace, spec, commands=commands)
        for targets in ((target, target), (("other", "a", "b"),), (target[:2],),
                        (("slack", "", "main"),), [target], (list(target),)):
            self.assertRaises(ValueError, replace, spec, command_targets=targets)

    def test_no_eager_imports(self):
        source = Path(cli.__file__)
        modules = {module for _, module, _ in TARGETS.values()}
        for node in ast.parse(source.read_text(encoding="utf-8")).body:
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [alias.name for alias in node.names]
                if isinstance(node, ast.ImportFrom) and node.module:
                    names.append(node.module)
                self.assertFalse(modules.intersection(name.split(".")[-1] for name in names))

        decoupled = {"slack_setup", "jira_mutations", "context_graph_command", "cloud",
                     "code_mower_calibration", "builder_experiment"}
        for name, excluded in (("integration_plugins", modules | {"cli"}), ("cli", decoupled)):
            script = f"import sys, code_mower.{name}; print(*sys.modules)"
            loaded = subprocess.check_output([sys.executable, "-c", script], text=True,
                                             cwd=source.parents[1]).split()
            self.assertFalse({f"code_mower.{m}" for m in excluded}.intersection(loaded), name)

    def test_lazy_dispatch_and_legacy_aliases(self):
        argv = ["show", "--json"]
        for cmd, (_, module, alias) in TARGETS.items():
            with self.subTest(cmd=cmd):
                with mock.patch.object(plugins, "importlib") as loader:
                    handler = loader.import_module.return_value.main
                    handler.return_value = 7
                    self.assertEqual(cli.main([cmd, *argv]), 7)
                    loader.import_module.assert_called_once_with(f"code_mower.{module}")
                    handler.assert_called_once_with(argv)
                target = getattr(cli, alias)
                self.assertEqual(target.__name__, f"code_mower.{module}")
                self.assertIs(plugins.load_integration_handler(cmd), target.main)
        self.assertFalse(hasattr(cli, "unknown_integration"))

    def test_unavailable_plugin(self):
        for result in (ModuleNotFoundError(), ImportError(), SimpleNamespace(), SimpleNamespace(main=3)):
            with self.subTest(result=result), mock.patch.object(plugins, "importlib") as loader:
                loader.import_module.side_effect = [result, result]
                with self.assertRaises(plugins.IntegrationPluginUnavailableError) as caught:
                    plugins.load_integration_handler("release")
                exc = caught.exception
                self.assertEqual((exc.plugin_name, exc.command, exc.module_path, exc.optional_extra),
                                 ("campaigns", "release", "code_mower.release_qualify", "campaigns"))
                with redirect_stderr(StringIO()) as err:
                    self.assertEqual(cli.main(["release"]), 1)
                self.assertEqual(err.getvalue(), f"error: {exc}\n")
