"""Execute staged artifacts against an isolated locally built/installed package."""
import ast
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

<<<<<<< HEAD
from code_mower import package
from lineage_producer_fixtures import ACCEPTED_BASELINE
=======
from lineage_producer_fixtures import ACCEPTED_BASELINE, AUTHORITY, TRANSPORT, comments, episode, target
from lineage_consumer_fixtures import policy, policy_text
from code_mower.audit_labeler_lib import lineage_identity
>>>>>>> 892a8576 (Purge legacy migration.py, package*.py, and package manifest)

ROOT = Path(__file__).resolve().parents[1]
BASE = "e818a3b639dfe903bdc16aff3674af98a5a08233"
# #1206 adds pure commit-trailer (`CODE_MOWER_BUILDER:<vendor>`) extraction and
# monotonic contributor-lane resolution to the pure contract, #1229 extends
# `extract_commit_builder_trailers()` across trailing standard git footer blocks,
# #1247 restricts matching strictly to the trailing trailer block (ignoring body
# prose), #1291 adds vendor-family-aware `admit()` parity, and #1632 adds
# fail-closed external non-LLM dependency bot (`external-bot`) provenance,
# preserving all prior handoff, continuation, and creation semantics verbatim.
CORE_HASH = "35a7dce7c29a88c8cc6a37171d2b4671eb374a90584df97611bf5d746c8798ab"


class ArtifactTests(unittest.TestCase):
    def accepted_baseline(self):
        baseline = ACCEPTED_BASELINE
        self.assertIsInstance(baseline, dict, 'Accepted baseline must be a complete mapping')
        self.assertEqual(set(baseline), {'accepted_base', 'modules', 'unchanged_files'},
                         'Accepted baseline fields are missing or unsupported')
        self.assertEqual(baseline['accepted_base'], BASE, 'Accepted baseline commit differs')
        modules = baseline['modules']
        self.assertIsInstance(modules, dict, 'Accepted module baseline must be a mapping')
        counts = {'src/code_mower/builder_runs.py': (29, 23),
                  'src/code_mower/lane_delivery.py': (33, 54),
                  'src/code_mower/lane_handoff.py': (9, 13)}
        self.assertEqual(set(modules), set(counts), 'Accepted module inventory differs')
        for path, (definition_count, live_count) in counts.items():
            module = modules[path]
            self.assertIsInstance(module, dict, f'{path}: malformed accepted module baseline')
            self.assertEqual(set(module), {'definitions', 'live_segments'},
                             f'{path}: accepted source-segment fields differ')
            self.assertIsInstance(module['definitions'], dict, f'{path}: definitions must be a mapping')
            self.assertEqual(len(module['definitions']), definition_count,
                             f'{path}: accepted definitions are missing or extra')
            self.assertIsInstance(module['live_segments'], list, f'{path}: live segments must be an ordered list')
            self.assertEqual(len(module['live_segments']), live_count,
                             f'{path}: accepted live segments are missing or extra')
            for name in module['definitions']:
                self.assertTrue(isinstance(name, str) and name.isidentifier(),
                                f'{path}: malformed accepted definition name')
            for digest in [*module['definitions'].values(), *module['live_segments']]:
                self.assertIsInstance(digest, str, f'{path}: accepted source digest must be text')
                self.assertRegex(digest, r'^[0-9a-f]{64}\Z', f'{path}: malformed accepted source digest')
        files = baseline['unchanged_files']
        self.assertIsInstance(files, dict, 'Accepted unchanged-file baseline must be a mapping')
        self.assertEqual(len(files), 16, 'Accepted unchanged-file inventory must contain all 16 files')
        for path, digest in files.items():
            self.assertIsInstance(path, str, 'Accepted file path must be text')
            self.assertIsInstance(digest, str, f'{path}: accepted file digest must be text')
            self.assertRegex(digest, r'^[0-9a-f]{64}\Z', f'{path}: malformed accepted file digest')
        serialized = (json.dumps(baseline, indent=2, sort_keys=True) + '\n').encode('utf-8')
        # PR #1003's integration work order (issuecomment-5708285589) accepts both
        # #951's CI qualification and #1004 / PR #1005's regenerated audit labelers.
        # #1014 additionally authorizes the exact release-workflow identity gate
        # documented beside the fixture. Issue #1073 removes the retired top-level
        # runner-template mirror; the authored package template remains unchanged.
        self.assertEqual(hashlib.sha256(serialized).hexdigest(),
                         'a0924fbf72f6d6c92b510f40eb76e61722f5086583bfe9127fba090cf3bb0114',
                         'Complete accepted baseline differs from the independently approved value')
        return baseline

    def module_source_hashes(self, path):
        source = (ROOT/path).read_bytes().decode('utf-8')
        lines = source.splitlines(keepends=True)
        definitions, live_segments = {}, []
        for node in ast.parse(source, filename=path).body:
            is_definition = isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            start = min([node.lineno, *(decorator.lineno for decorator in node.decorator_list)]) if is_definition else node.lineno
            segment = ''.join(lines[start - 1:node.end_lineno]).encode('utf-8')
            digest = hashlib.sha256(segment).hexdigest()
            if is_definition:
                self.assertNotIn(node.name, definitions, f'{path}: duplicate top-level definition {node.name}')
                definitions[node.name] = digest
            else:
                live_segments.append(digest)
        return definitions, live_segments

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        # Canonicalize once. The subprocess provenance assertions below compare a
        # resolved module path against this root, and macOS hands out temporary
        # directories under the /var -> /private/var symlink, so an unresolved
        # root would fail those assertions for the wrong reason.
        cls.root = Path(cls.tmp.name).resolve()
        cls.wheels = cls.root / "wheels"
        cls.installed = cls.root / "installed"
        supplied_wheel = os.environ.get("CODE_MOWER_QUALIFICATION_WHEEL")
        if supplied_wheel:
            wheel = Path(supplied_wheel)
            if not wheel.is_absolute() or not wheel.is_file() or wheel.suffix != ".whl":
                raise AssertionError("qualification requires an existing absolute wheel path")
        else:
            result = subprocess.run([sys.executable, "-m", "pip", "wheel", "--no-deps", "--wheel-dir", str(cls.wheels), str(ROOT)],
                                    cwd=ROOT, capture_output=True, text=True, timeout=120)
            if result.returncode:
                raise AssertionError(result.stdout + result.stderr)
            wheel, = cls.wheels.glob("*.whl")
        result = subprocess.run([sys.executable, "-m", "pip", "install", "--no-deps", "--no-compile", "--target", str(cls.installed), str(wheel)],
                                capture_output=True, text=True, timeout=60)
        if result.returncode:
            raise AssertionError(result.stdout + result.stderr)

    def test_manifest_package_core_and_existing_definition_parity(self):
        self.assertEqual(hashlib.sha256((ROOT/"src/code_mower/builder_lineage.py").read_bytes()).hexdigest(), CORE_HASH)
        for path, baseline in self.accepted_baseline()['modules'].items():
            definitions, live_segments = self.module_source_hashes(path)
            self.assertFalse(set(baseline['definitions']) - set(definitions),
                             f'{path}: missing accepted definitions: {sorted(set(baseline["definitions"]) - set(definitions))}')
            activated = {
                'src/code_mower/builder_runs.py': {'main'},
                'src/code_mower/lane_delivery.py': {'validate_handoff', 'main', '_add_handoff_parser', '_add_supervise_parser', '_handoff_main', '_supervise_main'},
                'src/code_mower/lane_handoff.py': {'lineage_handoff'},
            }
            for name, digest in baseline['definitions'].items():
                if name not in activated[path]:
                    self.assertEqual(definitions[name], digest, f'{path}: frozen definition changed: {name}')
            # Stage 3 activates main after the imported producer definitions.
            tree = ast.parse((ROOT/path).read_text())
            if path != 'src/code_mower/lane_handoff.py':
                self.assertIsInstance(tree.body[-1], ast.If)

    def test_installed_candidate_supervisor_and_public_readback_business(self):
        program = f'''
import sys, unittest
from pathlib import Path
sys.path = [p for p in sys.path if p != {str(ROOT/'src')!r}]
sys.meta_path = [finder for finder in sys.meta_path if '__editable__' not in str(finder)]
sys.path.insert(0, {str(self.installed)!r})
sys.path.insert(1, {str(ROOT/'tests')!r})
import code_mower.lane_delivery as delivery
assert Path(delivery.__file__).resolve().is_relative_to(Path({str(self.installed)!r}).resolve())
from test_lineage_consumer_activation import ProducerActivation
suite = unittest.TestSuite(ProducerActivation(name) for name in (
 'test_actual_entrypoint_takeover_continuation_then_third_writer',
 'test_public_readback_failure_keeps_post_but_no_labels_or_attribution'))
result = unittest.TextTestRunner().run(suite)
raise SystemExit(not result.wasSuccessful())
'''
        result = subprocess.run([sys.executable, '-I', '-c', program], cwd=self.root,
            capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout+result.stderr)
