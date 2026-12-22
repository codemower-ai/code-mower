"""Execute staged artifacts against an isolated locally built/installed package."""
import ast
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from urllib.parse import parse_qs, urlsplit

import yaml
from code_mower import init, package
from code_mower.config import load_config
from lineage_producer_fixtures import ACCEPTED_BASELINE, AUTHORITY, TRANSPORT, comments, episode, target
from lineage_consumer_fixtures import policy, policy_text
from code_mower.audit_labeler_lib import lineage_identity

ROOT = Path(__file__).resolve().parents[1]
BASE = "e818a3b639dfe903bdc16aff3674af98a5a08233"
# #1206 adds pure commit-trailer (`CODE_MOWER_BUILDER:<vendor>`) extraction and
# monotonic contributor-lane resolution to the pure contract, #1229 extends
# `extract_commit_builder_trailers()` across trailing standard git footer blocks,
# #1247 restricts matching strictly to the trailing trailer block (ignoring body
# prose), and #1291 adds vendor-family-aware `admit()` parity, so both mirrors
# move together to the digest below while preserving all prior handoff,
# continuation, and creation semantics verbatim.
CORE_HASH = "e0a0003bba601b64ddcfac887a6158e13af48eba21a5cc6b80445ef0b6f5cc5b"
ASSETS = ("workflows/builder-lineage-producer.yml.j2", "lanes/lineage-producer.sh")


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
        cls.bin = cls.root / "bin"
        cls.bin.mkdir()
        bootstrap = f'''
import datetime
import sys
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, {str(cls.installed)!r})
import code_mower.builder_lineage_producer as producer
assert Path(producer.__file__).resolve().is_relative_to(Path({str(cls.installed)!r}).resolve())
assert {str(ROOT / 'src')!r} not in sys.path
class Clock(datetime.datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 1, 1, tzinfo=tz)
with patch('datetime.datetime', Clock):
    exec(compile(sys.stdin.read(), '<staged-artifact>', 'exec'))
'''
        wrapper = cls.bin / "python"
        wrapper.write_text("#!/bin/sh\nexec " + shlex.quote(sys.executable) + " -I -S -c " + shlex.quote(bootstrap) + "\n")
        wrapper.chmod(0o755)
        gh = cls.bin / "gh"
        gh_code = cls.bin / "gh_fixture.py"
        gh_code.write_text( '''
import base64, json, os, sys
from pathlib import Path
fixture = json.loads(Path(os.environ['FIXTURE']).read_text())
endpoint = sys.argv[2]
with Path(os.environ['EFFECTS']).open('a') as sink:
    sink.write(json.dumps(sys.argv[1:]) + '\\n')
assert sys.argv[1] == 'api' and len(sys.argv) == 3
mode = fixture['mode']
if '/git/trees/' in endpoint:
    raw = {'truncated': False, 'tree': [{'path': 'code-mower.yml', 'type': 'blob', 'sha': 'c' * 40}]}
elif '/git/blobs/' in endpoint:
    raw = {'encoding': 'base64', 'content': base64.b64encode(fixture['policy'].encode()).decode()}
elif '/commits?' in endpoint:
    page = int(endpoint.rsplit('page=', 1)[1])
    raw = [{'sha': fixture['pr']['head']['sha'], 'commit': {'message': 'fixture'}}] if page == 1 else []
elif '/pulls/' in endpoint:
    raw = fixture['pr']
    if mode == 'target-failed': sys.exit(1)
    if mode == 'target-null': raw = None
    if mode == 'branch-missing': del raw['head']['ref']
    if mode == 'branch-case': raw['head']['ref'] = raw['head']['ref'].lower()
    if mode == 'head-race':
        reads = sum(1 for line in Path(os.environ['EFFECTS']).read_text().splitlines()
                    if '/pulls/' in line and '/commits?' not in line)
        if reads > 1: raw['head']['sha'] = 'f' * 40
elif '/labels?' in endpoint:
    raw = [{'name': 'builder:codex'}]
    if mode == 'labels-failed': sys.exit(1)
    if mode == 'labels-null': raw = None
    if mode == 'labels-malformed': raw = [{'name': False}]
else:
    assert '/comments?' in endpoint
    page = int(endpoint.rsplit('page=', 1)[1])
    raw = fixture['comments'] if page == 1 else []
    if mode == 'history-failed': sys.exit(1)
    if mode == 'history-null': raw = None
    if mode == 'history-object': raw = {}
    if mode == 'history-mixed': raw = [None, {'user': None}]
    if mode == 'history-bad-body': raw = [{'body': None}]
    if mode == 'page-cap':
        raw = [{'id': page * 100 + index, 'body': 'ordinary',
                'user': {'login': 'fixture'}} for index in range(100)]
print(json.dumps(raw))
''')
        gh.write_text("#!/bin/sh\nexec " + shlex.quote(sys.executable) + " -I -S " + shlex.quote(str(gh_code)) + " \"$@\"\n")
        gh.chmod(0o755)

    def materialized(self, relative):
        # Render through the installed package too: post-publication replay
        # must not substitute even a checkout's rendering helper.
        program = """
import sys
from pathlib import Path
sys.meta_path = [f for f in sys.meta_path if '__editable__' not in str(f)]
sys.path.insert(0, sys.argv[1])
from code_mower import init
assert Path(init.__file__).resolve().is_relative_to(Path(sys.argv[1]).resolve())
source = Path(sys.argv[1]) / 'code_mower/templates' / sys.argv[2]
print(init._render_workflow_template(source.read_text(), {}), end='')
"""
        result = subprocess.run([sys.executable, '-I', '-c', program,
                                 str(self.installed), relative], cwd=self.root,
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_real_rendered_workflow_and_runner_failure_rows(self):
        workflow = yaml.safe_load(self.materialized(ASSETS[0]))
        self.assertEqual(set(workflow["permissions"].values()), {"read"})
        body = workflow["jobs"]["attribute"]["steps"][-1]["run"]
        scripts = [body, self.materialized(ASSETS[1])]
        for index, script in enumerate(scripts):
            for mode in ("success", "target-failed", "target-null", "branch-missing", "branch-case",
                         "labels-failed", "labels-null", "labels-malformed", "history-failed", "history-null",
                         "history-object", "history-mixed", "history-bad-body", "page-cap", "head-race",
                         "no-authority", "policy-denied"):
                with self.subTest(artifact=index, mode=mode):
                    case = self.root / f"case-{index}-{mode}"
                    case.mkdir()
                    fixture = case / "fixture.json"
                    observed = target()
                    roles = policy()
                    if mode == "policy-denied":
                        roles["role_policy"] = {"claude": {"builder": {"enabled": False}}}
                    fixture.write_text(json.dumps({"mode": mode, "policy": policy_text(roles), "comments": comments([episode()]),
                        "pr": {"state": "open", "number": 42, "base": {"repo": {"full_name": observed.repo}, "sha": BASE}, "labels": [{"name": "builder:codex"}],
                               "head": {"ref": observed.branch, "sha": observed.head_sha}, "user": {"login": "source-bot"}}}))
                    env = os.environ | {"PATH": str(self.bin) + os.pathsep + os.environ["PATH"],
                        "FIXTURE": str(fixture), "EFFECTS": str(case / "effects.jsonl"),
                        "LINEAGE_TARGET_JSON": json.dumps(observed.__dict__) if hasattr(observed, '__dict__') else json.dumps(
                            {"repo": observed.repo, "pr_number": observed.pr_number, "branch": observed.branch, "head_sha": observed.head_sha}),
                        "LINEAGE_POLICY_JSON": json.dumps({"base_sha": BASE, "identity": lineage_identity(roles).to_mapping(), "roles": roles}),
                        "LINEAGE_AUTHORITY_JSON": json.dumps([] if mode == "no-authority" else sorted(AUTHORITY.accounts)),
                        "LINEAGE_TRANSPORT_JSON": json.dumps(TRANSPORT.__dict__), "LINEAGE_OUTPUT": str(case/"event.json")}
                    result = subprocess.run(["bash", "-c", script], cwd=case, env=env,
                                            capture_output=True, text=True, timeout=30)
                    self.assertEqual(result.returncode == 0, mode == "success", result.stderr)
                    self.assertEqual((case/"event.json").exists(), mode == "success")
                    if mode == "success":
                        event = json.loads((case/"event.json").read_text())
                        self.assertEqual(event["dimensions"]["lineage"]["current_writer"], "claude")
                        self.assertEqual(event["tool"]["executor"], "claude_cli")
                        self.assertEqual(event["created_at"], "2026-01-01T00:00:00+00:00")
                    if mode == "page-cap":
                        effects = [json.loads(line) for line in (case/"effects.jsonl").read_text().splitlines()]
                        queries = [parse_qs(urlsplit(args[1]).query) for args in effects
                                   if args[0] == 'api' and urlsplit(args[1]).path.endswith('/comments')]
                        requested_pages = [query['page'] for query in queries]
                        self.assertEqual(requested_pages, [[str(page)] for page in range(1, 10)])
                        self.assertNotIn(['10'], requested_pages)

    def test_manifest_package_core_and_existing_definition_parity(self):
        for asset in ASSETS:
            self.assertEqual(
                (ROOT / "src/code_mower/templates" / asset).read_bytes(),
                (self.installed / "code_mower/templates" / asset).read_bytes(),
            )
        for path in ("src/code_mower/builder_lineage.py", "tools/builder_lineage.py"):
            self.assertEqual(hashlib.sha256((ROOT/path).read_bytes()).hexdigest(), CORE_HASH)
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

        expected = package.committed_package_manifest_text(package.generate_committed_package_manifest(ROOT))
        self.assertEqual(expected, (ROOT/"code-mower-package-manifest.json").read_text())

    def test_default_init_emits_activation_with_standalone_pure_helper(self):
        config = load_config(ROOT / "src/code_mower/templates/code-mower.example.yml")
        plan = init.render_init_plan(config, package_mode=True, repo_root=None)
        output = self.root / "default-init"
        init.apply_init_plan(plan, output, source_root=ROOT)
        all_paths = [p.relative_to(output).as_posix() for p in output.rglob('*') if p.is_file()]
        self.assertIn('.github/workflows/builder-lineage-producer.yml', all_paths)
        self.assertIn('tools/lanes/lineage-producer.sh', all_paths)
        # Existing live inputs match the accepted baseline, including explicitly
        # approved workflow updates documented alongside the fixture.
        retired_legacy_workflows = {
            '.github/workflows/claude-audit-labeler.yml', '.github/workflows/claude-clear-stale.yml',
            '.github/workflows/code-mower-agent-pr-labeler.yml', '.github/workflows/code-mower-fix-round-dispatch.yml',
            '.github/workflows/code-mower-gate-reusable.yml', '.github/workflows/code-mower-gate.yml',
            '.github/workflows/code-mower-pr-ops-reusable.yml', '.github/workflows/codex-audit-labeler.yml',
            '.github/workflows/codex-clear-stale.yml', '.github/workflows/dispatch-lanes.yml',
            '.github/workflows/lane-mac-runner.yml', '.github/workflows/local-audit-publication.yml',
            '.github/workflows/local-audit-request.yml', '.github/workflows/local-cli-audit.yml',
        }
        paths = ['src/code_mower/init.py', 'tools/lanes/run_mac_lane.sh',
                 'src/code_mower/templates/lanes/run_mac_lane.sh']
        paths.extend(rel for p in (ROOT/'.github/workflows').glob('*')
                     if (rel := p.relative_to(ROOT).as_posix()) not in retired_legacy_workflows)
        baseline = self.accepted_baseline()['unchanged_files']
        # #1022 explicitly adds verified local-audit publication and updates its
        # labeler/runner consumers. Preserve the accepted lineage baseline itself;
        # test_audit_publication.py owns these successor workflows and their parity.
        publication_workflows = {
            '.github/workflows/local-audit-publication.yml',
            '.github/workflows/local-audit-request.yml',
            '.github/workflows/claude-audit-labeler.yml',
            '.github/workflows/codex-audit-labeler.yml',
            '.github/workflows/local-cli-audit.yml',
        }
        # #1027 adds the immutable candidate and installed-wheel CI rehearsal,
        # and makes publication consume the retained pair. test_release_v150.py
        # owns this successor contract; keep the historical baseline untouched.
        release_workflows = {
            '.github/workflows/release-candidate.yml',
            '.github/workflows/release.yml',
            '.github/workflows/ci.yml',
        }
        # #1132 updates the local-audit clear-stale workflows to dispatch
        # code-mower-local-review after requeuing. test_clear_stale.py owns
        # this successor contract; keep the historical baseline untouched.
        clear_stale_workflows = {
            '.github/workflows/claude-clear-stale.yml',
            '.github/workflows/codex-clear-stale.yml',
        }
        # #1264 updates code-mower-agent-pr-labeler.yml to match existing
        # builder:* labels with author-exclusion and add-before-remove ordering.
        # Keep the historical baseline untouched.
        agent_pr_labeler_workflows = {
            '.github/workflows/code-mower-agent-pr-labeler.yml',
        }
        # Consolidates Dependabot GitHub Actions pin updates (#1111, #1112,
        # #1123, #1124), pinning cloud-dogfood.yml to actions/setup-python
        # v7.1.0 by commit SHA; keep the historical baseline untouched.
        actions_pin_workflows = {
            '.github/workflows/cloud-dogfood.yml',
        }
        # Non-blocking Antigravity shadow audit telemetry workflow;
        # test_antigravity_shadow_workflow.py owns its contract.
        shadow_audit_workflows = {
            '.github/workflows/antigravity-shadow-audit.yml',
        }
        # Scheduled + manual calibration bench workflow;
        # test_calibration_bench_cli.py owns its contract.
        calibration_bench_workflows = {
            '.github/workflows/calibration-bench.yml',
        }
        self.assertCountEqual(paths, (set(baseline) | {
            '.github/workflows/local-audit-publication.yml',
            '.github/workflows/local-audit-request.yml',
            '.github/workflows/release-candidate.yml',
            '.github/workflows/code-mower-gate-reusable.yml',
            '.github/workflows/code-mower-pr-ops-reusable.yml',
            '.github/workflows/antigravity-shadow-audit.yml',
            '.github/workflows/calibration-bench.yml',
        }) - retired_legacy_workflows, 'Actual init/runner/workflow inventory differs from accepted baseline, #1022, #1027 and #1208')
        activated = {'src/code_mower/init.py', 'tools/lanes/run_mac_lane.sh',
            'src/code_mower/templates/lanes/run_mac_lane.sh',
            '.github/workflows/code-mower-gate.yml',
            '.github/workflows/code-mower-gate-reusable.yml',
            '.github/workflows/code-mower-pr-ops-reusable.yml'} | publication_workflows | release_workflows | clear_stale_workflows | agent_pr_labeler_workflows | actions_pin_workflows | shadow_audit_workflows | calibration_bench_workflows
        for path in paths:
            if path not in activated:
                content = (ROOT/path).read_bytes()
                self.assertEqual(hashlib.sha256(content).hexdigest(), baseline[path],
                                 f'{path}: frozen accepted file bytes differ')
        # Normal init emits the pure tools helper, not the package delivery modules.
        helper = output/'tools/builder_lineage.py'
        self.assertTrue(helper.is_file())
        program = '''
import importlib.util
import sys
from pathlib import Path
assert importlib.util.find_spec('code_mower') is None
emitted = Path.cwd()/'tools/builder_lineage.py'
sys.path.insert(0, str(emitted.parent))
import builder_lineage
assert Path(builder_lineage.__file__).resolve() == emitted.resolve()
assert 'builder_lineage_producer' not in sys.modules
assert 'code_mower.builder_lineage_producer' not in sys.modules
assert 'code_mower' not in sys.modules
assert importlib.util.find_spec('code_mower') is None
assert importlib.util.find_spec('builder_lineage_producer') is None
assert not (emitted.parent/'builder_lineage_producer.py').exists()
assert not (Path.cwd()/'src/code_mower/builder_lineage_producer.py').exists()
'''
        result = subprocess.run([sys.executable, '-I', '-S', '-c', program], cwd=output,
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_published_140_refuses_emitted_artifact_before_any_effect(self):
        """#915 closeout must replace this refusal with installed published 1.4.1
        takeover/continuation/third-writer/readback plus consumer admission evidence.
        Source merge alone does not qualify installed release activation.
        """
        legacy = self.root/'legacy-140'
        result = subprocess.run([sys.executable, '-m', 'pip', 'install', '--no-deps', '--no-compile',
            '--target', str(legacy), 'code-mower==1.4.0'], capture_output=True, text=True, timeout=90)
        self.assertEqual(result.returncode, 0, result.stderr)
        import importlib.metadata
        distributions = list(importlib.metadata.distributions(path=[str(legacy)]))
        self.assertEqual([(d.metadata['Name'], d.version) for d in distributions], [('code-mower', '1.4.0')])
        legacy_bin = self.root/'legacy-bin'
        legacy_bin.mkdir()
        bootstrap = f'''
import sys
from pathlib import Path
sys.path.insert(0, {str(legacy)!r})
import code_mower
assert Path(code_mower.__file__).resolve().is_relative_to(Path({str(legacy)!r}).resolve())
assert {str(ROOT/'src')!r} not in sys.path
exec(compile(sys.stdin.read(), '<emitted-installed-artifact>', 'exec'))
'''
        wrapper = legacy_bin/'python'
        wrapper.write_text('#!/bin/sh\nexec '+shlex.quote(sys.executable)+' -I -S -c '+shlex.quote(bootstrap)+'\n')
        wrapper.chmod(0o755)
        effects = self.root/'legacy-effects'
        gh = legacy_bin/'gh'
        gh.write_text('#!/bin/sh\nprintf effect >> '+shlex.quote(str(effects))+'\nexit 99\n')
        gh.chmod(0o755)
        output = self.root/'legacy-event.json'
        workflow = yaml.safe_load(self.materialized(ASSETS[0]))
        for script in (workflow['jobs']['attribute']['steps'][-1]['run'], self.materialized(ASSETS[1])):
            result = subprocess.run(['bash', '-c', script], cwd=self.root,
                env=os.environ | {'PATH': str(legacy_bin)+os.pathsep+os.environ['PATH'], 'LINEAGE_OUTPUT': str(output)},
                capture_output=True, text=True, timeout=15)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('unsupported installed lineage capability', result.stderr.lower())
            self.assertFalse(effects.exists())
            self.assertFalse(output.exists())
        lane_wrapper = legacy_bin/'lane-delivery'
        launcher = f"import sys; sys.path.insert(0, {str(legacy)!r}); from code_mower.lane_delivery import main; raise SystemExit(main())"
        lane_wrapper.write_text('#!/bin/sh\nexec '+shlex.quote(sys.executable)+' -I -c '+shlex.quote(launcher)+' "$@"\n')
        lane_wrapper.chmod(0o755)
        from lineage_consumer_fixtures import fixture_shell_env
        runner_env = os.environ | fixture_shell_env(legacy_bin) | {
            'PATH': str(legacy_bin)+os.pathsep+os.environ['PATH'],
            'CODE_MOWER_LANE_DELIVERY_CMD': str(lane_wrapper)}
        result = subprocess.run(['bash', str(ROOT/'tools/lanes/run_mac_lane.sh'),
            '--lane', 'codex', '--repo', 'owner/repo', '--target', 'pr:42', '--max-minutes', '1'],
            cwd=self.root, env=runner_env, capture_output=True, text=True, timeout=15)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('unsupported installed lineage capability', result.stderr.lower())
        self.assertFalse(effects.exists())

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
