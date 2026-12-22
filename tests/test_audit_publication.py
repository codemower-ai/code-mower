"""Adversarial transport/publication and real consumer tests for local audits."""

from __future__ import annotations

import ast
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from functools import partial
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from code_mower import audit_publication as pub, audit_labeler_lib as lib
from code_mower import claude_audit_pr, codex_audit_pr, config, init, package
from code_mower import trailer_comment_labeler as labeler
from code_mower.builder_lineage import Chain, Episode, Target, render as render_lineage

ROOT = Path(__file__).resolve().parents[1]
STARTER_CONFIG = ROOT / "src/code_mower/templates/code-mower.example.yml"
REPO = "owner/repo"


def _materialize_starter_workflows(dest: Path) -> Path:
    init.apply_init_plan(init.render_init_plan(config.load_config(STARTER_CONFIG), package_mode=True), dest, source_root=ROOT)
    return dest


def _render_starter_workflow(rel_path: str) -> str:
    with tempfile.TemporaryDirectory() as tmp:
        return (_materialize_starter_workflows(Path(tmp)) / rel_path).read_text(encoding="utf-8")
HEAD = "b" * 40
SOURCE = "a" * 40
NOW = 1789698000
REPOSITORY = {"id": 1234, "full_name": REPO, "default_branch": "main"}


def artifact(lane="claude", verdict="PASS", **changes):
    return (
        dict(
            schema=pub.SCHEMA,
            repository_id=1234,
            pr_number=42,
            head_sha_start=HEAD,
            head_sha_end=HEAD,
            lane=lane,
            verdict=verdict,
            created_at=NOW,
            source_run_id=700,
            source_run_attempt=1,
            source_job_id=701,
        )
        | changes
    )


def run_for(value, *, terminal=False, comment_id=91, **changes):
    run = dict(
        id=800,
        path=pub.WORKFLOW,
        event="repository_dispatch",
        run_attempt=1,
        repository=REPOSITORY,
        head_repository=REPOSITORY,
        head_branch="main",
        head_sha=SOURCE,
        name=pub.WORKFLOW_NAME,
        display_title=pub.EVENT,
        status="completed" if terminal else "in_progress",
        conclusion="success" if terminal else None,
    )
    run["publication_jobs"] = [
        {
            "run_id": run["id"],
            "name": pub.receipt_name(value, comment_id),
            "status": "completed",
            "conclusion": "success",
        }
    ]
    return run | changes


def event_for(value):
    text = pub.canonical(value)
    return {
        "action": pub.EVENT,
        "repository": REPOSITORY,
        "client_payload": {
            "artifact": text,
            "digest": pub.digest(text),
            "pr_number": value["pr_number"],
        },
    }


def environment():
    return dict(
        GITHUB_EVENT_NAME="repository_dispatch",
        GITHUB_REF="refs/heads/main",
        GITHUB_WORKFLOW_REF=f"{REPO}/{pub.WORKFLOW}@refs/heads/main",
        GITHUB_SHA=SOURCE,
        GITHUB_RUN_ID="800",
        GITHUB_RUN_ATTEMPT="1",
        RUNNER_NAME="code-mower-audit-mac",
    )


def pull(value, *, builder=None):
    builder = builder or ("codex" if value["lane"] == "claude" else "claude")
    return dict(
        number=42,
        state="open",
        head={"sha": HEAD, "ref": f"{builder}/topic"},
        base={"sha": SOURCE, "repo": REPOSITORY},
        user={"login": "same-owner"},
        labels=[{"name": "builder:" + builder}, {"name": "needs-" + value["lane"] + "-audit"}],
    )


def source_for(value):
    return dict(
        id=value["source_run_id"],
        path=pub.SOURCE_WORKFLOW,
        event="repository_dispatch",
        run_attempt=1,
        head_sha=SOURCE,
        head_branch="main",
        repository=REPOSITORY,
        head_repository=REPOSITORY,
        pull_requests=[dict(number=42, base=dict(ref="main", repo=REPOSITORY))],
        jobs=[
            dict(
                id=value["source_job_id"],
                run_id=value["source_run_id"],
                run_attempt=value["source_run_attempt"],
                name=f"audit ({value['lane']})",
                runner_name="code-mower-audit-mac",
                status="in_progress",
                steps=[dict(name=pub.seal_name(value), status="completed", conclusion="success")],
            )
        ],
    )


class MemoryGitHub:
    repo = REPO

    def __init__(self, value=None):
        self.value = value or artifact()
        self.repository = deepcopy(REPOSITORY)
        self.run = run_for(self.value)
        self.source = source_for(self.value)
        self.pr = pull(self.value)
        self.comments = []
        self.runs = [self.run]
        self.writes = []
        self.pr_reads = 0
        self.move_at = None
        self.fail_patch = False
        self.dispatched = False
        self.auto_publish = False

    def request(self, path, *, method="GET", body=None):
        if method == "GET":
            if path == "":
                return deepcopy(self.repository)
            if path == "/pulls/42":
                self.pr_reads += 1
                if self.move_at == self.pr_reads:
                    self.pr["head"]["sha"] = "c" * 40
                return deepcopy(self.pr)
            if path == "/actions/runs/700":
                return deepcopy(self.source)
            if path.startswith("/contents/code-mower.yml?ref="):
                raise HTTPError(
                    "https://api.github.com" + path,
                    404,
                    "Not Found",
                    {},
                    BytesIO(b"{}"),
                )
            if path.startswith("/actions/runs/"):
                number = int(path.rsplit("/", 1)[1])
                return deepcopy(next((run for run in self.runs if run["id"] == number), self.run))
            raise AssertionError(path)
        self.writes.append((method, path, body))
        if path == "/dispatches":
            self.dispatched = True
            if self.auto_publish:
                pub.publish(
                    {
                        "action": pub.EVENT,
                        "repository": REPOSITORY,
                        "client_payload": body["client_payload"],
                    },
                    environment(),
                    self,
                    now=self.value["created_at"],
                )
                self.run.update(status="completed", conclusion="success")
            return None
        if method == "POST":
            comment = dict(
                id=91,
                user={"login": "github-actions[bot]"},
                body=body["body"],
                html_url=f"https://github.com/{REPO}/pull/42#issuecomment-91",
            )
            self.comments.append(comment)
            return deepcopy(comment)
        if method == "PATCH":
            if self.fail_patch and pub.MARKER in body["body"]:
                raise RuntimeError("fixture failure")
            self.comments[-1]["body"] = body["body"]
            return deepcopy(self.comments[-1])
        raise AssertionError((path, method))

    def pages(self, path, key=None):
        if path.startswith("/actions/workflows/"):
            return deepcopy(self.runs)
        if path.endswith("/attempts/1/jobs"):
            return deepcopy(self.source["jobs"])
        if path.endswith("/jobs"):
            number = int(path.split("/")[-2])
            return deepcopy(
                next((run for run in self.runs if run["id"] == number), self.run)[
                    "publication_jobs"
                ]
            )
        if path == "/issues/42/comments":
            return deepcopy(self.comments)
        raise AssertionError(path)


class DiagnosticTests(unittest.TestCase):
    PRIVATE = (
        "PRIVATE_SENTINEL fixture-token /private/submitted/path "
        "https://example.invalid/secret?token=fixture-token actor@example.invalid "
        "\n::error::forged diagnostic\x1b[31m"
    )

    def check_main(self, code, *, api=None, event=None, env=None, raw=None):
        api = api or MemoryGitHub()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            event_path, output_path = root / "private-event.json", root / "output"
            event_path.write_text(
                raw if raw is not None else json.dumps(event_for(api.value) if event is None else event)
            )
            stdout, stderr = StringIO(), StringIO()
            with (
                patch.dict(
                    os.environ,
                    environment() | {
                        "GITHUB_REPOSITORY": REPO,
                        "GH_TOKEN": "fixture-token",
                        "GITHUB_EVENT_PATH": str(event_path),
                        "GITHUB_OUTPUT": str(output_path),
                    } | (env or {}),
                    clear=True,
                ),
                patch.object(sys, "argv", ["audit_publication.py", "publish"]),
                patch.object(pub, "GitHub", return_value=api),
                patch.object(pub.time, "time", return_value=NOW),
                redirect_stdout(stdout),
                redirect_stderr(stderr),
            ):
                self.assertEqual(pub.main(), 1)
            self.assertEqual(stdout.getvalue(), "")
            self.assertEqual(stderr.getvalue(), f"Local audit publication refused [{code}].\n")
            self.assertFalse(output_path.exists())
        return api

    def test_every_refusal_has_a_literal_catalog_code(self):
        tree = ast.parse((ROOT / "src/code_mower/audit_publication.py").read_text())
        catalog = next(
            node.value for node in tree.body
            if isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "REFUSAL_CODES" for t in node.targets)
        )
        self.assertIsInstance(catalog, ast.Dict)
        for node in catalog.keys + catalog.values:
            self.assertIsInstance(node, ast.Constant)
            self.assertIs(type(node.value), str)
        codes = ast.literal_eval(catalog)
        self.assertEqual(codes, pub.REFUSAL_CODES)
        self.assertEqual(len(codes), len(catalog.keys))
        self.assertEqual(len(set(codes.values())), len(codes))
        for code in codes.values():
            self.assertRegex(code, r"^[A-Z][A-Z0-9_]{0,63}$")
            self.assertNotEqual(code, "INTERNAL_ERROR")

        reasons = set()
        for function in tree.body:
            if not isinstance(function, (ast.FunctionDef, ast.ClassDef)):
                continue
            for node in ast.walk(function):
                if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
                    continue
                if node.func.id not in ("require", "Refused"):
                    continue
                self.assertEqual(node.keywords, [])
                self.assertEqual(len(node.args), 2 if node.func.id == "require" else 1)
                reason = node.args[-1]
                if function.name == "require":
                    self.assertEqual(node.func.id, "Refused")
                    self.assertEqual(ast.dump(reason), ast.dump(ast.Name(id="reason", ctx=ast.Load())))
                else:
                    self.assertIsInstance(reason, ast.Constant, f"dynamic refusal at {node.lineno}")
                    self.assertIs(type(reason.value), str)
                    reasons.add(reason.value)
        self.assertEqual(reasons, set(codes))

    def test_diagnostic_boundary_only_selects_catalog_literals(self):
        # Pin the small output boundary: no str/repr/format of an exception,
        # traceback, payload access or new logging sink can slip into it.
        tree = ast.parse((ROOT / "src/code_mower/audit_publication.py").read_text())
        selector = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "refusal_code")
        expected = ast.parse('''
def refusal_code(error):
    if type(error) is Refused and len(error.args) == 1 and type(error.args[0]) is str:
        return REFUSAL_CODES.get(error.args[0], "INTERNAL_ERROR")
    return "INTERNAL_ERROR"
''').body[0]
        self.assertEqual(
            [ast.dump(n) for n in selector.body[1:]],
            [ast.dump(n) for n in expected.body],
        )
        main = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "main")
        self.assertEqual(len(main.body), 1)
        self.assertIsInstance(main.body[0], ast.Try)
        self.assertEqual(main.body[0].orelse, [])
        self.assertEqual(main.body[0].finalbody, [])
        expected_handler = ast.parse('''
try:
    pass
except Exception as error:
    print(f"Local audit publication refused [{refusal_code(error)}].", file=sys.stderr)
    return 1
''').body[0].handlers
        self.assertEqual(
            [ast.dump(n) for n in main.body[0].handlers],
            [ast.dump(n) for n in expected_handler],
        )
        prints = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "print"]
        self.assertEqual(len(prints), 1)

    def test_every_allowlisted_reason_emits_only_its_stable_code(self):
        for reason, code in pub.REFUSAL_CODES.items():
            with self.subTest(code=code), patch.object(pub, "publish", side_effect=pub.Refused(reason)):
                api = self.check_main(code)
                self.assertEqual(api.writes, [])

    def test_dynamic_reasons_objects_and_subclasses_remain_internal(self):
        def forbidden(*args, **kwargs):
            self.fail("diagnostic evaluated an untrusted exception or reason")

        class HostileReason:
            __str__ = __repr__ = __eq__ = __hash__ = forbidden

        class HostileString(str):
            __str__ = __repr__ = __eq__ = __hash__ = forbidden

        class HostileRefused(pub.Refused):
            __getattribute__ = __str__ = __repr__ = forbidden

        reasons = [
            (), (self.PRIVATE,), ("invalid JSON", self.PRIVATE),
            (None,), (42,), ([self.PRIVATE],), ({"invalid JSON": self.PRIVATE},),
            (self.PRIVATE.encode(),), (HostileReason(),), (HostileString("invalid JSON"),),
        ]
        reasons.extend((reason + self.PRIVATE,) for reason in pub.REFUSAL_CODES)
        errors = [pub.Refused(*args) for args in reasons]
        errors.append(HostileRefused("invalid JSON"))
        for index, error in enumerate(errors):
            with self.subTest(index=index), patch.object(pub, "publish", side_effect=error):
                self.check_main("INTERNAL_ERROR")
        with (
            patch.object(pub.Refused, "__str__", forbidden),
            patch.object(pub, "publish", side_effect=pub.Refused("invalid JSON")),
        ):
            self.check_main("INVALID_JSON")

    def test_non_refused_exceptions_never_disclose_text_even_when_allowlisted(self):
        for error in (
            ValueError("invalid JSON"), RuntimeError(self.PRIVATE), KeyError(self.PRIVATE),
            OSError(13, self.PRIVATE, "/private/submitted/path"),
            HTTPError("https://example.invalid/secret", 403, self.PRIVATE, {}, BytesIO(self.PRIVATE.encode())),
            UnicodeDecodeError("utf-8", self.PRIVATE.encode(), 0, 1, self.PRIVATE),
        ):
            if isinstance(error, HTTPError):
                self.addCleanup(error.close)
            with self.subTest(kind=type(error).__name__), patch.object(pub, "publish", side_effect=error):
                self.check_main("INTERNAL_ERROR")

    def test_standalone_helper_reports_safe_codes_without_site_packages(self):
        with tempfile.TemporaryDirectory() as tmp:
            event_path = Path(tmp) / "private-event.json"
            env = os.environ | {
                "GITHUB_REPOSITORY": REPO,
                "GH_TOKEN": "fixture-token",
                "GITHUB_EVENT_NAME": "repository_dispatch",
                "GITHUB_EVENT_PATH": str(event_path),
            }
            for raw, code in (
                (self.PRIVATE, "INVALID_JSON"),
                (json.dumps({"action": self.PRIVATE}), "WRONG_DISPATCH_EVENT"),
                ("[]", "INTERNAL_ERROR"),
            ):
                with self.subTest(code=code):
                    event_path.write_text(raw)
                    result = subprocess.run(
                        [sys.executable, "-I", "-S", str(ROOT / "tools/audit_publication.py"), "publish"],
                        env=env, capture_output=True, text=True, timeout=15,
                    )
                    self.assertEqual(result.returncode, 1)
                    self.assertEqual(result.stdout, "")
                    self.assertEqual(result.stderr, f"Local audit publication refused [{code}].\n")

    def test_real_publisher_refusals_hide_payloads_and_environment(self):
        event = event_for(artifact())
        cases = [
            ({"event": event | {"action": self.PRIVATE}}, "WRONG_DISPATCH_EVENT"),
            ({"event": event | {"client_payload": {"private": self.PRIVATE}}}, "INVALID_DISPATCH_SCHEMA"),
            ({"event": event | {"client_payload": event["client_payload"] | {"artifact": self.PRIVATE}}}, "INVALID_JSON"),
            ({"event": event | {"client_payload": event["client_payload"] | {"digest": self.PRIVATE}}}, "PUBLICATION_DIGEST_MISMATCH"),
            ({"event": event_for(artifact(lane=self.PRIVATE))}, "UNSUPPORTED_REVIEWER_LANE"),
            ({"event": event_for(artifact(head_sha_start=self.PRIVATE))}, "AUDIT_HEAD_CHANGED"),
            ({"env": {"GITHUB_WORKFLOW_REF": self.PRIVATE}}, "WRONG_WORKFLOW_REF_ATTEMPT"),
            ({"env": {"GITHUB_EVENT_PATH": "/nonexistent/private-event.json"}}, "INTERNAL_ERROR"),
            ({"raw": "[" * (pub.MAX_EVENT_BYTES + 1)}, "INPUT_SIZE_LIMIT"),
            ({"raw": self.PRIVATE}, "INVALID_JSON"),
            ({"raw": "[]"}, "INTERNAL_ERROR"),
        ]
        for kwargs, code in cases:
            with self.subTest(code=code):
                self.assertEqual(self.check_main(code, **kwargs).writes, [])
        for key, code in (("path", "UNTRUSTED_WORKFLOW_EVENT"), ("name", "UNTRUSTED_WORKFLOW_NAME")):
            api = MemoryGitHub()
            api.run[key] = self.PRIVATE
            self.assertEqual(self.check_main(code, api=api).writes, [])
        api = MemoryGitHub()
        with patch.object(api, "request", return_value={"private": self.PRIVATE}):
            self.check_main("WRONG_DISPATCH_REPOSITORY", api=api)
        self.assertEqual(api.writes, [])

    def test_cleanup_still_runs_before_bounded_failure(self):
        api = MemoryGitHub()
        api.move_at = 2
        self.check_main("PR_TARGET_HEAD_CHANGED", api=api)
        self.assertEqual([method for method, _, _ in api.writes], ["POST", "PATCH"])
        self.assertIn("Publication failed closed.", api.comments[0]["body"])
        self.assertNotIn(pub.MARKER, api.comments[0]["body"])
        api = MemoryGitHub()
        api.fail_patch = True
        self.check_main("INTERNAL_ERROR", api=api)
        self.assertEqual([method for method, _, _ in api.writes], ["POST", "PATCH", "PATCH"])
        self.assertIn("Publication failed closed.", api.comments[0]["body"])
        self.assertNotIn(pub.MARKER, api.comments[0]["body"])


class ContractTests(unittest.TestCase):
    def test_review_request_validates_live_target_before_provider_work(self):
        api = MemoryGitHub()
        api.pr["head"]["repo"] = REPOSITORY
        api.pr["base"]["ref"] = "main"
        env = environment() | {
            "GITHUB_WORKFLOW_REF": f"{REPO}/{pub.SOURCE_WORKFLOW}@refs/heads/main"
        }
        event = dict(
            action="code-mower-local-review",
            repository=REPOSITORY,
            client_payload=dict(pr_number=42, head_sha=HEAD),
        )
        self.assertEqual(pub.prepare_review(event, env, api), event["client_payload"])
        for changes in (
            {"pr_number": True},
            {"pr_number": "42"},
            {"head_sha": "c" * 40},
            {"head_sha": "short"},
            {"raw_output": "PRIVATE"},
        ):
            with self.subTest(changes=changes), self.assertRaises(pub.Refused):
                pub.prepare_review(
                    event | {"client_payload": event["client_payload"] | changes}, env, api
                )
        for changes in (
            {"GITHUB_REF": "refs/heads/evil"},
            {"GITHUB_RUN_ATTEMPT": "2"},
            {"GITHUB_EVENT_NAME": "workflow_dispatch"},
        ):
            with self.subTest(changes=changes), self.assertRaises(pub.Refused):
                pub.prepare_review(event, env | changes, api)
        api.pr["head"]["repo"] = {"id": 999}
        with self.assertRaises(pub.Refused):
            pub.prepare_review(event, env, api)
        self.assertEqual(api.writes, [])

    def test_prepare_review_enforces_configured_local_audit_lanes(self):
        def make_api():
            api = MemoryGitHub()
            api.pr["head"]["repo"] = REPOSITORY
            api.pr["base"]["ref"] = "main"
            return api

        base_env = environment() | {
            "GITHUB_WORKFLOW_REF": f"{REPO}/{pub.SOURCE_WORKFLOW}@refs/heads/main",
        }
        configured_json = json.dumps(
            [{"lane": "codex"}, {"lane": "claude"}, {"lane": "devin_cli"}]
        )
        base_event = dict(
            action="code-mower-local-review",
            repository=REPOSITORY,
            client_payload=dict(pr_number=42, head_sha=HEAD),
        )

        # Configured lanes pass, as do empty/omitted lane (all-lanes requests).
        for lane_patch in (
            {},
            {"lane": ""},
            {"lane": "codex"},
            {"lane": "claude"},
        ):
            with self.subTest(configured_pass=lane_patch):
                api = make_api()
                payload = base_event["client_payload"] | lane_patch
                result = pub.prepare_review(
                    base_event | {"client_payload": payload},
                    base_env | {"LOCAL_AUDIT_LANES_JSON": configured_json},
                    api,
                )
                self.assertEqual(result, payload)
                self.assertEqual(api.pr_reads, 1)

        # Empty configured list still allows all-lanes requests, but rejects any specific lane.
        self.assertEqual(
            pub.prepare_review(
                base_event | {"client_payload": base_event["client_payload"] | {"lane": ""}},
                base_env | {"LOCAL_AUDIT_LANES_JSON": "[]"},
                make_api(),
            ),
            base_event["client_payload"] | {"lane": ""},
        )

        # Globally supported but unconfigured lanes fail closed before fetching the PR.
        for lanes_json, requested in (
            (configured_json, "antigravity_cli"),
            (json.dumps([{"lane": "codex"}]), "claude"),
            ("[]", "codex"),
        ):
            with self.subTest(unconfigured=(lanes_json, requested)):
                api = make_api()
                with self.assertRaises(pub.Refused) as ctx:
                    pub.prepare_review(
                        base_event | {"client_payload": base_event["client_payload"] | {"lane": requested}},
                        base_env | {"LOCAL_AUDIT_LANES_JSON": lanes_json},
                        api,
                    )
                self.assertEqual(pub.refusal_code(ctx.exception), "UNCONFIGURED_REVIEWER_LANE")
                self.assertEqual(api.pr_reads, 0)

        # Malformed LOCAL_AUDIT_LANES_JSON fails closed even for empty/omitted lane requests.
        malformed_cases = (
            "",
            "{not-json",
            "{}",
            '["codex"]',
            "[{}]",
            '[{"lane": ""}]',
            '[{"lane": " codex"}]',
            '[{"lane": 123}]',
            '[{"lane": true}]',
            '[{"lane": "codex", "lane": "claude"}]',
            "[" + ",".join(['{"lane":"codex"}'] * 10000) + "]",
        )
        for bad_json in malformed_cases:
            for lane_patch in ({}, {"lane": ""}, {"lane": "codex"}):
                with self.subTest(malformed=bad_json[:32], lane=lane_patch):
                    api = make_api()
                    with self.assertRaises(pub.Refused) as ctx:
                        pub.prepare_review(
                            base_event | {"client_payload": base_event["client_payload"] | lane_patch},
                            base_env | {"LOCAL_AUDIT_LANES_JSON": bad_json},
                            api,
                        )
                    self.assertEqual(
                        pub.refusal_code(ctx.exception),
                        "INVALID_LOCAL_AUDIT_LANES_CONFIG",
                    )
                    self.assertEqual(api.pr_reads, 0)

        # CLI main() emits stable refusal codes and writes nothing to GITHUB_OUTPUT.
        for lanes_json, requested, expected_code in (
            (configured_json, "antigravity_cli", "UNCONFIGURED_REVIEWER_LANE"),
            ("{bad", "codex", "INVALID_LOCAL_AUDIT_LANES_CONFIG"),
        ):
            with self.subTest(cli_code=expected_code), tempfile.TemporaryDirectory() as tmp:
                event_path = Path(tmp) / "event.json"
                output_path = Path(tmp) / "output.txt"
                event_path.write_text(
                    json.dumps(
                        base_event
                        | {"client_payload": base_event["client_payload"] | {"lane": requested}}
                    ),
                    encoding="utf-8",
                )
                stdout, stderr = StringIO(), StringIO()
                with (
                    patch.dict(
                        os.environ,
                        base_env
                        | {
                            "GITHUB_REPOSITORY": REPO,
                            "GH_TOKEN": "fixture-token",
                            "GITHUB_EVENT_PATH": str(event_path),
                            "GITHUB_OUTPUT": str(output_path),
                            "LOCAL_AUDIT_LANES_JSON": lanes_json,
                        },
                        clear=True,
                    ),
                    patch.object(sys, "argv", ["audit_publication.py", "prepare-review"]),
                    patch.object(pub, "GitHub", return_value=make_api()),
                    redirect_stdout(stdout),
                    redirect_stderr(stderr),
                ):
                    self.assertEqual(pub.main(), 1)
                self.assertEqual(stdout.getvalue(), "")
                self.assertEqual(
                    stderr.getvalue(),
                    f"Local audit publication refused [{expected_code}].\n",
                )
                self.assertFalse(output_path.exists())

        # Rendered local-cli-audit workflow passes LOCAL_AUDIT_LANES_JSON to validate step.
        starter = ROOT / "src/code_mower/templates/code-mower.example.yml"
        plan = init.render_init_plan(config.load_config(starter), config_path=str(starter))
        local_entry = next(
            row for row in plan.data["generated_files"] if row["path"] == init.LOCAL_AUDIT_WORKFLOW_PATH
        )
        rendered = init._render_workflow_template(
            (ROOT / "src/code_mower/templates/workflows/self-hosted-local-audit.yml.j2").read_text(
                encoding="utf-8"
            ),
            local_entry,
        )
        import yaml

        parsed_wf = yaml.safe_load(rendered)
        steps = {s.get("id"): s for s in parsed_wf["jobs"]["prepare"]["steps"]}
        self.assertEqual(
            steps["validate"]["env"]["LOCAL_AUDIT_LANES_JSON"],
            steps["select_lanes"]["env"]["LOCAL_AUDIT_LANES_JSON"],
        )

        # Standalone tools/audit_publication.py stays byte-identical and stdlib-only under -I -S.
        self.assertEqual(
            (ROOT / "src/code_mower/audit_publication.py").read_bytes(),
            (ROOT / "tools/audit_publication.py").read_bytes(),
        )
        proc = subprocess.run(
            [
                sys.executable,
                "-I",
                "-S",
                "-c",
                (
                    "import importlib.util; "
                    f"spec = importlib.util.spec_from_file_location('ap', {str(ROOT / 'tools/audit_publication.py')!r}); "
                    "mod = importlib.util.module_from_spec(spec); "
                    "spec.loader.exec_module(mod); "
                    "assert 'UNCONFIGURED_REVIEWER_LANE' in mod.REFUSAL_CODES.values()"
                ),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_fabricated_or_mismatched_source_proof_never_publishes(self):
        mutations = [
            lambda s: s.update(id=701),
            lambda s: s.update(path=".github/workflows/builder.yml"),
            lambda s: s.update(event="workflow_dispatch"),
            lambda s: s.update(event="pull_request"),
            lambda s: s.update(run_attempt=2),
            lambda s: s.update(head_sha="invalid"),
            lambda s: s.update(head_branch="builder/evil"),
            lambda s: s.update(repository={"id": 999}),
            lambda s: s.update(head_repository={"id": 999}),
            lambda s: s.update(event="pull_request_target"),
            lambda s: s["jobs"][0].update(name="audit (codex)"),
            lambda s: s["jobs"][0].update(id=702),
            lambda s: s["jobs"][0].update(run_id=701),
            lambda s: s["jobs"][0].update(run_attempt=2),
            lambda s: s["jobs"][0].update(steps=[]),
            lambda s: s["jobs"][0]["steps"][0].update(name="Code Mower reviewer seal " + "0" * 64),
            lambda s: s["jobs"][0]["steps"][0].update(status="in_progress"),
            lambda s: s["jobs"][0]["steps"][0].update(conclusion="failure"),
            lambda s: s["jobs"].append(deepcopy(s["jobs"][0])),
        ]
        for index, mutate in enumerate(mutations):
            api = MemoryGitHub()
            mutate(api.source)
            with self.subTest(index=index), self.assertRaises(pub.Refused):
                pub.publish(event_for(api.value), environment(), api, now=NOW, sleep=lambda _: None)
            self.assertEqual(api.writes, [])
        # Even a correctly hashed fabricated PASS cannot reuse a BLOCKED seal.
        api = MemoryGitHub(artifact(verdict="BLOCKED"))
        with self.assertRaises(pub.Refused):
            pub.publish(event_for(artifact(verdict="PASS")), environment(), api, now=NOW)
        self.assertEqual(api.writes, [])

    def test_two_lanes_bind_only_their_exact_source_jobs(self):
        claude = artifact(source_job_id=701)
        codex = artifact("codex", source_job_id=702)
        jobs = source_for(claude)["jobs"] + source_for(codex)["jobs"]
        for value in (claude, codex):
            api = MemoryGitHub(value)
            api.source["jobs"] = deepcopy(jobs)
            pub.publish(event_for(value), environment(), api, now=NOW)
            self.assertEqual([method for method, _, _ in api.writes], ["POST", "PATCH"])

    def test_source_job_resolution_requires_one_running_lane_on_this_runner(self):
        value = artifact()
        api = MemoryGitHub(value)
        self.assertEqual(
            pub.current_source_job(
                api,
                run_id=value["source_run_id"],
                run_attempt=value["source_run_attempt"],
                lane=value["lane"],
                runner_name="code-mower-audit-mac",
            )["id"],
            value["source_job_id"],
        )
        other_lane = source_for(artifact("codex", source_job_id=702))["jobs"][0]
        api.source["jobs"].append(other_lane)
        self.assertEqual(
            pub.current_source_job(
                api,
                run_id=value["source_run_id"],
                run_attempt=value["source_run_attempt"],
                lane=value["lane"],
                runner_name="code-mower-audit-mac",
            )["id"],
            value["source_job_id"],
        )
        for change in (
            {"status": "completed"},
            {"runner_name": "other-runner"},
            {"run_attempt": 2},
            {"duplicate": True},
        ):
            failed = MemoryGitHub(value)
            if change.get("duplicate"):
                failed.source["jobs"].append(failed.source["jobs"][0] | {"id": 703})
            else:
                failed.source["jobs"][0].update(change)
            with self.assertRaises(pub.Refused):
                pub.current_source_job(
                    failed,
                    run_id=value["source_run_id"],
                    run_attempt=value["source_run_attempt"],
                    lane=value["lane"],
                    runner_name="code-mower-audit-mac",
                )

    def test_other_lane_cannot_substitute_for_bound_source_job(self):
        value = artifact()
        api = MemoryGitHub(value)
        api.source["jobs"][0]["steps"] = []
        forged = deepcopy(api.source["jobs"][0])
        forged.update(id=702, name="audit (codex)")
        forged["steps"] = [
            dict(name=pub.seal_name(value), status="completed", conclusion="success")
        ]
        api.source["jobs"].append(forged)
        with self.assertRaises(pub.Refused):
            pub.publish(event_for(value), environment(), api, now=NOW)
        self.assertEqual(api.writes, [])

    def test_canonical_exact_schema_digest_and_field_types(self):
        value = artifact()
        for lane in ("claude", "codex"):
            for verdict in ("PASS", "BLOCKED"):
                text = pub.canonical(artifact(lane, verdict))
                self.assertEqual(pub.validate(text, pub.digest(text), now=NOW)["lane"], lane)
        bad = [
            dict(schema="v2"),
            dict(repository_id=True),
            dict(pr_number=False),
            dict(pr_number=0),
            dict(pr_number="42"),
            dict(repository_id=None),
            dict(lane="devin"),
            dict(lane=["claude"]),
            dict(verdict="UNKNOWN"),
            dict(verdict="pass"),
            dict(head_sha_end="c" * 40),
            dict(head_sha_start="b" * 7),
            dict(head_sha_start="B" * 40, head_sha_end="B" * 40),
            dict(created_at=NOW + 1),
            dict(created_at=NOW - pub.MAX_AGE - 1),
            dict(created_at=True),
            dict(source_run_id=True),
            dict(source_run_id=0),
            dict(source_job_id=True),
            dict(source_job_id=0),
            dict(source_run_attempt=2),
            dict(source_run_attempt=True),
            dict(source="private source"),
            dict(comment_body="raw findings"),
        ]
        for change in bad:
            with self.subTest(change=change), self.assertRaises(pub.Refused):
                text = pub.canonical(value | change)
                pub.validate(text, pub.digest(text), now=NOW)
        text = pub.canonical(value)
        for raw, digest in (
            (text + "\n", pub.digest(text + "\n")),
            (text, "0" * 64),
            (text, "x" * 64),
            (json.dumps(value), pub.digest(json.dumps(value))),
            ('{"schema":"one","schema":"two"}', "0" * 64),
            ("x" * (pub.MAX_BYTES + 1), "0" * 64),
            ("[" * 1000, "0" * 64),
        ):
            with self.subTest(raw=raw[:30]), self.assertRaises(pub.Refused):
                pub.validate(raw, digest, now=NOW)

    def test_wrong_dispatch_bindings_never_write(self):
        cases = [
            ({"GITHUB_EVENT_NAME": "workflow_dispatch"}, None, None),
            ({"GITHUB_REF": "refs/heads/attacker"}, None, None),
            ({"GITHUB_WORKFLOW_REF": f"{REPO}/{pub.WORKFLOW}@refs/heads/attacker"}, None, None),
            ({"GITHUB_RUN_ATTEMPT": "2"}, None, None),
            ({"GITHUB_SHA": "c" * 40}, None, None),
            ({"GITHUB_RUN_ID": "801"}, None, None),
            ({}, {"action": "wrong"}, None),
            ({}, {"repository": {"id": 999}}, None),
            ({}, None, {"pr_number": 43}),
            ({}, None, {"digest": "0" * 64}),
            ({}, None, {"raw_output": "private content"}),
        ]
        for env_change, event_change, payload_change in cases:
            api = MemoryGitHub()
            event = event_for(api.value)
            event.update(event_change or {})
            event["client_payload"].update(payload_change or {})
            with (
                self.subTest(case=cases.index((env_change, event_change, payload_change))),
                self.assertRaises(pub.Refused),
            ):
                pub.publish(event, environment() | env_change, api, now=NOW)
            self.assertEqual(api.writes, [])
        for target in (
            {"repository_id": 999},
            {"pr_number": 43},
            {"head_sha_start": "c" * 40, "head_sha_end": "c" * 40},
        ):
            api = MemoryGitHub()
            with self.subTest(target=target), self.assertRaises((pub.Refused, AssertionError)):
                pub.publish(event_for(artifact(**target)), environment(), api, now=NOW)
            self.assertEqual(api.writes, [])

    def test_run_provenance_refuses_untrusted_repository_workflow_and_ref(self):
        bad = [
            dict(id=900),
            dict(path=".github/workflows/evil.yml"),
            dict(path=None),
            dict(name="Other workflow", display_title=pub.WORKFLOW_NAME),
            dict(name=None),
            dict(event="workflow_dispatch"),
            dict(run_attempt=2),
            dict(head_branch="codex/topic"),
            dict(head_repository={"id": 90}),
            dict(repository={"id": 1234, "full_name": "other/repo"}),
            dict(head_sha="bad"),
        ]
        for change in bad:
            api = MemoryGitHub()
            api.run.update(change)
            with self.subTest(change=change), self.assertRaises(pub.Refused):
                pub.publish(event_for(api.value), environment(), api, now=NOW)
            self.assertEqual(api.writes, [])

    def test_repository_dispatch_title_does_not_define_publication_identity(self):
        for title in (pub.EVENT, pub.WORKFLOW_NAME, "Custom run title", None):
            with self.subTest(title=title):
                api = MemoryGitHub()
                api.run["display_title"] = title
                pub.publish(event_for(api.value), environment(), api, now=NOW)
                self.assertEqual([method for method, _, _ in api.writes], ["POST", "PATCH"])
                api.run.update(status="completed", conclusion="success")
                self.assertTrue(
                    pub.attested(
                        body=api.comments[0]["body"],
                        comment_id=91,
                        repo=REPO,
                        issue_number=42,
                        head_sha=HEAD,
                        run=api.run,
                        repository=REPOSITORY,
                    )
                )

    def test_head_moves_at_each_publication_boundary_fail_closed(self):
        for at in (1, 2, 3):
            api = MemoryGitHub()
            api.move_at = at
            with self.subTest(at=at), self.assertRaises(pub.Refused):
                pub.publish(event_for(api.value), environment(), api, now=NOW)
            self.assertFalse(any("AUDIT_STATE:" in c["body"] for c in api.comments))
            # Even a transient PATCH is untrusted until the successful receipt/run.
            for _, _, body in api.writes:
                if "AUDIT_STATE:" in body["body"]:
                    self.assertFalse(
                        pub.attested(
                            body=body["body"],
                            comment_id=91,
                            repo=REPO,
                            issue_number=42,
                            head_sha=HEAD,
                            run=api.run,
                            repository=REPOSITORY,
                        )
                    )

    def test_failure_cleanup_and_replay_ledger(self):
        api = MemoryGitHub()
        api.fail_patch = True
        with self.assertRaises(RuntimeError):
            pub.publish(event_for(api.value), environment(), api, now=NOW)
        self.assertNotIn("AUDIT_STATE:", api.comments[-1]["body"])
        api.fail_patch = False
        with self.assertRaises(pub.Refused):
            pub.publish(event_for(api.value), environment(), api, now=NOW)
        api = MemoryGitHub()
        pub.publish(event_for(api.value), environment(), api, now=NOW)
        first = deepcopy(api.run)
        first.update(conclusion="success", status="completed")
        api.comments = []  # Removing the comment does not remove the receipt ledger.
        api.runs = [first]
        api.run.update(id=801)
        with self.assertRaises(pub.Refused):
            pub.publish(
                event_for(api.value), environment() | {"GITHUB_RUN_ID": "801"}, api, now=NOW
            )
        self.assertEqual(len([w for w in api.writes if w[0] == "POST"]), 1)

    def test_receipt_binds_comment_and_prevents_recomputed_copy(self):
        value = artifact()
        run = run_for(value, terminal=True)
        body = pub.render(value, run, 91)

        def check(**changes):
            return pub.attested(
                **(
                    dict(
                        body=body,
                        comment_id=91,
                        repo=REPO,
                        issue_number=42,
                        head_sha=HEAD,
                        run=run,
                        repository=REPOSITORY,
                    )
                    | changes
                )
            )

        self.assertTrue(check())
        for changes in (
            dict(comment_id=92),
            dict(repo="other/repo"),
            dict(issue_number=43),
            dict(head_sha="c" * 40),
            dict(body=body + "extra"),
            dict(body=pub.render(value, run, 92), comment_id=92),
            dict(body=pub.render(artifact("codex"), run, 91)),
            dict(body=pub.render(artifact(verdict="BLOCKED"), run, 91)),
        ):
            with self.subTest(changes=changes):
                self.assertFalse(check(**changes))
        for changes in (
            dict(status="in_progress"),
            dict(conclusion="failure"),
            dict(name="Other workflow", display_title=pub.WORKFLOW_NAME),
            dict(name=None),
            dict(path=".github/workflows/evil.yml"),
            dict(path=None),
            dict(run_attempt=2),
            dict(publication_jobs=[]),
            dict(publication_jobs=[run["publication_jobs"][0]] * 2),
            dict(publication_jobs=[run["publication_jobs"][0] | {"run_id": 900}]),
        ):
            self.assertFalse(check(run=run | changes))

    def test_workflow_has_no_unvalidated_output_or_pr_execution(self):
        import shutil
        import yaml

        tmpl_path = ROOT / "src/code_mower/templates/workflows/local-audit-publication.yml.j2"
        text = tmpl_path.read_text()
        self.assertIn("client_payload[publication_run_id]", text)
        self.assertIn("event_type=code-mower-local-audit-published", text)
        self.assertNotIn("workflow_dispatch:", text)
        self.assertNotIn("pull_request", text)
        self.assertNotIn("upload-artifact", text)
        self.assertNotIn("secrets.", text)
        self.assertIn("ref: ${{ github.sha }}", text)
        self.assertIn("python3 tools/audit_publication.py publish", text)
        self.assertIn("cancel-in-progress: false", text)
        # A pull request uses the Issues comments endpoint, but GitHub's
        # installation token authorizes that resource through Pull requests.
        # Read-only permission fails at the reservation-comment write with 403.
        self.assertIn("contents: write", text)
        self.assertIn("pull-requests: write", text)
        self.assertIn("issues: write", text)
        parsed = yaml.safe_load(text)
        self.assertEqual(list(parsed["jobs"]), ["publish"])
        steps = parsed["jobs"]["publish"]["steps"]
        receipt_step = next(s for s in steps if s.get("id") == "receipt")
        self.assertEqual(
            receipt_step["name"],
            "Local audit pr=${{ steps.publish.outputs.pr_number }} comment=${{ steps.publish.outputs.comment_id }} digest=${{ steps.publish.outputs.digest }}",
        )
        self.assertEqual(receipt_step["if"], "steps.publish.outputs.digest != ''")
        self.assertEqual(receipt_step["run"], "true")
        notify_step = next(s for s in steps if s.get("name") == "Notify verified audit labelers")
        self.assertEqual(notify_step["if"], "steps.publish.outputs.digest != '' && steps.receipt.outcome == 'success'")
        self.assertEqual(notify_step["env"]["PUBLICATION_LANE"], "${{ steps.publish.outputs.lane }}")
        if shutil.which("actionlint"):
            lint = subprocess.run(["actionlint", str(tmpl_path)], capture_output=True, text=True, check=False)
            self.assertEqual(lint.returncode, 0, lint.stdout + lint.stderr)

    def test_single_job_step_receipt_attestation_in_progress_completed_and_replay_guard(self):
        value = artifact()
        step_receipt = dict(name=pub.receipt_name(value, 91), status="completed", conclusion="success")
        completed_job = dict(
            run_id=800, run_attempt=1, name="publish", status="completed", conclusion="success",
            steps=[dict(name="Verify and publish audit metadata", status="completed", conclusion="success"), step_receipt],
        )
        in_progress_job = dict(completed_job, status="in_progress", conclusion=None)
        run_done = run_for(value, terminal=True, publication_jobs=[completed_job])
        body = pub.render(value, run_done, 91)

        # Completed 1-job step receipt attests cleanly.
        self.assertEqual(pub.receipts(run_done), [step_receipt])
        self.assertTrue(pub.attested(body=body, comment_id=91, repo=REPO, issue_number=42, head_sha=HEAD, run=run_done, repository=REPOSITORY))

        # Step completed while job is still in_progress (Step 4 running / API lag):
        # receipts() sees the completed step, attested() still requires terminal run,
        # and attested() succeeds once run is completed/success even if /jobs lags as in_progress.
        run_in_progress = run_for(value, terminal=False, publication_jobs=[in_progress_job])
        self.assertEqual(pub.receipts(run_in_progress), [step_receipt])
        self.assertFalse(pub.attested(body=body, comment_id=91, repo=REPO, issue_number=42, head_sha=HEAD, run=run_in_progress, repository=REPOSITORY))
        run_done_lagging_job = run_for(value, terminal=True, publication_jobs=[in_progress_job])
        self.assertTrue(pub.attested(body=body, comment_id=91, repo=REPO, issue_number=42, head_sha=HEAD, run=run_done_lagging_job, repository=REPOSITORY))

        # prepare_label_event keeps polling until publication_jobs and the receipt step are visible.
        _, api, _, _, _ = ConsumerTests().setup_case("claude", "PASS")
        api.run["status"], api.run["conclusion"] = "completed", "success"
        api.run["publication_jobs"] = []
        sleeps = []
        def settle(delay):
            sleeps.append(delay)
            if len(sleeps) == 1:
                api.run["publication_jobs"] = [dict(completed_job, steps=[])]
            else:
                api.run["publication_jobs"] = [deepcopy(completed_job)]
        prepared = pub.prepare_label_event(
            {"action": pub.LABEL_EVENT, "client_payload": {"publication_run_id": 800, "lane": "claude"}},
            {"TRAILER_LANE": "claude"}, api, sleep=settle,
        )
        self.assertEqual((sleeps, prepared["issue"]["number"]), ([pub.LABEL_RUN_DELAY, pub.LABEL_RUN_DELAY], 42))

        # Fail closed on failed/cancelled job, non-success step, duplicate/mixed receipts, or bad run_id/attempt.
        legacy_job = dict(run_id=800, name=pub.receipt_name(value, 91), status="completed", conclusion="success")
        for bad_jobs in (
            [dict(completed_job, conclusion="failure")],
            [dict(completed_job, conclusion="cancelled")],
            [dict(completed_job, status="in_progress", conclusion="failure")],
            [dict(completed_job, run_id=801)],
            [dict(completed_job, run_attempt=2)],
            [dict(completed_job, steps=[dict(step_receipt, status="in_progress", conclusion=None)])],
            [dict(completed_job, steps=[dict(step_receipt, conclusion="skipped")])],
            [dict(completed_job, steps=[dict(step_receipt, conclusion="failure")])],
            [dict(completed_job, steps=[step_receipt, step_receipt])],
            [completed_job, legacy_job],
        ):
            with self.subTest(bad_jobs=bad_jobs):
                self.assertFalse(pub.attested(body=body, comment_id=91, repo=REPO, issue_number=42, head_sha=HEAD, run=run_done | {"publication_jobs": bad_jobs}, repository=REPOSITORY))

        # Replay ledger blocks duplicate digest from a prior completed OR in-progress 1-job
        # step-receipt run, fails closed if a prior succeeded run lacks readable receipts,
        # and does not falsely block on a skipped prior run.
        replay_api = MemoryGitHub(value)
        replay_api.run["publication_jobs"] = [deepcopy(completed_job)]
        pub.publish(event_for(value), environment(), replay_api, now=NOW)
        prior = deepcopy(replay_api.run)
        prior.update(status="completed", conclusion="success")
        replay_api.comments = []
        replay_api.runs = [prior]
        replay_api.run.update(id=801)
        with self.assertRaisesRegex(pub.Refused, "replayed publication"):
            pub.publish(event_for(value), environment() | {"GITHUB_RUN_ID": "801"}, replay_api, now=NOW)
        prior_in_prog = deepcopy(prior)
        prior_in_prog.update(status="in_progress", conclusion=None, publication_jobs=[deepcopy(in_progress_job)])
        replay_api.runs = [prior_in_prog]
        with self.assertRaisesRegex(pub.Refused, "replayed publication"):
            pub.publish(event_for(value), environment() | {"GITHUB_RUN_ID": "801"}, replay_api, now=NOW)
        prior_missing_steps = deepcopy(prior)
        prior_missing_steps["publication_jobs"] = [dict(completed_job, steps=[])]
        replay_api.runs = [prior_missing_steps]
        retry_sleeps = []
        with self.assertRaisesRegex(pub.Refused, "missing publication receipt"):
            pub.publish(event_for(value), environment() | {"GITHUB_RUN_ID": "801"}, replay_api, now=NOW, sleep=retry_sleeps.append)
        self.assertEqual(retry_sleeps, list(pub.SEAL_PROPAGATION_RETRY_DELAYS))
        # Unrelated publication retries brief receipt propagation lag on an earlier run and succeeds.
        other_val = artifact(lane="codex", source_job_id=702)
        other_api = MemoryGitHub(other_val)
        lagging_prior = deepcopy(prior)
        lagging_prior["publication_jobs"] = [dict(completed_job, steps=[])]
        other_api.runs = [lagging_prior]
        other_api.run.update(id=801)
        lag_sleeps = []
        def propagate(delay):
            lag_sleeps.append(delay)
            lagging_prior["publication_jobs"] = [deepcopy(completed_job)]
        pub.publish(event_for(other_val), environment() | {"GITHUB_RUN_ID": "801"}, other_api, now=NOW, sleep=propagate)
        self.assertEqual(lag_sleeps, [pub.SEAL_PROPAGATION_RETRY_DELAYS[0]])
        prior_skipped = deepcopy(prior)
        prior_skipped["publication_jobs"] = [dict(completed_job, conclusion="skipped", steps=[])]
        replay_api.runs = [prior_skipped]
        pub.publish(event_for(value), environment() | {"GITHUB_RUN_ID": "801"}, replay_api, now=NOW, sleep=lambda _: None)

        # submit_value retries transient missing step receipts after a 1-job run completes.
        fresh_val = artifact(created_at=int(time.time()) - 5)
        fresh_step = dict(name=pub.receipt_name(fresh_val, 91), status="completed", conclusion="success")
        fresh_job = dict(completed_job, steps=[fresh_step])
        sub_api = MemoryGitHub(fresh_val)
        sub_api.auto_publish = True
        sub_api.run["publication_jobs"] = [dict(fresh_job, steps=[])]
        sub_sleeps = []
        def sub_propagate(delay):
            sub_sleeps.append(delay)
            sub_api.run["publication_jobs"] = [deepcopy(fresh_job)]
        submitted = pub.submit_value(fresh_val, io=sub_api, timeout=30, clock=lambda: 0, sleep=sub_propagate)
        self.assertEqual((sub_sleeps, submitted["id"]), ([pub.SEAL_PROPAGATION_RETRY_DELAYS[0]], 91))


class WrapperTests(unittest.TestCase):
    def test_metadata_upload_imports_support_package_from_job_workspace(self):
        import yaml

        workflow = yaml.safe_load(_render_starter_workflow(".github/workflows/local-cli-audit.yml"))
        step = next(
            s for s in workflow["jobs"]["audit"]["steps"]
            if s.get("name") == "Upload Code Mower audit metadata"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            support = root / "support"
            scripts = support / "scripts"
            scripts.mkdir(parents=True)
            selector = scripts / "dev-python"
            selector.write_bytes((ROOT / "scripts/dev-python").read_bytes())
            selector.chmod(0o755)
            tools_dir = support / "tools"
            tools_dir.mkdir(parents=True)
            cli_shim = tools_dir / "code_mower"
            cli_shim.write_text('#!/usr/bin/env bash\nexec "${SUPPORT_PATH}/scripts/dev-python" -m code_mower.cli "$@"\n')
            cli_shim.chmod(0o755)
            for directory, source in (
                (support / "src", "import sys; print(sys.argv[2])\n"),
                (root / "ambient", "raise AssertionError('wrong package')\n"),
            ):
                module = directory / "code_mower"
                module.mkdir(parents=True)
                (module / "__init__.py").write_text("")
                (module / "cli.py").write_text(source)
            env = dict(
                os.environ,
                SUPPORT_PATH=str(support),
                PR_HEAD_PATH=str(root / "pr-head"),
                PYTHONPATH=str(root / "ambient"),
                CODE_MOWER_PYTHON=sys.executable,
                CODE_MOWER_LOCAL_AUDIT_PATH=os.environ["PATH"],
                CODE_MOWER_CLOUD_TOKEN="fixture-token",
                CODE_MOWER_INSTALL_ID="fixture-install",
                CODE_MOWER_REVIEWER_SPEND_PATH=str(root / "spend.json"),
                RUNNER_TEMP=str(root),
                GITHUB_REPOSITORY=REPO,
                PR_NUMBER="42",
            )
            result = subprocess.run(
                ["bash", "-c", step["run"]], cwd=root, env=env, capture_output=True, text=True
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.splitlines(), ["reviewer-runs", "dogfood"])
            self.assertNotIn("fixture-token", result.stdout + result.stderr)

    def test_real_source_step_seals_blocked_without_leaking_tokens_or_output(self):
        import yaml

        workflow = yaml.safe_load(_render_starter_workflow(".github/workflows/local-cli-audit.yml"))
        step = next(s for s in workflow["jobs"]["audit"]["steps"] if s.get("id") == "run_audit")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "gh").write_text("#!/bin/bash\nprintf 'needs-claude-audit\\n'\n")
            (root / "wrapper").write_text("""#!/bin/bash
set -euo pipefail
test -z "${DISPATCH_TOKEN:-}"
test -z "${CUSTOM_TOKEN:-}"
read -r token
test "$token" = short-fixture
echo 'PRIVATE_SOURCE /local/path raw-provider-output'
echo '::set-output name=digest::forged'
printf '{}' > "$CODE_MOWER_AUDIT_STAGE_PATH"
exit 0
""")
            for name in ("gh", "wrapper"):
                (root / name).chmod(0o755)
            env = dict(
                os.environ,
                CODE_MOWER_LOCAL_AUDIT_PATH=str(root),
                CODE_MOWER_LOCAL_AUDIT_LANE="claude",
                GITHUB_EVENT_NAME="repository_dispatch",
                CODE_MOWER_LOCAL_AUDIT_NEEDS_LABEL="needs-claude-audit",
                CODE_MOWER_LOCAL_AUDIT_DISPLAY_NAME="Claude",
                CODE_MOWER_LOCAL_AUDIT_TOKEN_ENV="CUSTOM_TOKEN",
                CODE_MOWER_LOCAL_AUDIT_SCRIPT="wrapper",
                SUPPORT_PATH=str(root),
                RUNNER_TEMP=str(root),
                PR_NUMBER="42",
                PR_HEAD_PATH=str(root),
                GITHUB_REPOSITORY=REPO,
                GITHUB_RUN_ID="700",
                GITHUB_TOKEN="short-fixture",
                DISPATCH_TOKEN="long-fixture",
                CUSTOM_TOKEN="long-fixture",
                GITHUB_OUTPUT=str(root / "output"),
                CODE_MOWER_AUDIT_STAGE_PATH=str(root / "stage"),
            )
            result = subprocess.run(
                ["bash", "-c", step["run"]], env=env, capture_output=True, text=True
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((root / "output").read_text(), "audited=true\n")
            self.assertNotIn("PRIVATE_SOURCE", result.stdout + result.stderr)
            self.assertNotIn("forged", result.stdout + result.stderr)
            self.assertEqual(
                (root / "code-mower-reviewer-700-claude.log").stat().st_mode & 0o777, 0o600
            )

    def test_workflow_failures_publish_only_visible_non_authoritative_metadata(self):
        for lane, module in (("claude", claude_audit_pr), ("codex", codex_audit_pr)):
            for change in (
                {"verdict": "STALE"},
                {"verdict": "UNKNOWN"},
                {"quarantined": True, "quarantine_reason": "PRIVATE /local/secret"},
            ):
                with self.subTest(lane=lane, change=change), tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / "local.json"
                    path.write_text(json.dumps(self.local(lane, **change)))
                    with (
                        patch.object(pub, "submit") as submit,
                        patch.object(module, "post_pr_comment") as post,
                    ):
                        _, body = module._post_audit_comment(
                            REPO,
                            42,
                            "PRIVATE",
                            token="fixture",
                            actions_run_id="800",
                            publication="workflow",
                            artifact_path=path,
                        )
                    post.assert_called_once_with(REPO, 42, body, token="fixture")
                    submit.assert_not_called()
                    self.assertIn("Verdict: UNKNOWN", body)
                    self.assertIn("requeue", body)
                    for private in ("AUDIT_STATE:", "AUDIT_RUN:", "PRIVATE", "/local/", REPO):
                        self.assertNotIn(private, body)

    def test_provider_children_and_token_resolver_remove_automation_credentials(self):
        from io import StringIO
        from code_mower.provider_runners import github_auth

        env = dict(
            GITHUB_TOKEN="short",
            GH_TOKEN="short",
            DISPATCH_TOKEN="long",
            CODE_MOWER_LOCAL_AUDIT_TOKEN_ENV="CUSTOM_TOKEN",
            CUSTOM_TOKEN="long",
            GITHUB_OUTPUT="output",
            GITHUB_ENV="env",
            GITHUB_STATE="state",
            GITHUB_STEP_SUMMARY="summary",
            GITHUB_PATH="path",
            ACTIONS_RUNTIME_TOKEN="runtime",
            ACTIONS_ID_TOKEN_REQUEST_TOKEN="oidc",
            ACTIONS_ID_TOKEN_REQUEST_URL="oidc-url",
            CODE_MOWER_AUDIT_STAGE_PATH="stage",
            USER="reviewer",
        )
        for child in (
            claude_audit_pr._claude_env,
            lambda: codex_audit_pr._build_subprocess_env(None),
        ):
            with patch.dict(os.environ, env, clear=True):
                actual = child()
            self.assertEqual(actual["USER"], "reviewer")
            for key in github_auth.provider_unset_env_names(env):
                self.assertNotIn(key, actual)
        for stdin in (False, True):
            with patch.dict(os.environ, env, clear=True):
                token = github_auth.resolve_github_token_from_stdin_or_env(
                    stdin, stdin=StringIO("short\n")
                )
                self.assertEqual(token, "short")
                for key in github_auth.github_secret_env_names(env):
                    self.assertNotIn(key, os.environ)

    def test_stage_saves_source_binding_without_dispatch_and_can_resume(self):
        local = self.local()
        local.pop("source_run_id")
        local.pop("source_run_attempt")
        local.pop("source_job_id")
        api = MemoryGitHub(artifact(created_at=int(time.time())))
        with tempfile.TemporaryDirectory() as tmp:
            path, staged = Path(tmp) / "local.json", Path(tmp) / "metadata.json"
            path.write_text(json.dumps(local))
            env = dict(
                GITHUB_EVENT_NAME="repository_dispatch",
                GITHUB_RUN_ID="700",
                GITHUB_RUN_ATTEMPT="1",
                RUNNER_NAME="code-mower-audit-mac",
                PR_HEAD_SHA=HEAD,
                GITHUB_WORKFLOW_REF=f"{REPO}/{pub.SOURCE_WORKFLOW}@refs/heads/main",
                CODE_MOWER_LOCAL_AUDIT_LANE="claude",
                CODE_MOWER_AUDIT_STAGE_PATH=str(staged),
                CODE_MOWER_PUBLICATION_CONFIG=str(Path(tmp) / "code-mower.yml"),
            )
            pub.stage(path, token="fixture", lane="claude", env=env, io=api)
            value = pub.validate(staged.read_text(), pub.digest(staged.read_text()))
            self.assertEqual(value["source_run_id"], 700)
            self.assertEqual(value["source_job_id"], 701)
            self.assertNotIn("PRIVATE_SOURCE", staged.read_text())
            self.assertEqual(api.writes, [])
            api.source = source_for(value)
            api.auto_publish = True
            self.assertEqual(pub.submit(path, token="fixture", lane="claude", io=api)["id"], 91)
            with self.assertRaises(pub.Refused):
                pub.stage(
                    path,
                    token="fixture",
                    lane="claude",
                    env=env
                    | {"GITHUB_WORKFLOW_REF": f"{REPO}/{pub.SOURCE_WORKFLOW}@refs/heads/builder"},
                    io=api,
                )

    def test_unsealed_local_artifact_cannot_be_submitted_with_personal_token(self):
        local = self.local()
        local.pop("source_run_id")
        api = MemoryGitHub()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "local.json"
            path.write_text(json.dumps(local))
            with self.assertRaises(pub.Refused):
                pub.submit(path, token="personal-token", lane="claude", io=api)
        self.assertEqual(api.writes, [])

    def local(self, lane="claude", **changes):
        value = artifact(lane, created_at=int(time.time()))
        return (
            dict(
                schema="code_mower.auditVerdictArtifact.v1",
                repo=REPO,
                pr_number=42,
                lane_id=lane + "-audit",
                head_sha_start=HEAD,
                head_sha_end=HEAD,
                verdict="PASS",
                created_at=datetime_text(value["created_at"]),
                trailer=pub.trailer(value),
                comment_body=f"## {lane.title()} audit (merge-authority lane)\n\n"
                + pub.trailer(value)
                + "\nPRIVATE_SOURCE /private/path token transcript",
                posted_comment_url=None,
                source_run_id=700,
                source_run_attempt=1,
                source_job_id=701,
            )
            | changes
        )

    def test_existing_artifact_is_projected_without_private_content_and_waited(self):
        for lane in ("claude", "codex"):
            local = self.local(lane)
            value = pub.project_local(local, REPOSITORY, lane=lane, now=int(time.time()))
            api = MemoryGitHub(value)
            api.auto_publish = True
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "local.json"
                path.write_text(json.dumps(local))
                posted = pub.submit(path, token="fixture", lane=lane, io=api, sleep=lambda _: None)
            self.assertEqual(posted["id"], 91)
            outbound = next(w[2] for w in api.writes if w[1] == "/dispatches")
            self.assertEqual(set(json.loads(outbound["client_payload"]["artifact"])), pub.FIELDS)
            for private in ("PRIVATE_SOURCE", "/private/path", "transcript", REPO, "comment_body"):
                self.assertNotIn(private, json.dumps(outbound))
            self.assertTrue(
                pub.attested(
                    body=posted["body"],
                    comment_id=91,
                    repo=REPO,
                    issue_number=42,
                    head_sha=HEAD,
                    run=api.run,
                    repository=REPOSITORY,
                )
            )

    def test_local_invalid_stale_quarantined_informational_and_context_refuse(self):
        for changes in (
            {"head_sha_end": "c" * 40},
            {"verdict": "UNKNOWN"},
            {"quarantined": True},
            {"repo": "private/other"},
            {"lane_id": "codex-audit"},
            {"trailer": "wrong"},
            {"comment_body": "informational only"},
            {"created_at": "bad"},
            {"created_at": datetime_text(int(time.time()) - pub.MAX_AGE - 10)},
            {"comment_body": "(merge-authority lane) CODE_MOWER_CONTEXT_REVIEW:"},
        ):
            with self.subTest(changes=changes), self.assertRaises(pub.Refused):
                pub.project_local(
                    self.local(**changes), REPOSITORY, lane="claude", now=int(time.time())
                )

    def test_wrapper_cli_submit_never_invokes_provider_and_defaults_workflow(self):
        for module in (claude_audit_pr, codex_audit_pr):
            self.assertEqual(module._parse_args([]).publication, "workflow")
            self.assertEqual(module._parse_args(["--publication", "direct"]).publication, "direct")
            with (
                patch.object(module, "_resolve_github_token", return_value="fixture"),
                patch.object(pub, "submit", return_value={"html_url": "fixture-url"}) as submit,
                patch.object(module, "audit_pr") as provider,
            ):
                self.assertEqual(module.main(["--publish-verdict-artifact", "local.json"]), 0)
                submit.assert_called_once()
                provider.assert_not_called()
            with (
                patch.object(pub, "submit", return_value={"body": "metadata", "html_url": "url"}),
                patch.object(pub, "unavailable_notice", return_value=None),
                patch.object(module, "post_pr_comment") as direct,
            ):
                _, body = module._post_audit_comment(
                    REPO,
                    42,
                    "PRIVATE",
                    token="fixture",
                    actions_run_id=None,
                    publication="workflow",
                    artifact_path=Path("local.json"),
                )
                self.assertEqual(body, "metadata")
                direct.assert_not_called()

    def test_local_head_move_before_dispatch_has_no_side_effect(self):
        local = self.local()
        api = MemoryGitHub()
        api.move_at = 1
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "verdict.json"
            path.write_text(json.dumps(local))
            with self.assertRaises(pub.Refused):
                pub.submit(path, token="fixture", lane="claude", io=api)
        self.assertEqual(api.writes, [])


def datetime_text(timestamp):
    from datetime import datetime, timezone

    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat().replace("+00:00", "Z")


class ConsumerTests(unittest.TestCase):
    def setup_case(self, lane="claude", verdict="PASS"):
        value = artifact(lane, verdict)
        api = MemoryGitHub(value)
        comment = pub.publish(event_for(value), environment(), api, now=NOW)
        api.run.update(status="completed", conclusion="success")
        builder = "codex" if lane == "claude" else "claude"
        episode = Episode(
            sequence=1,
            repo=REPO,
            pr_number=42,
            branch=f"{builder}/topic",
            source_lane=builder,
            destination_lane=builder,
            expected_head=SOURCE,
            resulting_head=HEAD,
            writer_state="terminated",
            kind="creation",
        )
        lineage = {
            "id": 90,
            "user": {"login": "same-owner"},
            "body": render_lineage(
                Chain.from_arrivals(Target(REPO, 42, f"{builder}/topic", HEAD), [episode])
            ),
        }
        identity = {
            "enabled": True,
            "labels": {"builder:codex": "codex", "builder:claude": "claude"},
            "authors": {},
            "branch_prefixes": {"codex/": "codex", "claude/": "claude"},
            "require_verified_lineage": True,
        }
        return value, api, comment, lineage, identity

    def lookup(self, api):
        def response(method, path, **kwargs):
            self.assertEqual(method, "GET")
            if path.endswith("/jobs?per_page=100"):
                return {"total_count": 1, "jobs": api.run["publication_jobs"]}
            if path.endswith("/actions/runs/800"):
                return api.run
            if path == f"/repos/{REPO}":
                return REPOSITORY
            if path.startswith(f"/repos/{REPO}/pulls/") and "/commits?" in path:
                return [{"sha": api.pr["head"]["sha"], "commit": {"message": "fixture"}}]
            raise AssertionError(path)

        return response

    def test_actual_labeler_accepts_both_same_owner_peer_lanes_and_both_verdicts(self):
        for lane in ("claude", "codex"):
            for verdict in ("PASS", "BLOCKED"):
                value, api, comment, lineage, identity = self.setup_case(lane, verdict)
                event = pub.prepare_label_event(
                    {
                        "action": pub.LABEL_EVENT,
                        "client_payload": {"publication_run_id": 800},
                    },
                    {"TRAILER_LANE": lane},
                    api,
                )
                with tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / "event.json"
                    path.write_text(json.dumps(event))
                    env = {
                        "GITHUB_EVENT_PATH": str(path),
                        "GITHUB_REPOSITORY": REPO,
                        "GITHUB_TOKEN": "fixture",
                        "CODE_MOWER_AUTHOR_EXCLUSION_JSON": json.dumps(identity),
                        "CODE_MOWER_DECISION_AUTHORITIES": "same-owner",
                        "CODE_MOWER_GITHUB_ACTIONS_WORKFLOWS": pub.WORKFLOW,
                        "CODEX_BOT_AUTHORS": "same-owner",
                        "CLAUDE_AUDIT_BOT_AUTHORS": "same-owner",
                    }
                    with (
                        patch.dict(os.environ, env, clear=True),
                        patch.object(labeler, "fetch_pull_request", return_value=api.pr),
                        patch.object(
                            labeler, "fetch_issue_comments", return_value=[lineage, comment]
                        ),
                        patch.object(
                            lib, "github_request_with_fallback", side_effect=self.lookup(api)
                        ),
                        patch.object(labeler, "apply_label_decision") as apply,
                    ):
                        self.assertEqual(labeler.main(["--lane", lane]), 0)
                    apply.assert_called_once()
                    self.assertEqual(
                        apply.call_args.args[1].add_label,
                        lane + "-audit-" + ("done" if verdict == "PASS" else "blocked"),
                    )
                api.pr["head"]["sha"] = "c" * 40
                with self.assertRaises(pub.Refused):
                    pub.prepare_label_event(
                        {
                            "action": pub.LABEL_EVENT,
                            "client_payload": {"publication_run_id": 800},
                        },
                        {"TRAILER_LANE": lane},
                        api,
                    )

    def test_label_notification_rejects_untrusted_payload_shapes(self):
        _, api, _, _, _ = self.setup_case("codex", "PASS")
        for event in (
            {},
            {"action": "other", "client_payload": {"publication_run_id": 800}},
            {"action": pub.LABEL_EVENT, "client_payload": {"publication_run_id": "800"}},
            {
                "action": pub.LABEL_EVENT,
                "client_payload": {"publication_run_id": 800, "head_sha": "a" * 40},
            },
        ):
            with self.subTest(event=event), self.assertRaises(pub.Refused):
                pub.prepare_label_event(event, {"TRAILER_LANE": "codex"}, api)

    def test_label_notification_waits_for_terminal_publication(self):
        _, api, _, _, _ = self.setup_case("codex", "PASS")
        api.run["status"] = "in_progress"
        api.run["conclusion"] = None
        sleeps = []

        def complete(delay):
            sleeps.append(delay)
            api.run["status"] = "completed"
            api.run["conclusion"] = "success"

        event = pub.prepare_label_event(
            {
                "action": pub.LABEL_EVENT,
                "client_payload": {"publication_run_id": 800},
            },
            {"TRAILER_LANE": "codex"},
            api,
            sleep=complete,
        )
        self.assertEqual(sleeps, [pub.LABEL_RUN_DELAY])
        self.assertEqual(event["issue"]["number"], 42)

    def test_label_notification_fails_closed_after_bounded_wait(self):
        _, api, _, _, _ = self.setup_case("codex", "PASS")
        api.run["status"] = "in_progress"
        api.run["conclusion"] = None
        sleeps = []
        with self.assertRaisesRegex(pub.Refused, "publication run not successful"):
            pub.prepare_label_event(
                {
                    "action": pub.LABEL_EVENT,
                    "client_payload": {"publication_run_id": 800},
                },
                {"TRAILER_LANE": "codex"},
                api,
                sleep=sleeps.append,
            )
        self.assertEqual(
            sleeps,
            [pub.LABEL_RUN_DELAY] * (pub.LABEL_RUN_ATTEMPTS - 1),
        )

    def test_gate_runs_actual_standalone_template_with_workflow_receipt(self):
        # Execute the emitted gate's Python block in isolation; only GitHub is simulated.
        cfg = config.load_config(ROOT / "src/code_mower/templates/code-mower.example.yml")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dest = root / "product"
            init.apply_init_plan(
                init.render_init_plan(cfg, package_mode=True, repo_root=None),
                dest,
                source_root=ROOT,
            )
            for lane in ("claude", "codex"):
                for verdict in ("PASS", "BLOCKED"):
                    value, api, comment, lineage, identity = self.setup_case(lane, verdict)
                    api.pr["labels"].append(
                        {"name": lane + "-audit-" + ("done" if verdict == "PASS" else "blocked")}
                    )
                    raw = (dest / ".github/workflows/code-mower-gate.yml").read_text()
                    block = raw.split(
                        'python3 - "${labels_file}" "${comments_file}" "${events_file}" "${pr_file}" "${audit_runs_file}" <<\'PY\'\n',
                        1,
                    )[1].split("\n          PY", 1)[0]
                    fixture = {"run": api.run, "repository": REPOSITORY}
                    fixture_path = root / "api.json"
                    fixture_path.write_text(json.dumps(fixture))
                    program = """import sys,json,io,urllib.request
from pathlib import Path
sys.path.insert(0,str(Path.cwd()))
fixture=json.loads(Path(sys.argv.pop(1)).read_text())
def response(req,**kwargs):
    url=req.full_url
    if '/jobs?' in url: data={'total_count':1,'jobs':fixture['run']['publication_jobs']}
    elif '/actions/runs/800' in url: data=fixture['run']
    elif url.endswith('/repos/owner/repo'): data=fixture['repository']
    else: raise AssertionError(url)
    return io.BytesIO(json.dumps(data).encode())
urllib.request.urlopen=response
""" + textwrap.dedent(block)
                    paths = []
                    for name, payload in [
                        ("labels", api.pr["labels"]),
                        ("comments", [[lineage, comment]]),
                        ("events", []),
                        ("pr", api.pr),
                        ("runs", []),
                    ]:
                        path = root / (name + ".json")
                        path.write_text(json.dumps(payload))
                        paths.append(str(path))
                    lanes = [
                        {
                            "id": x,
                            "author_lane": x,
                            "done": x + "-audit-done",
                            "blocked": x + "-audit-blocked",
                            "bot_authors": "github-actions[bot]",
                            "github_actions_workflows": pub.WORKFLOW,
                        }
                        for x in ("codex", "claude")
                    ]
                    commits_path = root / "commits.json"
                    commits_path.write_text("[]")
                    env = os.environ | {
                        "CODE_MOWER_AUTHOR_EXCLUSION_JSON": json.dumps(identity),
                        "CODE_MOWER_GATE_LANES_JSON": json.dumps(lanes),
                        "CODE_MOWER_DECISION_AUTHORITIES": "same-owner",
                        "CODE_MOWER_DECISION_AUTHORITIES_OVERRIDE": "",
                        "HEAD_SHA": HEAD,
                        "PR_NUMBER": "42",
                        "GITHUB_REPOSITORY": REPO,
                        "GH_TOKEN": "fixture",
                        "COMMITS_FILE": str(commits_path),
                        "CODE_MOWER_OWNER_LOGIN": "",
                        "CODE_MOWER_OWNER_LOGIN_OVERRIDE": "",
                    }
                    result = subprocess.run(
                        [sys.executable, "-I", "-S", "-c", program, str(fixture_path), *paths],
                        cwd=dest,
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=15,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    states = {
                        line.split("=", 1)[0]: shlex.split(line.split("=", 1)[1])[0]
                        for line in result.stdout.splitlines()
                        if line.startswith("gate_")
                    }
                    self.assertEqual(
                        states["gate_state"],
                        "success" if verdict == "PASS" else "failure",
                        result.stdout,
                    )

    def test_publication_cannot_downgrade_to_legacy_workflow_attestation(self):
        value, api, comment, _, _ = self.setup_case()
        api.run.update(
            path=".github/workflows/local-cli-audit.yml",
            event="pull_request_target",
            pull_requests=[{"number": 42, "head": {"sha": HEAD}}],
        )
        self.assertFalse(
            lib.github_actions_comment_attested(
                repo=REPO,
                body=comment["body"],
                comment_id=91,
                issue_number=42,
                head_sha=HEAD,
                workflow_paths=(".github/workflows/local-cli-audit.yml", pub.WORKFLOW),
                tokens=(lib.GitHubToken("fixture", "fixture"),),
                actions_run_lookup=lambda _: api.run,
            )
        )

    def test_actual_wrapper_floor_uses_publication_identity_but_keeps_builder_exclusion(self):
        from lineage_consumer_fixtures import wrapper_boundary, policy, complete_pr
        from contextlib import ExitStack

        for lane, module, cls in (
            ("claude", claude_audit_pr, "ClaudeAuditConfig"),
            ("codex", codex_audit_pr, "AuditConfig"),
        ):
            original = getattr(module, cls)
            for publication, builder, allowed in (
                ("workflow", "codex" if lane == "claude" else "claude", True),
                ("direct", "codex" if lane == "claude" else "claude", False),
                ("workflow", lane, False),
            ):
                with (
                    self.subTest(lane=lane, publication=publication, builder=builder),
                    tempfile.TemporaryDirectory() as tmp,
                    ExitStack() as stack,
                ):
                    stack.enter_context(
                        patch.dict(
                            os.environ,
                            {"CLAUDE_AUDIT_BOT_AUTHORS": "human", "CODEX_BOT_AUTHORS": "human"},
                        )
                    )
                    stack.enter_context(
                        patch.object(
                            module,
                            cls,
                            side_effect=partial(original, publication=publication),
                        )
                    )
                    pr = complete_pr(
                        branch=f"{builder}/topic" if builder != lane else "human/topic",
                        labels=[f"builder:{builder}"],
                    )
                    pr["head"]["repo"] = {"full_name": REPO}
                    self.assertEqual(
                        wrapper_boundary(Path(tmp) / "repo", lane, policy(), pr, []), allowed
                    )

    def test_publication_and_direct_comments_short_circuit_stale_sha_with_zero_api_calls(self):
        from code_mower import provider_runners

        stale_head = "c" * 40
        current_head = HEAD
        self.assertNotEqual(stale_head, current_head)
        value, api, comment, _, _ = self.setup_case("codex", "PASS")
        calls = {"run": 0, "jobs": 0, "repo": 0, "pulls": 0}

        def count_run(run_id):
            calls["run"] += 1
            return api.run

        def count_jobs(run_id):
            calls["jobs"] += 1
            return api.run["publication_jobs"]

        def count_repo():
            calls["repo"] += 1
            return REPOSITORY

        def count_pulls(sha):
            calls["pulls"] += 1
            return [{"number": 42, "head": {"sha": sha}}]

        token = (lib.GitHubToken("fixture", "fixture"),)
        workflows = (".github/workflows/local-cli-audit.yml", pub.WORKFLOW)

        # 1. Stale-SHA publication comment returns False with ZERO lookups.
        self.assertFalse(
            lib.github_actions_comment_attested(
                repo=REPO,
                body=comment["body"],
                comment_id=comment["id"],
                issue_number=42,
                head_sha=stale_head,
                workflow_paths=workflows,
                tokens=token,
                actions_run_lookup=count_run,
                jobs_lookup=count_jobs,
                repository_lookup=count_repo,
                commit_pull_requests_lookup=count_pulls,
            )
        )
        self.assertEqual(calls, {"run": 0, "jobs": 0, "repo": 0, "pulls": 0})

        # 2. Wrong-PR publication comment returns False with ZERO lookups.
        self.assertFalse(
            lib.github_actions_comment_attested(
                repo=REPO,
                body=comment["body"],
                comment_id=comment["id"],
                issue_number=999,
                head_sha=current_head,
                workflow_paths=workflows,
                tokens=token,
                actions_run_lookup=count_run,
                jobs_lookup=count_jobs,
                repository_lookup=count_repo,
                commit_pull_requests_lookup=count_pulls,
            )
        )
        self.assertEqual(calls, {"run": 0, "jobs": 0, "repo": 0, "pulls": 0})

        # 3. Untrusted publication workflow returns False with ZERO lookups.
        self.assertFalse(
            lib.github_actions_comment_attested(
                repo=REPO,
                body=comment["body"],
                comment_id=comment["id"],
                issue_number=42,
                head_sha=current_head,
                workflow_paths=(".github/workflows/local-cli-audit.yml",),
                tokens=token,
                actions_run_lookup=count_run,
                jobs_lookup=count_jobs,
                repository_lookup=count_repo,
                commit_pull_requests_lookup=count_pulls,
            )
        )
        self.assertEqual(calls, {"run": 0, "jobs": 0, "repo": 0, "pulls": 0})

        # 4. Malformed publication payload returns False with ZERO lookups even if body_sha256 matches.
        bad_pub_body = provider_runners.bind_actions_run_comment_id(
            f"Head SHA: `{current_head}`\n"
            f"{pub.MARKER}{{\"bad\":true}} -->\n"
            "<!-- CODE_MOWER_AUDIT_RUN: run_id=800 -->\n"
            "<!-- CODEX_AUDIT_STATE: codex-audit-done -->\n",
            comment_id=91,
        )
        self.assertFalse(
            lib.github_actions_comment_attested(
                repo=REPO,
                body=bad_pub_body,
                comment_id=91,
                issue_number=42,
                head_sha=current_head,
                workflow_paths=workflows,
                tokens=token,
                actions_run_lookup=count_run,
                jobs_lookup=count_jobs,
                repository_lookup=count_repo,
                commit_pull_requests_lookup=count_pulls,
            )
        )
        self.assertEqual(calls, {"run": 0, "jobs": 0, "repo": 0, "pulls": 0})

        # 5. Stale-SHA direct (non-publication) comment returns False with ZERO lookups.
        stale_direct_body = provider_runners.bind_actions_run_comment_id(
            "## Codex audit (merge-authority lane)\n\n"
            f"Head SHA: `{stale_head}`\n"
            "<!-- CODE_MOWER_AUDIT_RUN: run_id=801 -->\n"
            "<!-- CODEX_AUDIT_STATE: codex-audit-done -->\n",
            comment_id=92,
        )
        self.assertFalse(
            lib.github_actions_comment_attested(
                repo=REPO,
                body=stale_direct_body,
                comment_id=92,
                issue_number=42,
                head_sha=current_head,
                workflow_paths=workflows,
                tokens=token,
                actions_run_lookup=count_run,
                jobs_lookup=count_jobs,
                repository_lookup=count_repo,
                commit_pull_requests_lookup=count_pulls,
            )
        )
        self.assertEqual(calls, {"run": 0, "jobs": 0, "repo": 0, "pulls": 0})

        # 6. Current-SHA publication comment still passes full attestation and fails closed on wrong repo.
        self.assertTrue(
            lib.github_actions_comment_attested(
                repo=REPO,
                body=comment["body"],
                comment_id=comment["id"],
                issue_number=42,
                head_sha=current_head,
                workflow_paths=workflows,
                tokens=token,
                actions_run_lookup=count_run,
                jobs_lookup=count_jobs,
                repository_lookup=count_repo,
                commit_pull_requests_lookup=count_pulls,
            )
        )
        self.assertEqual(calls, {"run": 1, "jobs": 1, "repo": 1, "pulls": 0})

        self.assertFalse(
            lib.github_actions_comment_attested(
                repo="other/repo",
                body=comment["body"],
                comment_id=comment["id"],
                issue_number=42,
                head_sha=current_head,
                workflow_paths=workflows,
                tokens=token,
                actions_run_lookup=count_run,
                jobs_lookup=count_jobs,
                repository_lookup=count_repo,
                commit_pull_requests_lookup=count_pulls,
            )
        )

        # 7. Current-SHA direct comment (full SHA, abbreviated SHA, and without Head SHA) still attests.
        direct_run = {
            "id": 802,
            "path": ".github/workflows/local-cli-audit.yml",
            "event": "pull_request_target",
            "head_sha": current_head,
            "pull_requests": [{"number": 42, "head": {"sha": current_head}}],
        }
        for comment_id, head_line in (
            (93, f"Head SHA: `{current_head}`\n"),
            (94, f"Head SHA: `{current_head[:12]}`\n"),
            (95, ""),
        ):
            direct_body = provider_runners.bind_actions_run_comment_id(
                f"## Codex audit\n{head_line}"
                "<!-- CODE_MOWER_AUDIT_RUN: run_id=802 -->\n"
                "<!-- CODEX_AUDIT_STATE: codex-audit-done -->\n",
                comment_id=comment_id,
            )
            self.assertTrue(
                lib.github_actions_comment_attested(
                    repo=REPO,
                    body=direct_body,
                    comment_id=comment_id,
                    issue_number=42,
                    head_sha=current_head,
                    workflow_paths=workflows,
                    tokens=token,
                    actions_run_lookup=lambda _rid: direct_run,
                )
            )

    def test_gate_caches_attestation_lookups_and_avoids_n_plus_1_across_rounds(self):
        # Execute the real standalone gate Python block against 3 stale rounds x 2 lanes
        # plus 1 current round x 2 lanes, counting every GitHub API lookup.
        cfg = config.load_config(ROOT / "src/code_mower/templates/code-mower.example.yml")
        stale_heads = ["1" * 40, "2" * 40, "3" * 40]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dest = root / "product"
            init.apply_init_plan(
                init.render_init_plan(cfg, package_mode=True, repo_root=None),
                dest,
                source_root=ROOT,
            )
            _, api_cur_codex, cur_codex_comment, lineage, identity = self.setup_case("codex", "PASS")
            runs_by_id = {}
            all_comments = [lineage]
            next_run_id = 810
            next_comment_id = 100
            for idx, sha in enumerate(stale_heads):
                for lane_name in ("codex", "claude"):
                    val = artifact(
                        lane=lane_name,
                        verdict="BLOCKED",
                        head_sha_start=sha,
                        head_sha_end=sha,
                        source_job_id=710 + idx * 2 + (0 if lane_name == "codex" else 1),
                    )
                    run = {
                        **api_cur_codex.run,
                        "id": next_run_id,
                        "publication_jobs": [
                            {
                                "run_id": next_run_id,
                                "status": "completed",
                                "conclusion": "success",
                                "name": pub.receipt_name(val, next_comment_id),
                            }
                        ],
                    }
                    runs_by_id[str(next_run_id)] = run
                    all_comments.append(
                        {
                            "id": next_comment_id,
                            "user": {"login": "github-actions[bot]"},
                            "body": pub.render(val, run, next_comment_id),
                            "created_at": f"2026-12-07T00:0{idx}:00Z",
                            "updated_at": f"2026-12-07T00:0{idx}:00Z",
                        }
                    )
                    next_run_id += 1
                    next_comment_id += 1

            # Current round: Codex + Claude PASS.
            runs_by_id[str(api_cur_codex.run["id"])] = api_cur_codex.run
            all_comments.append(cur_codex_comment)
            cur_claude_val = artifact(lane="claude", verdict="PASS", source_job_id=799)
            cur_claude_run_id = 899
            cur_claude_comment_id = 199
            cur_claude_run = {
                **api_cur_codex.run,
                "id": cur_claude_run_id,
                "publication_jobs": [
                    {
                        "run_id": cur_claude_run_id,
                        "status": "completed",
                        "conclusion": "success",
                        "name": pub.receipt_name(cur_claude_val, cur_claude_comment_id),
                    }
                ],
            }
            runs_by_id[str(cur_claude_run_id)] = cur_claude_run
            all_comments.append(
                {
                    "id": cur_claude_comment_id,
                    "user": {"login": "github-actions[bot]"},
                    "body": pub.render(cur_claude_val, cur_claude_run, cur_claude_comment_id),
                    "created_at": "2026-12-07T00:10:00Z",
                    "updated_at": "2026-12-07T00:10:00Z",
                }
            )

            api_cur_codex.pr["labels"].extend(
                [{"name": "codex-audit-done"}, {"name": "claude-audit-done"}]
            )
            raw = (dest / ".github/workflows/code-mower-gate.yml").read_text()
            block = raw.split(
                'python3 - "${labels_file}" "${comments_file}" "${events_file}" "${pr_file}" "${audit_runs_file}" <<\'PY\'\n',
                1,
            )[1].split("\n          PY", 1)[0]
            fixture = {"runs": runs_by_id, "repository": REPOSITORY}
            fixture_path = root / "api.json"
            fixture_path.write_text(json.dumps(fixture))
            log_path = root / "calls.json"
            program = """import sys,json,io,urllib.request
from pathlib import Path
sys.path.insert(0,str(Path.cwd()))
fixture=json.loads(Path(sys.argv.pop(1)).read_text())
log_path=Path(sys.argv.pop(1))
seen=[]
def response(req,**kwargs):
    url=req.full_url
    seen.append(url)
    log_path.write_text(json.dumps(seen))
    if '/jobs?' in url:
        run_id=url.split('/actions/runs/',1)[1].split('/jobs',1)[0]
        data={'total_count':1,'jobs':fixture['runs'][run_id]['publication_jobs']}
    elif '/actions/runs/' in url:
        run_id=url.split('/actions/runs/',1)[1]
        data=fixture['runs'][run_id]
    elif url.endswith('/repos/owner/repo'):
        data=fixture['repository']
    else:
        raise AssertionError(url)
    return io.BytesIO(json.dumps(data).encode())
urllib.request.urlopen=response
""" + textwrap.dedent(block)
            def run_gate(comments_list, events_list):
                log_path.unlink(missing_ok=True)
                paths = []
                for name, payload in [
                    ("labels", api_cur_codex.pr["labels"]),
                    ("comments", [comments_list]),
                    ("events", [events_list]),
                    ("pr", api_cur_codex.pr),
                    ("runs", []),
                ]:
                    path = root / (name + ".json")
                    path.write_text(json.dumps(payload))
                    paths.append(str(path))
                result = subprocess.run(
                    [
                        sys.executable,
                        "-I",
                        "-S",
                        "-c",
                        program,
                        str(fixture_path),
                        str(log_path),
                        *paths,
                    ],
                    cwd=dest,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                states = {
                    line.split("=", 1)[0]: shlex.split(line.split("=", 1)[1])[0]
                    for line in result.stdout.splitlines()
                    if "=" in line
                }
                called_urls = json.loads(log_path.read_text())
                return states, called_urls

            lanes = [
                {
                    "id": x,
                    "author_lane": x,
                    "done": x + "-audit-done",
                    "blocked": x + "-audit-blocked",
                    "bot_authors": "github-actions[bot]",
                    "github_actions_workflows": pub.WORKFLOW,
                }
                for x in ("codex", "claude")
            ]
            commits_path = root / "commits.json"
            commits_path.write_text("[]")
            env = os.environ | {
                "CODE_MOWER_AUTHOR_EXCLUSION_JSON": json.dumps(identity),
                "CODE_MOWER_GATE_LANES_JSON": json.dumps(lanes),
                "CODE_MOWER_DECISION_AUTHORITIES": "same-owner",
                "CODE_MOWER_DECISION_AUTHORITIES_OVERRIDE": "",
                "HEAD_SHA": HEAD,
                "PR_NUMBER": "42",
                "GITHUB_REPOSITORY": REPO,
                "GH_TOKEN": "fixture",
                "COMMITS_FILE": str(commits_path),
                "CODE_MOWER_OWNER_LOGIN": "",
                "CODE_MOWER_OWNER_LOGIN_OVERRIDE": "",
            }
            # 1. Linear PR (no force-push/restore event): ZERO /actions/runs or /jobs
            #    lookups for the 3 stale rounds; only the 2 current-head runs are fetched.
            states, called_urls = run_gate(all_comments, [])
            self.assertEqual(states["gate_state"], "success")
            self.assertEqual(json.loads(states["history_warning_heads"]), [])
            repo_calls = [u for u in called_urls if u.endswith("/repos/owner/repo")]
            run_calls = [u for u in called_urls if "/actions/runs/" in u and "/jobs?" not in u]
            job_calls = [u for u in called_urls if "/jobs?" in u]
            self.assertEqual(len(repo_calls), 1, called_urls)
            self.assertEqual(len(run_calls), 2, called_urls)
            self.assertEqual(len(set(run_calls)), 2, called_urls)
            self.assertEqual(len(job_calls), 2, called_urls)
            self.assertEqual(len(set(job_calls)), 2, called_urls)

            # 2. Force-pushed PR: attests the 3 unique stale heads (deduped across lanes)
            #    plus 2 current-head runs = 5 runs total, each fetched once.
            force_push_events = [{"event": "head_ref_force_pushed", "after_commit": {"sha": HEAD}}]
            fp_states, fp_urls = run_gate(all_comments, force_push_events)
            self.assertEqual(fp_states["gate_state"], "success")
            self.assertEqual(json.loads(fp_states["history_warning_heads"]), stale_heads)
            fp_run_calls = [u for u in fp_urls if "/actions/runs/" in u and "/jobs?" not in u]
            fp_job_calls = [u for u in fp_urls if "/jobs?" in u]
            self.assertEqual(len(fp_run_calls), 5, fp_urls)
            self.assertEqual(len(set(fp_run_calls)), 5, fp_urls)
            self.assertEqual(len(fp_job_calls), 5, fp_urls)
            self.assertEqual(len(set(fp_job_calls)), 5, fp_urls)

            # 3. Once history-rewrite warnings are already posted for stale heads,
            #    subsequent gate runs skip stale run/job lookups completely (back to 2).
            warned_comments = list(all_comments) + [
                {
                    "id": 900 + idx,
                    "user": {"login": "github-actions[bot]"},
                    "body": f"<!-- CODE_MOWER_HISTORY_REWRITE_WARNING previous={sha} current={HEAD} -->\nNotice",
                    "created_at": "2026-12-07T00:11:00Z",
                    "updated_at": "2026-12-07T00:11:00Z",
                }
                for idx, sha in enumerate(stale_heads)
            ]
            w_states, w_urls = run_gate(warned_comments, force_push_events)
            self.assertEqual(w_states["gate_state"], "success")
            self.assertEqual(json.loads(w_states["history_warning_heads"]), [])
            w_run_calls = [u for u in w_urls if "/actions/runs/" in u and "/jobs?" not in u]
            w_job_calls = [u for u in w_urls if "/jobs?" in u]
            self.assertEqual(len(w_run_calls), 2, w_urls)
            self.assertEqual(len(w_job_calls), 2, w_urls)

    def test_gate_workflow_has_per_pr_job_concurrency_group(self):
        import yaml

        expected_group = (
            "code-mower-gate-${{ "
            "(github.event_name == 'pull_request_target' && github.event.action == 'synchronize' "
            "&& format('sync-{0}-{1}', github.event.pull_request.number, github.event.pull_request.head.sha)) || "
            "(github.event_name == 'pull_request_target' "
            "&& format('pr-{0}-{1}', github.event.pull_request.number, github.event.pull_request.head.sha)) || "
            "(github.event_name == 'workflow_dispatch' "
            "&& format('dispatch-{0}-{1}', github.event.inputs.pr_number, github.event.inputs.head_sha)) || "
            "((github.event.issue.number || github.event.workflow_run.pull_requests[0].number) "
            "&& format('live-pr-{0}', github.event.issue.number || github.event.workflow_run.pull_requests[0].number)) || "
            "(github.event.workflow_run.head_branch "
            "&& github.event.workflow_run.head_branch != github.event.repository.default_branch "
            "&& format('live-branch-{0}-{1}', github.event.workflow_run.head_repository.full_name || github.repository, github.event.workflow_run.head_branch)) || "
            "format('live-run-{0}', github.run_id) }}"
        )
        rendered_gate = _render_starter_workflow(".github/workflows/code-mower-gate.yml")
        for label, text in (
            ("src/code_mower/templates/workflows/code-mower-gate.yml.j2", (ROOT / "src/code_mower/templates/workflows/code-mower-gate.yml.j2").read_text(encoding="utf-8")),
            (".github/workflows/code-mower-gate.yml", rendered_gate),
        ):
            self.assertIn(expected_group, text, label)
            self.assertIn("cancel-in-progress: false", text, label)
        parsed = yaml.safe_load(rendered_gate)
        # Job-level concurrency guarantees ignored issue_comment events skipped by jobs.gate.if
        # never enter the PR queue, synchronize runs live in a dedicated sync-<pr> group so
        # Clear stale Code Mower gate override cannot be evicted by other events, and
        # workflow_dispatch runs are head-scoped so stale dispatches cannot evict live PR runs.
        self.assertNotIn("concurrency", parsed)
        self.assertEqual(
            parsed["jobs"]["gate"]["concurrency"],
            {"group": expected_group, "cancel-in-progress": False},
        )

    def test_publication_workflow_uses_per_digest_concurrency_and_preserves_replay_guard(self):
        expected_group = (
            "group: code-mower-local-audit-publication-"
            "${{ github.event.client_payload.digest || github.run_id }}"
        )
        for label, text in (
            ("src/code_mower/templates/workflows/local-audit-publication.yml.j2", (ROOT / "src/code_mower/templates/workflows/local-audit-publication.yml.j2").read_text(encoding="utf-8")),
            (".github/workflows/local-audit-publication.yml", _render_starter_workflow(".github/workflows/local-audit-publication.yml")),
        ):
            self.assertIn(expected_group, text, label)
            self.assertIn("cancel-in-progress: false", text, label)
        # Distinct digests publish independently without colliding; duplicate digest still fails closed.
        codex_val = artifact(lane="codex", source_job_id=701)
        claude_val = artifact(lane="claude", source_job_id=702)
        api = MemoryGitHub(codex_val)
        api.source["jobs"].extend(source_for(claude_val)["jobs"])
        first = pub.publish(event_for(codex_val), environment(), api, now=codex_val["created_at"] + 1)
        second = pub.publish(event_for(claude_val), environment(), api, now=claude_val["created_at"] + 1)
        self.assertEqual(len(api.comments), 2)
        self.assertIn(pub.reservation(codex_val), first["body"])
        self.assertIn(pub.reservation(claude_val), second["body"])
        with self.assertRaises(pub.Refused):
            pub.publish(event_for(codex_val), environment(), api, now=codex_val["created_at"] + 2)

    def test_local_audit_workflow_has_always_gate_finalizer_when_gate_enabled(self):
        import copy
        import yaml
        from code_mower import config as cm_config, init as cm_init

        starter = ROOT / "src/code_mower/templates/code-mower.example.yml"
        cfg_with_gate = cm_config.load_config(starter)
        plan_with_gate = cm_init.render_init_plan(cfg_with_gate, config_path=str(starter))
        entry_with_gate = next(
            row
            for row in plan_with_gate.data["generated_files"]
            if row["path"] == cm_init.LOCAL_AUDIT_WORKFLOW_PATH
        )
        template_text = (
            ROOT / "src/code_mower/templates/workflows/self-hosted-local-audit.yml.j2"
        ).read_text(encoding="utf-8")
        rendered_with_gate = cm_init._render_workflow_template(template_text, entry_with_gate)

        for label, text in (("rendered_with_gate", rendered_with_gate),):
            parsed = yaml.safe_load(text)
            self.assertEqual(parsed["permissions"]["actions"], "read", label)
            finalizer = parsed["jobs"]["recompute_gate"]
            self.assertEqual(finalizer["needs"], ["prepare", "audit"], label)
            self.assertEqual(finalizer["runs-on"], "ubuntu-latest", label)
            self.assertEqual(finalizer["permissions"], {"actions": "write"}, label)
            cond = str(finalizer["if"])
            self.assertIn("always()", cond, label)
            self.assertIn("needs.audit.result != 'success'", cond, label)
            self.assertIn("needs.prepare.outputs.ready == 'true'", cond, label)
            self.assertIn("needs.prepare.outputs.pr_number != ''", cond, label)
            self.assertIn("needs.prepare.outputs.head_sha != ''", cond, label)
            step = next(
                s for s in finalizer["steps"] if s.get("name") == "Dispatch Code Mower gate recomputation"
            )
            self.assertIn("gh workflow run code-mower-gate.yml", step["run"], label)
            self.assertIn('-f "pr_number=${PR_NUMBER}"', step["run"], label)
            self.assertIn('-f "head_sha=${HEAD_SHA}"', step["run"], label)
            mint = next(s for s in finalizer["steps"] if s.get("id") == "app-token")
            self.assertEqual(
                mint["uses"],
                "actions/create-github-app-token@f418cff399f7aef4c2f0ad47e25ca7a6abbdd6fc",
                label,
            )
            self.assertEqual((mint.get("env") or {}).get("NODE_USE_ENV_PROXY"), "1", label)
            self.assertEqual(mint["with"].get("permission-actions"), "write", label)
            self.assertNotIn("permission-contents", mint["with"], label)

        # Informational-only installations do not generate code-mower-gate.yml and must omit recompute_gate.
        cfg_info_only = copy.deepcopy(cfg_with_gate)
        for lane in cfg_info_only["lanes"].values():
            if isinstance(lane, dict):
                lane["merge_authority"] = False
                lane["informational"] = True
        plan_info_only = cm_init.render_init_plan(cfg_info_only, config_path=str(starter))
        self.assertFalse(
            any(row["path"] == cm_init.GATE_WORKFLOW_PATH for row in plan_info_only.data["generated_files"])
        )
        entry_info_only = next(
            row
            for row in plan_info_only.data["generated_files"]
            if row["path"] == cm_init.LOCAL_AUDIT_WORKFLOW_PATH
        )
        rendered_info_only = cm_init._render_workflow_template(template_text, entry_info_only)
        parsed_info_only = yaml.safe_load(rendered_info_only)
        self.assertNotIn("recompute_gate", parsed_info_only["jobs"])

    def test_generated_helpers_and_manifest_are_current(self):
        for name in (
            "audit_publication.py",
            "audit_labeler_lib.py",
            "trailer_comment_labeler.py",
            "lane_configs/__init__.py",
            "lane_configs/antigravity_cli.py",
            "lane_configs/claude.py",
            "lane_configs/codex.py",
        ):
            self.assertEqual(
                (ROOT / "tools" / name).read_bytes(), (ROOT / "src/code_mower" / name).read_bytes()
            )
        self.assertEqual(
            (ROOT / "code-mower-package-manifest.json").read_text(),
            package.committed_package_manifest_text(
                package.generate_committed_package_manifest(ROOT)
            ),
        )


class StructuredFindingsPublicationTests(unittest.TestCase):
    PUBLIC_REPO = REPOSITORY | {"private": False}
    PRIVATE_REPO = REPOSITORY | {"private": True}

    def _local_blocked(self, lane="claude", *, findings=None, comment_extra=""):
        value = artifact(lane, verdict="BLOCKED", created_at=NOW)
        body = (
            f"## {lane.title()} audit (merge-authority lane)\n\n"
            f"Head SHA: `{HEAD}`\n"
            "Findings: P0=0, P1=1, P2=0, P3=0\n\n"
            "Summary:\nRaw prose that must never leave the runner.\n\n"
            "Findings:\n\n"
            "- [P1] Missing auth check on webhook route -- `src/webhook.py:42`\n"
            f"{comment_extra}\n"
            f"{pub.trailer(value)}\n"
        )
        local = {
            "schema": "code_mower.auditVerdictArtifact.v1",
            "repo": REPO,
            "pr_number": 42,
            "lane_id": lane + "-audit",
            "head_sha_start": HEAD,
            "head_sha_end": HEAD,
            "verdict": "BLOCKED",
            "created_at": datetime_text(NOW),
            "trailer": pub.trailer(value),
            "comment_body": body,
            "posted_comment_url": None,
            "source_run_id": 700,
            "source_run_attempt": 1,
            "source_job_id": 701,
        }
        if findings is not None:
            local["findings"] = findings
        return local

    def test_config_validation_for_publication_include_structured_findings(self):
        starter = ROOT / "src/code_mower/templates/code-mower.example.yml"
        base = config.load_config(starter)
        self.assertEqual(config.validate_config(base), [])
        self.assertEqual(
            config.publication_settings_from_config(base),
            {"include_structured_findings": False},
        )

        enabled = deepcopy(base) | {"publication": {"include_structured_findings": True}}
        self.assertEqual(config.validate_config(enabled), [])
        self.assertEqual(
            config.publication_settings_from_config(enabled),
            {"include_structured_findings": True},
        )

        bad_type = deepcopy(base) | {"publication": {"include_structured_findings": "true"}}
        issues = config.validate_config(bad_type)
        self.assertTrue(
            any(i.path == "publication.include_structured_findings" for i in issues),
            issues,
        )

        bad_key = deepcopy(base) | {"publication": {"unknown_flag": True}}
        issues = config.validate_config(bad_key)
        self.assertTrue(any(i.path == "publication.unknown_flag" for i in issues), issues)

        with tempfile.TemporaryDirectory() as tmp:
            cfg_true = Path(tmp) / "true.yml"
            cfg_true.write_text(
                "version: 1\npublication:\n  include_structured_findings: true # opt-in\n",
                encoding="utf-8",
            )
            self.assertTrue(pub.read_publication_include_structured_findings(cfg_true))

            cfg_cap_true = Path(tmp) / "cap_true.yml"
            cfg_cap_true.write_text(
                "version: 1\npublication:\n  include_structured_findings: True\n",
                encoding="utf-8",
            )
            self.assertTrue(pub.read_publication_include_structured_findings(cfg_cap_true))

            cfg_cap_false = Path(tmp) / "cap_false.yml"
            cfg_cap_false.write_text(
                "version: 1\npublication:\n  include_structured_findings: False\n",
                encoding="utf-8",
            )
            self.assertFalse(pub.read_publication_include_structured_findings(cfg_cap_false))

            for scalar in ("None", "null", "~", "{}"):
                cfg_null = Path(tmp) / f"null_{scalar.replace('{', 'b').replace('}', 'b')}.yml"
                cfg_null.write_text(f"version: 1\npublication: {scalar}\n", encoding="utf-8")
                self.assertFalse(pub.read_publication_include_structured_findings(cfg_null))

            # Whitespace before ':' and consistent root indentation match _YamlSubsetParser.
            cfg_spaced = Path(tmp) / "spaced.yml"
            cfg_spaced.write_text(
                "version: 1\npublication :\n  include_structured_findings : true\n",
                encoding="utf-8",
            )
            self.assertTrue(pub.read_publication_include_structured_findings(cfg_spaced))

            cfg_indented_root = Path(tmp) / "indented_root.yml"
            cfg_indented_root.write_text(
                "  version: 1\n  publication:\n    include_structured_findings : true\n",
                encoding="utf-8",
            )
            self.assertTrue(pub.read_publication_include_structured_findings(cfg_indented_root))

            cfg_indented_null = Path(tmp) / "indented_null.yml"
            cfg_indented_null.write_text(
                "  version: 1\n  publication : None\n",
                encoding="utf-8",
            )
            self.assertFalse(pub.read_publication_include_structured_findings(cfg_indented_null))

            cfg_indented_nested = Path(tmp) / "indented_nested.yml"
            cfg_indented_nested.write_text(
                "  version: 1\n  publication:\n    other:\n      include_structured_findings: true\n",
                encoding="utf-8",
            )
            with self.assertRaises(pub.Refused) as ctx:
                pub.read_publication_include_structured_findings(cfg_indented_nested)
            self.assertEqual(pub.refusal_code(ctx.exception), "INVALID_PUBLICATION_CONFIG")

            # Duplicate include_structured_findings keys or duplicate publication blocks fail closed.
            cfg_dup_key = Path(tmp) / "dup_key.yml"
            cfg_dup_key.write_text(
                "version: 1\npublication:\n  include_structured_findings: true\n  include_structured_findings: false\n",
                encoding="utf-8",
            )
            with self.assertRaises(pub.Refused):
                pub.read_publication_include_structured_findings(cfg_dup_key)

            cfg_dup_block = Path(tmp) / "dup_block.yml"
            cfg_dup_block.write_text(
                "version: 1\npublication:\n  include_structured_findings: true\n"
                "audit:\n  max_diff_bytes: 180000\n"
                "publication:\n  include_structured_findings: false\n",
                encoding="utf-8",
            )
            with self.assertRaises(pub.Refused):
                pub.read_publication_include_structured_findings(cfg_dup_block)

            # Unrecognized keys inside `publication:` (nested or sibling) fail closed to match config.py.
            for name, content in (
                (
                    "nested.yml",
                    "version: 1\npublication:\n  other:\n    include_structured_findings: true\n",
                ),
                (
                    "unknown_only.yml",
                    "version: 1\npublication:\n  unknown_flag: true\n",
                ),
                (
                    "unknown_with_valid.yml",
                    "version: 1\npublication:\n  include_structured_findings: true\n  extra_key: false\n",
                ),
            ):
                cfg_unknown = Path(tmp) / name
                cfg_unknown.write_text(content, encoding="utf-8")
                with self.subTest(name=name), self.assertRaises(pub.Refused) as ctx:
                    pub.read_publication_include_structured_findings(cfg_unknown)
                self.assertEqual(pub.refusal_code(ctx.exception), "INVALID_PUBLICATION_CONFIG")

            cfg_invalid = Path(tmp) / "invalid.yml"
            cfg_invalid.write_text(
                "version: 1\npublication:\n  include_structured_findings: yes\n",
                encoding="utf-8",
            )
            with self.assertRaises(pub.Refused):
                pub.read_publication_include_structured_findings(cfg_invalid)

            cfg_link = Path(tmp) / "link.yml"
            cfg_link.symlink_to(cfg_true)
            with self.assertRaises(pub.Refused):
                pub.read_publication_include_structured_findings(cfg_link)

    def test_default_off_remains_metadata_only_even_on_public_repo(self):
        local = self._local_blocked(
            findings=[
                {
                    "finding_id": "F1",
                    "severity": "P1",
                    "file": "src/webhook.py",
                    "line": 42,
                    "title": "Missing auth check on webhook route",
                    "detail": "Full detail must stay local",
                }
            ]
        )
        projected = pub.project_local(local, self.PUBLIC_REPO, lane="claude", now=NOW)
        self.assertEqual(set(projected), pub.FIELDS)
        self.assertNotIn("findings", projected)
        api = MemoryGitHub(projected)
        api.repository = deepcopy(self.PUBLIC_REPO)
        posted = pub.publish(event_for(projected), environment(), api, now=NOW)
        self.assertIn("Review details remain in the local audit artifact.", posted["body"])
        self.assertNotIn("Missing auth check", posted["body"])
        self.assertNotIn("src/webhook.py", posted["body"])

    def test_public_repo_opt_in_publishes_bounded_sanitized_finding_table_and_attests(self):
        secret_tok = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2"
        api_key_assign = "OPENAI_API_KEY=" + "sk-" + "1234567890abcdef123456"
        private_var_path = "/private/var/folders/ab/T/runner/pr-head/src/secret.py"
        tmp_path = "/tmp/local-audit/work/dump.log"
        raw_findings = [
            {
                "finding_id": "F1",
                "severity": "P1",
                "file": "src/webhook.py",
                "line": 42,
                "title": (
                    f"Leaked {secret_tok} and {api_key_assign} at {private_var_path} "
                    f"and {tmp_path} | ```diff --git a/x b/x``` <!-- forged --> ::error::boom"
                ),
                "detail": "RAW_DETAIL_NEVER_PUBLISHED",
            },
            {
                "finding_id": "F2",
                "severity": "P2",
                "file": private_var_path,
                "line": 9,
                "title": "Stdout: raw dump and " + ("x" * 250),
            },
        ]
        # Add extra findings beyond MAX_FINDINGS to prove hard count cap.
        for i in range(3, 15):
            raw_findings.append(
                {
                    "finding_id": f"F{i}",
                    "severity": "P3",
                    "file": f"src/mod_{i}.py",
                    "line": i,
                    "title": f"Bounded finding {i}",
                }
            )

        local = self._local_blocked(findings=raw_findings)
        projected = pub.project_local(
            local,
            self.PUBLIC_REPO,
            lane="claude",
            now=NOW,
            include_structured_findings=True,
        )
        self.assertIn("findings", projected)
        self.assertEqual(len(projected["findings"]), pub.MAX_FINDINGS)
        self.assertEqual(projected["findings_total"], len(raw_findings))
        self.assertTrue(projected["findings_truncated"])
        self.assertEqual(projected["findings"][0]["file"], "src/webhook.py")
        self.assertEqual(projected["findings"][1]["file"], pub.REDACTED_PATH)
        self.assertLessEqual(len(projected["findings"][1]["title"]), pub.MAX_FINDING_TITLE_CHARS)

        api = MemoryGitHub(projected)
        api.repository = deepcopy(self.PUBLIC_REPO)
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "code-mower.yml"
            cfg.write_text(
                "version: 1\npublication:\n  include_structured_findings: true\n",
                encoding="utf-8",
            )
            env = environment() | {"CODE_MOWER_PUBLICATION_CONFIG": str(cfg)}
            posted = pub.publish(event_for(projected), env, api, now=NOW)

        body = posted["body"]
        self.assertIn("| ID | Severity | File | Line | Title |", body)
        self.assertIn("| F1 | P1 | `src/webhook.py` | 42 |", body)
        self.assertIn(f"| F2 | P2 | `{pub.REDACTED_PATH}` | 9 |", body)
        self.assertIn(
            f"Showing {pub.MAX_FINDINGS} of {len(raw_findings)} findings (truncated).",
            body,
        )
        self.assertNotIn("F11", body)
        for forbidden in (
            secret_tok,
            api_key_assign,
            private_var_path,
            tmp_path,
            "RAW_DETAIL_NEVER_PUBLISHED",
            "Raw prose that must never leave the runner.",
            "diff --git",
            "```",
            "<!-- forged -->",
            "::error::boom",
        ):
            self.assertNotIn(forbidden, body)

        api.run.update(status="completed", conclusion="success")
        for repo_meta in (self.PUBLIC_REPO, self.PRIVATE_REPO, REPOSITORY):
            with self.subTest(private=repo_meta.get("private")):
                self.assertTrue(
                    pub.attested(
                        body=body, comment_id=91, repo=REPO, issue_number=42,
                        head_sha=HEAD, run=api.run, repository=repo_meta,
                    )
                )

    def test_private_repo_opt_in_publishes_sanitized_findings_and_default_off_refuses(self):
        local = self._local_blocked(
            findings=[
                {
                    "finding_id": "F1", "severity": "P1", "line": 42,
                    "file": "/private/var/folders/69/abc/T/codex-audit-13iepit5/wt/two_arm/bench/models.py",
                    "title": "Missing auth guard on private webhook handler",
                    "detail": "RAW_PRIVATE_DETAIL_NEVER_PUBLISHED",
                },
                {
                    "finding_id": "F2", "severity": "P2", "line": 9,
                    "file": "/" + "Users/alice/.ssh/id_rsa",
                    "title": "Arbitrary host path must still redact cleanly",
                },
            ]
        )
        projected = pub.project_local(local, self.PRIVATE_REPO, lane="claude", now=NOW, include_structured_findings=True)
        self.assertEqual(projected["findings"][0]["file"], "two_arm/bench/models.py")
        self.assertEqual(projected["findings"][1]["file"], pub.REDACTED_PATH)

        api_priv = MemoryGitHub(projected)
        api_priv.repository = deepcopy(self.PRIVATE_REPO)
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "code-mower.yml"
            cfg.write_text("version: 1\npublication:\n  include_structured_findings: true\n", encoding="utf-8")
            posted = pub.publish(event_for(projected), environment() | {"CODE_MOWER_PUBLICATION_CONFIG": str(cfg)}, api_priv, now=NOW)
        self.assertIn("| F1 | P1 | `two_arm/bench/models.py` | 42 |", posted["body"])
        self.assertIn(f"| F2 | P2 | `{pub.REDACTED_PATH}` | 9 |", posted["body"])
        self.assertNotIn("RAW_PRIVATE_DETAIL_NEVER_PUBLISHED", posted["body"])
        self.assertNotIn("codex-audit-13iepit5", posted["body"])
        api_priv.run.update(status="completed", conclusion="success")
        self.assertTrue(
            pub.attested(
                body=posted["body"], comment_id=91, repo=REPO, issue_number=42,
                head_sha=HEAD, run=api_priv.run, repository=self.PRIVATE_REPO,
            )
        )

        # Default-off (include_structured_findings: false) still refuses on both private and public repos.
        for repo_meta in (self.PRIVATE_REPO, self.PUBLIC_REPO):
            with self.subTest(private=repo_meta.get("private")):
                api_off = MemoryGitHub(projected)
                api_off.repository = deepcopy(repo_meta)
                with self.assertRaises(pub.Refused) as ctx:
                    pub.publish(event_for(projected), environment(), api_off, now=NOW, include_structured_findings=False)
                self.assertEqual(pub.refusal_code(ctx.exception), "STRUCTURED_FINDINGS_NOT_ENABLED")
                self.assertEqual(api_off.writes, [])

    def test_sanitize_finding_file_strips_temp_worktree_prefixes_and_blocks_traversal_or_arbitrary_paths(self):
        valid_cases = (
            ("/private/var/folders/69/abc/T/codex-audit-13iepit5/wt/two_arm/bench/models.py", "two_arm/bench/models.py"),
            ("/var/folders/69/abc_123/T/codex-audit-13iepit5/wt/src/app.py", "src/app.py"),
            ("/tmp/claude-audit-xyz/wt/src/app.py", "src/app.py"),
            ("/var/tmp/codex-audit-xyz_99/wt/./src/service.py", "src/service.py"),
            ("/private" + "/tmp/code-mower-audit-abc123/wt/pkg/wt/mod.py", "pkg/wt/mod.py"),
            ("/" + "Users/runner/work/_temp/codex-audit-abc123/wt/src/app.py", "src/app.py"),
        )
        for raw, expected in valid_cases:
            with self.subTest(raw=raw):
                self.assertEqual(pub.sanitize_finding_file(raw), expected)

        unsafe_cases = (
            "/tmp/codex-audit-abc/wt/../../etc/passwd", "/tmp/codex-audit-abc/wt/foo/../../etc/passwd",
            "/tmp/codex-audit-abc/wt//etc/passwd", "/tmp/codex-audit-abc/wt/",
            "/tmp/codex-audit-abc/wt/C:/Windows/win.ini", "/tmp/codex-audit-abc/wt/~/.ssh/id_rsa",
            "/tmp/codex-audit-abc/wt/src/app.py\x00", "/tmp/../../etc/codex-audit-abc/wt/passwd",
            "/tmp/./codex-audit-abc/wt/src/app.py", "/" + "Users/alice/.ssh/id_rsa",
            "/" + "Users/alice/.ssh/codex-audit-abc/wt/id_rsa", "/etc/passwd",
            "/tmp/other/wt/src/app.py", "/private/var/folders/69/abc/T/other/file.py",
            "file:///tmp/codex-audit-abc/wt/src/app.py",
        )
        for raw in unsafe_cases:
            with self.subTest(raw=raw):
                self.assertEqual(pub.sanitize_finding_file(raw), pub.REDACTED_PATH)

        # Raw temp-worktree paths must STILL fail closed if passed un-sanitized to validate().
        base = artifact(verdict="BLOCKED")
        raw_wt = [{"finding_id": "F1", "severity": "P1", "file": "/tmp/codex-audit-abc/wt/src/app.py", "line": 1, "title": "Raw host path"}]
        with self.assertRaises(pub.Refused):
            text = pub.canonical(base | {"findings": raw_wt})
            pub.validate(text, pub.digest(text), now=NOW)

    def test_attested_preserves_backward_compatibility_with_legacy_findings_heading(self):
        local = self._local_blocked(
            findings=[{"finding_id": "F1", "severity": "P1", "file": "src/app.py", "line": 10, "title": "Legacy heading finding"}]
        )
        projected = pub.project_local(local, self.PUBLIC_REPO, lane="claude", now=NOW, include_structured_findings=True)
        run = run_for(projected, status="completed", conclusion="success")
        legacy_body = pub.render(projected, run, 91, opt_in_label=pub.LEGACY_FINDINGS_OPT_IN_LABEL)
        self.assertIn("Sanitized findings summary (public repository opt-in;", legacy_body)
        self.assertTrue(
            pub.attested(
                body=legacy_body, comment_id=91, repo=REPO, issue_number=42,
                head_sha=HEAD, run=run, repository=self.PUBLIC_REPO,
            )
        )
        # Tampering with a legacy-heading body MUST still fail closed.
        tampered = legacy_body.replace("Legacy heading finding", "Tampered finding", 1)
        self.assertFalse(
            pub.attested(
                body=tampered, comment_id=91, repo=REPO, issue_number=42,
                head_sha=HEAD, run=run, repository=self.PUBLIC_REPO,
            )
        )

    def test_submit_retries_legacy_unstripped_worktree_sealed_artifact(self):
        import base64

        now_ts = int(time.time())
        local = self._local_blocked(
            lane="codex",
            findings=[{
                "finding_id": "F1", "severity": "P1", "line": 12,
                "file": "/tmp/codex-audit-legacy1/wt/src/app.py",
                "title": "Legacy sealed temp-worktree finding",
            }],
        )
        local["created_at"] = datetime_text(now_ts)
        legacy_value = pub.project_local(
            local, self.PUBLIC_REPO, lane="codex", now=now_ts,
            include_structured_findings=True, strip_worktree_prefix=False,
        )
        self.assertEqual(legacy_value["findings"][0]["file"], pub.REDACTED_PATH)

        class LegacyRetryGitHub(MemoryGitHub):
            def __init__(self, value, yaml_text, pub_env=None):
                super().__init__(value)
                self.repository = deepcopy(StructuredFindingsPublicationTests.PUBLIC_REPO)
                self.yaml_text = yaml_text
                self.pub_env = pub_env or {}

            def request(self, path, *, method="GET", body=None):
                if method == "GET" and path == "/contents/code-mower.yml?ref=main":
                    return {
                        "type": "file", "encoding": "base64",
                        "size": len(self.yaml_text.encode("utf-8")),
                        "content": base64.b64encode(self.yaml_text.encode("utf-8")).decode("ascii"),
                    }
                if method == "POST" and path == "/dispatches" and self.pub_env:
                    self.writes.append((method, path, body))
                    pub.publish(
                        {"action": pub.EVENT, "repository": self.repository, "client_payload": body["client_payload"]},
                        environment() | self.pub_env,
                        self,
                        now=now_ts,
                    )
                    self.run.update(status="completed", conclusion="success")
                    return None
                return super().request(path, method=method, body=body)

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "code-mower.yml"
            cfg.write_text("version: 1\npublication:\n  include_structured_findings: true\n", encoding="utf-8")
            artifact_path = Path(tmp) / "verdict.json"
            artifact_path.write_text(json.dumps(local), encoding="utf-8")
            api = LegacyRetryGitHub(
                legacy_value,
                "version: 1\npublication:\n  include_structured_findings: true\n",
                pub_env={"CODE_MOWER_PUBLICATION_CONFIG": str(cfg)},
            )
            posted = pub.submit(artifact_path, token="fixture", lane="codex", io=api, sleep=lambda _: None)
            outbound = next(w[2] for w in api.writes if w[1] == "/dispatches")
            self.assertEqual(outbound["client_payload"]["digest"], pub.digest(pub.canonical(legacy_value)))
            self.assertIn(f"| F1 | P1 | `{pub.REDACTED_PATH}` | 12 |", posted["body"])

            # Revoked default-branch opt-in still refuses legacy-sealed findings with STRUCTURED_FINDINGS_NOT_ENABLED.
            api_revoked = LegacyRetryGitHub(legacy_value, "version: 1\npublication:\n  include_structured_findings: false\n")
            with self.assertRaises(pub.Refused) as ctx:
                pub.submit(artifact_path, token="fixture", lane="codex", io=api_revoked, sleep=lambda _: None)
            self.assertEqual(pub.refusal_code(ctx.exception), "STRUCTURED_FINDINGS_NOT_ENABLED")
            self.assertEqual(api_revoked.writes, [])

    def test_seal_and_comment_tampering_on_findings_is_rejected(self):
        local = self._local_blocked(
            findings=[
                {
                    "finding_id": "F1",
                    "severity": "P1",
                    "file": "src/webhook.py",
                    "line": 42,
                    "title": "Original blocking finding",
                }
            ]
        )
        projected = pub.project_local(
            local,
            self.PUBLIC_REPO,
            lane="claude",
            now=NOW,
            include_structured_findings=True,
        )
        tampered = deepcopy(projected)
        tampered["findings"][0]["title"] = "Tampered finding in transit"

        # Source job sealed `projected`; submitting `tampered` (even with recomputed
        # client_payload digest) fails source seal verification.
        api = MemoryGitHub(projected)
        api.repository = deepcopy(self.PUBLIC_REPO)
        with self.assertRaises(pub.Refused) as ctx:
            pub.publish(
                event_for(tampered),
                environment(),
                api,
                now=NOW,
                include_structured_findings=True,
            )
        self.assertEqual(
            pub.refusal_code(ctx.exception), "SOURCE_REVIEWER_SEAL_MISSING_OR_AMBIGUOUS"
        )
        self.assertEqual(api.writes, [])

        # Editing the rendered table in a published comment breaks attestation.
        posted = pub.publish(
            event_for(projected),
            environment(),
            api,
            now=NOW,
            include_structured_findings=True,
        )
        api.run.update(status="completed", conclusion="success")
        edited_body = posted["body"].replace(
            "Original blocking finding", "Edited table text", 1
        )
        self.assertFalse(
            pub.attested(
                body=edited_body,
                comment_id=91,
                repo=REPO,
                issue_number=42,
                head_sha=HEAD,
                run=api.run,
                repository=self.PUBLIC_REPO,
            )
        )

    def test_adversarial_unredacted_findings_rejected_by_validate(self):
        base = artifact(verdict="BLOCKED")
        unsafe_findings = [
            [{"finding_id": "F1", "severity": "P1", "file": "/private/var/folders/x/a.py", "line": 1, "title": "ok"}],
            [{"finding_id": "F1", "severity": "P1", "file": "/tmp/work/a.py", "line": 1, "title": "ok"}],
            [{"finding_id": "F1", "severity": "P1", "file": "/srv/ci/workspace/src/app.py", "line": 1, "title": "ok"}],
            [{"finding_id": "F1", "severity": "P1", "file": "src/a.py", "line": 1, "title": "path /srv/ci/workspace/src/app.py leaked"}],
            [{"finding_id": "F1", "severity": "P1", "file": "src/a.py", "line": 1, "title": "path /mnt/builds/repo/file.py leaked"}],
            [{"finding_id": "F1", "severity": "P1", "file": "src/a.py", "line": 1, "title": r"path C:\builds\repo\app.py leaked"}],
            [{"finding_id": "F1", "severity": "P1", "file": "src/a.py", "line": 1, "title": r"path \\fileserver\share\app.py leaked"}],
            [{"finding_id": "F1", "severity": "P1", "file": "../escape.py", "line": 1, "title": "ok"}],
            [{"finding_id": "F1", "severity": "P1", "file": "src/a.py", "line": 1, "title": "leaks ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2"}],
            [{"finding_id": "F1", "severity": "P1", "file": "src/a.py", "line": 1, "title": "-----BEGIN " + "RSA PRIVATE KEY-----"}],
            [{"finding_id": "F1", "severity": "P1", "file": "src/a.py", "line": 1, "title": "diff --git a/x b/x"}],
            [{"finding_id": "F1", "severity": "P1", "file": "src/a.py", "line": 1, "title": "@@ -1,2 +1,2 @@ hunk"}],
            [{"finding_id": "F1", "severity": "P1", "file": "src/a.py", "line": 1, "title": "```python code```"}],
            [{"finding_id": "F1", "severity": "P1", "file": "src/a.py", "line": 1, "title": "transcript: raw"}],
            [{"finding_id": "F1", "severity": "P1", "file": "src/a.py", "line": 1, "title": "has | pipe"}],
            [{"finding_id": "F1", "severity": "P1", "file": "src/a.py", "line": 1, "title": "<!-- comment -->"}],
            [{"finding_id": "F1", "severity": "P1", "file": "src/a.py", "line": 1, "title": "line1\nline2"}],
            [{"finding_id": "F1", "severity": "P1", "file": "src/a.py", "line": 1, "title": "see [evil](https://evil.example)"}],
            [{"finding_id": "F1", "severity": "P1", "file": "src/a.py", "line": 1, "title": "![img](https://evil.example/a.png)"}],
            [{"finding_id": "F1", "severity": "P1", "file": "src/a.py", "line": 1, "title": "<script>alert(1)</script>"}],
            [{"finding_id": "F1", "severity": "P1", "file": "src/a.py", "line": 1, "title": "ping @octocat about issue"}],
            [{"finding_id": "F1", "severity": "P1", "file": "src/a.py", "line": 1, "title": "ping @org/security-team"}],
            [{"finding_id": "F1", "severity": "P1", "file": "src/a.py", "line": 1, "title": "<https://evil.example>"}],
            # Code excerpts, quoted literals, inline backtick code, high-entropy tokens, control chars, and >120 chars.
            [{"finding_id": "F1", "severity": "P1", "file": "src/a.py", "line": 1, "title": "if (x = 1) { return 0; }"}],
            [{"finding_id": "F1", "severity": "P1", "file": "src/a.py", "line": 1, "title": "assign token = value"}],
            [{"finding_id": "F1", "severity": "P1", "file": "src/a.py", "line": 1, "title": 'leaked "quoted_literal" here'}],
            [{"finding_id": "F1", "severity": "P1", "file": "src/a.py", "line": 1, "title": "leaked 'single_quoted' here"}],
            [{"finding_id": "F1", "severity": "P1", "file": "src/a.py", "line": 1, "title": "calls `secret_fn()` directly"}],
            [{"finding_id": "F1", "severity": "P1", "file": "src/a.py", "line": 1, "title": "token AbCdEf0123456789XyZ987 leaked"}],
            [{"finding_id": "F1", "severity": "P1", "file": "src/a.py", "line": 1, "title": "jwt eyJhbGciOiJIUzI1NiIsInR5cCI6"}],
            [{"finding_id": "F1", "severity": "P1", "file": "src/a.py", "line": 1, "title": "digest deadbeef0123456789abcdef"}],
            [{"finding_id": "F1", "severity": "P1", "file": "src/a.py", "line": 1, "title": "control\x85char"}],
            [{"finding_id": "F1", "severity": "P1", "file": "src/a.py", "line": 1, "title": "a" * (pub.MAX_FINDING_TITLE_CHARS + 1)}],
            # Secret-shaped or arbitrary finding_id values must be rejected.
            [{"finding_id": "AKIA1234567890ABCDEF", "severity": "P1", "file": "src/a.py", "line": 1, "title": "ok"}],
            [{"finding_id": "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2", "severity": "P1", "file": "src/a.py", "line": 1, "title": "ok"}],
            [{"finding_id": "sk-proj-1234567890abcdef12", "severity": "P1", "file": "src/a.py", "line": 1, "title": "ok"}],
            [{"finding_id": "secret_value_leak", "severity": "P1", "file": "src/a.py", "line": 1, "title": "ok"}],
            # Structural / count violations
            [
                {"finding_id": f"F{i}", "severity": "P2", "file": "src/a.py", "line": i, "title": "ok"}
                for i in range(1, pub.MAX_FINDINGS + 2)
            ],
            [
                {"finding_id": "F1", "severity": "P1", "file": "src/a.py", "line": 1, "title": "a"},
                {"finding_id": "F1", "severity": "P1", "file": "src/b.py", "line": 2, "title": "b"},
            ],
            [{"finding_id": "F1", "severity": "P1", "file": "src/a.py", "line": 1, "title": "a", "detail": "extra"}],
        ]
        for findings in unsafe_findings:
            with self.subTest(findings=findings[0]), self.assertRaises(pub.Refused):
                text = pub.canonical(base | {"findings": findings})
                pub.validate(text, pub.digest(text), now=NOW)

    def test_sanitize_preserves_legitimate_a_b_prefixes_and_neutralizes_markdown_html_mentions(self):
        self.assertEqual(pub.sanitize_finding_file("a/service.py"), "a/service.py")
        self.assertEqual(pub.sanitize_finding_file("b/handler.py"), "b/handler.py")
        self.assertEqual(pub.sanitize_finding_file("./a/service.py"), "a/service.py")
        self.assertEqual(
            pub.sanitize_finding_file("a/service.py", strip_diff_prefix=True),
            "service.py",
        )

        # Legitimate math comparisons without assignment stay readable.
        math_title = pub.sanitize_finding_title("Missing validation when seats < 1 or total < 0")
        self.assertEqual(math_title, "Missing validation when seats < 1 or total < 0")
        pub.validate_findings(
            [{"finding_id": "F1", "severity": "P1", "file": "a/billing.py", "line": 10, "title": math_title}]
        )

        # Markdown links/images, HTML tags, autolinks, and @mentions are neutralized.
        cleaned = pub.sanitize_finding_title(
            "Check [docs](https://evil.example) ![x](https://evil.example/p.png) "
            "<img src=x> <https://evil.example> notify @octocat and @org/team"
        )
        for forbidden in ("https://evil.example", "![", "](", "<img", "@octocat", "@org/team"):
            self.assertNotIn(forbidden, cleaned)
        self.assertIn("docs", cleaned)
        self.assertIn("octocat", cleaned)
        pub.validate_findings(
            [{"finding_id": "F1", "severity": "P2", "file": "b/handler.py", "line": 5, "title": cleaned}]
        )
        # Stable hashed finding IDs (20-char digest from decisions.stable_finding_id) remain
        # accepted end-to-end, while secret-shaped IDs are replaced.
        from code_mower.decisions import stable_finding_id
        from code_mower.provider_runners.verdict_artifacts import write_audit_verdict_artifact

        expected_claude_id = stable_finding_id("claude", "Second valid title", "b/handler.py")
        self.assertRegex(expected_claude_id, r"^claude:[0-9a-f]{20}$")
        pub.validate_findings(
            [{"finding_id": expected_claude_id, "severity": "P1", "file": "b/handler.py", "line": 10, "title": "ok"}]
        )
        sanitized, _ = pub.extract_sanitized_findings(
            {
                "findings": [
                    {
                        "finding_id": "AKIA1234567890ABCDEF",
                        "severity": "P1",
                        "file": "a/billing.py",
                        "line": 10,
                        "title": "Valid title",
                    },
                    {
                        "finding_id": expected_claude_id,
                        "severity": "P2",
                        "file": "b/handler.py",
                        "line": 20,
                        "title": "Second valid title",
                    },
                ]
            }
        )
        self.assertEqual(sanitized[0]["finding_id"], "F1")
        self.assertEqual(sanitized[1]["finding_id"], expected_claude_id)

        # write_audit_verdict_artifact computes stable <lane>:<hex> IDs matching decisions.py.
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"CODE_MOWER_VERDICT_ARTIFACT_DIR": tmp}):
                saved = write_audit_verdict_artifact(
                    lane_id="codex-audit",
                    repo=REPO,
                    pr_number=42,
                    head_sha_start=HEAD,
                    head_sha_end=HEAD,
                    verdict="BLOCKED",
                    trailer=pub.trailer(artifact("codex", verdict="BLOCKED")),
                    comment_body="## Codex audit (merge-authority lane)\n\n",
                    findings=[
                        {
                            "severity": "P1",
                            "file": "b/handler.py",
                            "line": 20,
                            "title": "Second valid title",
                        }
                    ],
                )
            assert saved is not None
            stored = json.loads(saved.read_text(encoding="utf-8"))
            expected_codex_id = stable_finding_id("codex", "Second valid title", "b/handler.py")
            self.assertEqual(stored["findings"][0]["finding_id"], expected_codex_id)
            extracted, _ = pub.extract_sanitized_findings(stored)
            self.assertEqual(extracted[0]["finding_id"], expected_codex_id)

    def test_legacy_comment_body_retains_stable_finding_ids_and_spaced_file_locations(self):
        from code_mower.decisions import render_audit_findings_marker, stable_finding_id

        stable_id_1 = stable_finding_id("claude", "Broken link in guide", "docs/my file.md")
        stable_id_2 = stable_finding_id("claude", "Missing guard", "src/app.py")

        # 1. Bullet fallback without embedded marker preserves `Finding ID:` lines and
        #    parses backtick-delimited paths containing spaces (sanitizing the file path
        #    without dropping the finding).
        legacy_bullets = {
            "verdict": "BLOCKED",
            "comment_body": (
                "## Claude audit (merge-authority lane)\n\n"
                "Findings:\n\n"
                "- [P1] Broken link in guide -- `docs/my file.md:12`\n"
                f"  Finding ID: `{stable_id_1}`\n"
                "  Detail text.\n"
                "- [P2] Missing guard -- `src/app.py:45`\n"
                f"  Finding ID: `{stable_id_2}`\n"
                "- [P2] Secret ID must be replaced -- `src/other.py:8`\n"
                "  Finding ID: `AKIA1234567890ABCDEF`\n"
            ),
        }
        extracted, total = pub.extract_sanitized_findings(legacy_bullets)
        self.assertEqual(total, 3)
        self.assertEqual(len(extracted), 3)
        self.assertEqual(extracted[0]["finding_id"], stable_id_1)
        self.assertEqual(extracted[0]["line"], 12)
        self.assertEqual(extracted[0]["file"], pub.REDACTED_PATH)
        self.assertEqual(extracted[0]["title"], "Broken link in guide")
        self.assertEqual(extracted[1]["finding_id"], stable_id_2)
        self.assertEqual(extracted[1]["file"], "src/app.py")
        self.assertEqual(extracted[1]["line"], 45)
        self.assertEqual(extracted[2]["finding_id"], "F3")
        pub.validate_findings(extracted)

        # 2. Embedded CODE_MOWER_AUDIT_FINDINGS marker is decoded and retains stable IDs.
        marker = render_audit_findings_marker(
            lane="codex",
            findings=[
                {
                    "severity": "P1",
                    "title": "Spaced path finding",
                    "file": "docs/my file.md",
                    "line": 12,
                }
            ],
            complete=True,
        )
        expected_marker_id = stable_finding_id("codex", "Spaced path finding", "docs/my file.md")
        legacy_marker = {
            "verdict": "BLOCKED",
            "comment_body": f"## Codex audit (merge-authority lane)\n\n{marker}\n",
        }
        marker_extracted, marker_total = pub.extract_sanitized_findings(legacy_marker)
        self.assertEqual(marker_total, 1)
        self.assertEqual(marker_extracted[0]["finding_id"], expected_marker_id)
        self.assertEqual(marker_extracted[0]["line"], 12)
        self.assertEqual(marker_extracted[0]["file"], pub.REDACTED_PATH)
        pub.validate_findings(marker_extracted)

    def test_large_codex_verdict_artifact_stays_within_1mib_reader_limit(self):
        from code_mower import mcp_server
        from code_mower.provider_runners.verdict_artifacts import (
            MAX_ARTIFACT_FINDINGS,
            MAX_LOCAL_ARTIFACT_BYTES,
            write_audit_verdict_artifact,
        )

        # 1. Large ~850 KiB comment_body + 60 findings with huge detail blobs must omit detail,
        #    cap findings count, stay <= 1 MiB, and load cleanly via read_local() and MCP.
        large_body = (
            "## Codex audit (merge-authority lane)\n\n"
            f"Head SHA: `{HEAD}`\n"
            "Summary:\n" + ("S" * (850 * 1024)) + "\n\n"
            "Findings:\n\n"
            "- [P1] Blocking defect -- `src/core.py:12`\n\n"
            f"{pub.trailer(artifact('codex', verdict='BLOCKED'))}\n"
        )
        huge_findings = [
            {
                "severity": "P1",
                "file": f"src/file_{idx}.py",
                "line": idx,
                "title": f"Finding {idx} " + ("T" * 500),
                "detail": "D" * (20 * 1024),
            }
            for idx in range(1, 61)
        ]
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"CODE_MOWER_VERDICT_ARTIFACT_DIR": tmp}):
                path = write_audit_verdict_artifact(
                    lane_id="codex-audit",
                    repo=REPO,
                    pr_number=42,
                    head_sha_start=HEAD,
                    head_sha_end=HEAD,
                    verdict="BLOCKED",
                    trailer=pub.trailer(artifact("codex", verdict="BLOCKED")),
                    comment_body=large_body,
                    findings=huge_findings,
                )
            assert path is not None
            raw_bytes = path.read_bytes()
            self.assertLessEqual(len(raw_bytes), MAX_LOCAL_ARTIFACT_BYTES)
            loaded = pub.read_local(path)
            self.assertLessEqual(len(loaded["findings"]), MAX_ARTIFACT_FINDINGS)
            self.assertEqual(loaded["findings_total"], 60)
            self.assertTrue(loaded.get("findings_truncated"))
            self.assertTrue(all("detail" not in item for item in loaded["findings"]))
            mcp_result = mcp_server.audit_verdict_get(REPO, 42, HEAD, "codex", cache_root=tmp)
            self.assertTrue(mcp_result["found"])
            self.assertEqual(mcp_result["verdict"], "BLOCKED")
            self.assertEqual(mcp_result["finding_count"], 60)
            self.assertTrue(mcp_result["findings_truncated"])
            self.assertEqual(len(mcp_result["findings"]), pub.MAX_FINDINGS)

        # 2. Near-ceiling comment_body (~1,018 KiB) trims/omits findings so total JSON stays <= 1 MiB.
        near_ceiling_body = (
            "## Codex audit (merge-authority lane)\n\n"
            f"Head SHA: `{HEAD}`\n"
            "Summary:\n" + ("B" * (1018 * 1024)) + "\n\n"
            "- [P1] Near ceiling blocker -- `src/core.py:7`\n\n"
            f"{pub.trailer(artifact('codex', verdict='BLOCKED'))}\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"CODE_MOWER_VERDICT_ARTIFACT_DIR": tmp}):
                path2 = write_audit_verdict_artifact(
                    lane_id="codex-audit",
                    repo=REPO,
                    pr_number=42,
                    head_sha_start=HEAD,
                    head_sha_end=HEAD,
                    verdict="BLOCKED",
                    trailer=pub.trailer(artifact("codex", verdict="BLOCKED")),
                    comment_body=near_ceiling_body,
                    findings=huge_findings,
                )
            assert path2 is not None
            self.assertLessEqual(len(path2.read_bytes()), MAX_LOCAL_ARTIFACT_BYTES)
            loaded2 = pub.read_local(path2)
            self.assertEqual(loaded2["verdict"], "BLOCKED")

    def test_redacts_arbitrary_absolute_paths_and_sorts_severity_before_truncation(self):
        from code_mower import mcp_server
        from code_mower.provider_runners.verdict_artifacts import (
            MAX_ARTIFACT_FINDINGS,
            write_audit_verdict_artifact,
        )

        # 1. Arbitrary POSIX / Windows / UNC absolute paths are redacted while repo-relative paths survive.
        self.assertEqual(pub.sanitize_finding_file("/srv/ci/workspace/src/app.py"), pub.REDACTED_PATH)
        self.assertEqual(pub.sanitize_finding_file("/mnt/builds/repo/file.py"), pub.REDACTED_PATH)
        self.assertEqual(pub.sanitize_finding_file(r"\\fileserver\share\app.py"), pub.REDACTED_PATH)
        self.assertEqual(pub.sanitize_finding_file("src/foo.py"), "src/foo.py")

        redacted_title = pub.sanitize_finding_title(
            "Leak at /srv/ci/workspace/src/app.py and /mnt/builds/repo/file.py "
            r"plus C:\builds\app.py and \\fileserver\share\secret.txt, see src/foo.py"
        )
        for leaked in (
            "/srv/ci/workspace/src/app.py",
            "/mnt/builds/repo/file.py",
            r"C:\builds\app.py",
            r"\\fileserver\share\secret.txt",
        ):
            self.assertNotIn(leaked, redacted_title)
        self.assertIn("src/foo.py", redacted_title)
        pub.validate_findings(
            [{"finding_id": "F1", "severity": "P1", "file": "src/foo.py", "line": 3, "title": redacted_title}]
        )

        # 2. 12 P3 findings followed by 1 P1 blocker -> P1 appears first in bounded 10-item summary.
        mixed = [
            {
                "severity": "P3",
                "file": f"src/minor_{i}.py",
                "line": i,
                "title": f"Minor style note {i}",
            }
            for i in range(1, 13)
        ] + [
            {
                "severity": "P1",
                "file": "src/auth.py",
                "line": 99,
                "title": "Critical auth bypass blocker",
            }
        ]
        extracted, total = pub.extract_sanitized_findings({"findings": mixed})
        self.assertEqual(total, 13)
        self.assertEqual(len(extracted), pub.MAX_FINDINGS)
        self.assertEqual(extracted[0]["severity"], "P1")
        self.assertEqual(extracted[0]["file"], "src/auth.py")
        self.assertEqual(extracted[0]["title"], "Critical auth bypass blocker")
        self.assertEqual(extracted[1]["title"], "Minor style note 1")

        # 3. 55 P3 findings followed by 1 P0 and 1 P1 -> P0 and P1 survive the 50-item artifact cap
        #    and surface first in MCP audit_verdict_get.
        many = [
            {
                "severity": "P3",
                "file": f"src/note_{i}.py",
                "line": i,
                "title": f"Note {i}",
            }
            for i in range(1, 56)
        ] + [
            {"severity": "P1", "file": "src/gate.py", "line": 42, "title": "P1 blocker"},
            {"severity": "P0", "file": "src/sec.py", "line": 7, "title": "P0 security blocker"},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"CODE_MOWER_VERDICT_ARTIFACT_DIR": tmp}):
                saved = write_audit_verdict_artifact(
                    lane_id="codex-audit",
                    repo=REPO,
                    pr_number=42,
                    head_sha_start=HEAD,
                    head_sha_end=HEAD,
                    verdict="BLOCKED",
                    trailer=pub.trailer(artifact("codex", verdict="BLOCKED")),
                    comment_body="## Codex audit (merge-authority lane)\n\n",
                    findings=many,
                )
            assert saved is not None
            stored = pub.read_local(saved)
            self.assertEqual(len(stored["findings"]), MAX_ARTIFACT_FINDINGS)
            self.assertEqual(stored["findings_total"], 57)
            self.assertTrue(stored["findings_truncated"])
            self.assertEqual(stored["findings"][0]["severity"], "P0")
            self.assertEqual(stored["findings"][1]["severity"], "P1")

            mcp_res = mcp_server.audit_verdict_get(REPO, 42, HEAD, "codex", cache_root=tmp)
            self.assertTrue(mcp_res["found"])
            self.assertEqual(mcp_res["finding_count"], 57)
            self.assertTrue(mcp_res["findings_truncated"])
            self.assertEqual(mcp_res["findings"][0]["severity"], "P0")
            self.assertEqual(mcp_res["findings"][1]["severity"], "P1")

    def test_direct_script_invocation_of_audit_runners_succeeds(self):
        env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
        for script in ("src/code_mower/claude_audit_pr.py", "src/code_mower/codex_audit_pr.py"):
            with self.subTest(script=script):
                result = subprocess.run(
                    [sys.executable, str(ROOT / script), "--help"],
                    cwd=ROOT,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_legacy_artifact_preserves_complete_false_and_omitted_finding_counts(self):
        from code_mower import mcp_server
        from code_mower.decisions import render_audit_findings_marker

        # Legacy 60-finding artifact: 50 rendered in marker with complete=False,
        # Findings header totaling 60, plus omitted notice for 10 additional findings.
        rendered_50 = [
            {
                "severity": "P1" if idx == 1 else "P3",
                "title": f"Legacy finding {idx}",
                "file": f"src/f_{idx}.py",
                "line": idx,
            }
            for idx in range(1, 51)
        ]
        marker = render_audit_findings_marker(
            lane="codex",
            findings=rendered_50,
            complete=False,
        )
        body = (
            "## Codex audit (merge-authority lane)\n\n"
            f"Head SHA: `{HEAD}`\n"
            "Findings: P0=0, P1=1, P2=0, P3=59\n\n"
            "Summary:\nLegacy large review.\n\n"
            "Findings:\n\n"
            f"{marker}\n\n"
            "- [P1] Legacy finding 1 -- `src/f_1.py:1`\n\n"
            "... 10 additional finding(s) omitted from the comment "
            "to stay within GitHub's comment limits.\n\n"
            f"{pub.trailer(artifact('codex', verdict='BLOCKED'))}\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            head_dir = Path(tmp) / "owner__repo" / "pr-42" / HEAD[:16]
            head_dir.mkdir(parents=True)
            legacy_file = head_dir / "20261001T100000Z-codex-audit-blocked.json"
            legacy_file.write_text(
                json.dumps(
                    {
                        "schema": "code_mower.auditVerdictArtifact.v1",
                        "lane_id": "codex-audit",
                        "repo": REPO,
                        "pr_number": 42,
                        "head_sha_start": HEAD,
                        "head_sha_end": HEAD,
                        "verdict": "BLOCKED",
                        "trailer": pub.trailer(artifact("codex", verdict="BLOCKED")),
                        "comment_body": body,
                        "created_at": "2026-10-01T10:00:00Z",
                        "posted_comment_url": None,
                    }
                ),
                encoding="utf-8",
            )
            res = mcp_server.audit_verdict_get(REPO, 42, HEAD, "codex", cache_root=tmp)
            self.assertTrue(res["found"])
            self.assertEqual(res["finding_count"], 60)
            self.assertTrue(res["findings_truncated"])
            self.assertEqual(len(res["findings"]), pub.MAX_FINDINGS)

        # Even if a legacy marker holds only 3 items with complete=False and no header,
        # complete=False alone still propagates findings_truncated=True.
        incomplete_marker = render_audit_findings_marker(
            lane="claude",
            findings=[
                {"severity": "P1", "title": "First", "file": "src/a.py", "line": 1},
            ],
            complete=False,
        )
        sanitized, total, truncated = pub.extract_sanitized_findings_with_metadata(
            {
                "verdict": "BLOCKED",
                "comment_body": f"## Claude audit (merge-authority lane)\n\n{incomplete_marker}\n",
            }
        )
        self.assertEqual(len(sanitized), 1)
        self.assertEqual(total, 1)
        self.assertTrue(truncated)

        # Real provider-generated headers include a parenthetical blocker-policy suffix
        # (both ASCII `->` from Claude and Unicode `→` from Codex).
        for provider_header in (
            "Findings: P0=0, P1=1, P2=0, P3=59 (blocker policy: any P0/P1/P2 -> BLOCKED)",
            "Findings: P0=0, P1=1, P2=0, P3=59 (blocker policy: any P0/P1/P2 \u2192 BLOCKED)",
        ):
            with self.subTest(provider_header=provider_header):
                provider_body = (
                    "## Codex audit (merge-authority lane)\n\n"
                    f"Head SHA: `{HEAD}`\n"
                    f"{provider_header}\n\n"
                    "Summary:\nProvider-rendered review.\n\n"
                    "Findings:\n\n"
                    "- [P1] Legacy blocker -- `src/f_1.py:1`\n\n"
                    f"{pub.trailer(artifact('codex', verdict='BLOCKED'))}\n"
                )
                s2, total2, trunc2 = pub.extract_sanitized_findings_with_metadata(
                    {"verdict": "BLOCKED", "comment_body": provider_body}
                )
                self.assertEqual(len(s2), 1)
                self.assertEqual(total2, 60)
                self.assertTrue(trunc2)

    def test_claude_blocked_artifact_recovers_findings_even_when_findings_field_empty_or_strings(self):
        from code_mower.provider_runners.verdict_artifacts import write_audit_verdict_artifact

        # Passing rendered strings to write_audit_verdict_artifact omits `findings` instead of writing `[]`.
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"CODE_MOWER_VERDICT_ARTIFACT_DIR": tmp}):
                path = write_audit_verdict_artifact(
                    lane_id="claude-audit",
                    repo=REPO,
                    pr_number=42,
                    head_sha_start=HEAD,
                    head_sha_end=HEAD,
                    verdict="BLOCKED",
                    trailer=pub.trailer(artifact("claude", verdict="BLOCKED")),
                    comment_body=(
                        "## Claude audit (merge-authority lane)\n\n"
                        f"Head SHA: `{HEAD}`\n"
                        "Findings:\n\n"
                        "- [P1] Bypass skips required reviewer verdict -- `a/auth.py:12`\n\n"
                        f"{pub.trailer(artifact('claude', verdict='BLOCKED'))}\n"
                    ),
                    findings=["- [P1] Bypass skips required reviewer verdict -- `a/auth.py:12`"],  # type: ignore[list-item]
                )
            assert path is not None
            stored = json.loads(path.read_text(encoding="utf-8"))
            self.assertNotIn("findings", stored)

        # Even if an artifact explicitly contains `"findings": []` on a BLOCKED Claude verdict,
        # extract_sanitized_findings falls back to the rendered `[P*]` lines in comment_body.
        local = self._local_blocked(lane="claude", findings=[])
        projected = pub.project_local(
            local,
            self.PUBLIC_REPO,
            lane="claude",
            now=NOW,
            include_structured_findings=True,
        )
        self.assertEqual(len(projected["findings"]), 1)
        self.assertEqual(projected["findings"][0]["severity"], "P1")
        self.assertEqual(projected["findings"][0]["file"], "src/webhook.py")
        self.assertEqual(projected["findings"][0]["line"], 42)
        rendered = pub.render(projected, run_for(projected), 91)
        self.assertIn("| F1 | P1 | `src/webhook.py` | 42 |", rendered)
        self.assertNotIn("Sanitized findings summary (opt-in): none.", rendered)

    def test_submit_verifies_default_branch_policy_before_transmitting_findings(self):
        import base64

        now_ts = int(time.time())
        local = self._local_blocked(
            lane="claude",
            findings=[
                {
                    "finding_id": "F1",
                    "severity": "P1",
                    "file": "src/webhook.py",
                    "line": 42,
                    "title": "Blocked finding must not leak on local-only opt-in",
                }
            ],
        )
        local["created_at"] = datetime_text(now_ts)
        meta_value = pub.project_local(local, self.PUBLIC_REPO, lane="claude", now=now_ts)
        rich_value = pub.project_local(
            local,
            self.PUBLIC_REPO,
            lane="claude",
            now=now_ts,
            include_structured_findings=True,
        )

        class DefaultBranchGitHub(MemoryGitHub):
            def __init__(self, value, default_branch_yaml):
                super().__init__(value)
                self.repository = deepcopy(StructuredFindingsPublicationTests.PUBLIC_REPO)
                self.default_branch_yaml = default_branch_yaml

            def request(self, path, *, method="GET", body=None):
                if method == "GET" and path == "/contents/code-mower.yml?ref=main":
                    if self.default_branch_yaml is None:
                        raise HTTPError(
                            "https://api.github.com/contents/code-mower.yml",
                            404,
                            "Not Found",
                            {},
                            BytesIO(b"{}"),
                        )
                    encoded = base64.b64encode(
                        self.default_branch_yaml.encode("utf-8")
                    ).decode("ascii")
                    return {
                        "type": "file",
                        "encoding": "base64",
                        "size": len(self.default_branch_yaml.encode("utf-8")),
                        "content": encoded,
                    }
                return super().request(path, method=method, body=body)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            local_cfg = root / "code-mower.yml"
            local_cfg.write_text(
                "version: 1\npublication:\n  include_structured_findings: true\n",
                encoding="utf-8",
            )
            artifact_path = root / "verdict.json"
            artifact_path.write_text(json.dumps(local), encoding="utf-8")
            env = {"CODE_MOWER_PUBLICATION_CONFIG": str(local_cfg)}

            # 1. Local checkout says true, but default branch has false or 404 -> fails closed
            #    to metadata-only (zero findings transmitted on /dispatches).
            for remote_yaml in (
                "version: 1\npublication:\n  include_structured_findings: false\n",
                None,
            ):
                with self.subTest(remote_yaml=remote_yaml):
                    api = DefaultBranchGitHub(meta_value, remote_yaml)
                    api.auto_publish = True
                    posted = pub.submit(
                        artifact_path,
                        token="fixture",
                        lane="claude",
                        io=api,
                        env=env,
                        sleep=lambda _: None,
                    )
                    outbound = next(w[2] for w in api.writes if w[1] == "/dispatches")
                    dispatched = json.loads(outbound["client_payload"]["artifact"])
                    self.assertNotIn("findings", dispatched)
                    self.assertNotIn("Blocked finding", json.dumps(outbound))
                    self.assertIn("Review details remain in the local audit artifact.", posted["body"])

            # 2. Explicit include_structured_findings=True refuses when default branch is disabled.
            api_refuse = DefaultBranchGitHub(rich_value, "version: 1\npublication: None\n")
            with self.assertRaises(pub.Refused) as ctx:
                pub.submit(
                    artifact_path,
                    token="fixture",
                    lane="claude",
                    io=api_refuse,
                    env=env,
                    include_structured_findings=True,
                    sleep=lambda _: None,
                )
            self.assertEqual(pub.refusal_code(ctx.exception), "STRUCTURED_FINDINGS_NOT_ENABLED")
            self.assertEqual(api_refuse.writes, [])

            # 3. Off-runner / other-cwd submit() (empty cwd with NO local code-mower.yml and
            #    no CODE_MOWER_PUBLICATION_CONFIG) still consults default-branch policy directly
            #    and dispatches sealed sanitized findings when enabled on a verified public repo.
            empty_cwd = root / "empty-cwd"
            empty_cwd.mkdir()
            api_ok = DefaultBranchGitHub(
                rich_value,
                "version: 1\npublication:\n  include_structured_findings: true\n",
            )
            api_ok.auto_publish = False

            def _auto_dispatch(path, *, method="GET", body=None):
                if method == "POST" and path == "/dispatches":
                    api_ok.writes.append((method, path, body))
                    pub.publish(
                        {
                            "action": pub.EVENT,
                            "repository": api_ok.repository,
                            "client_payload": body["client_payload"],
                        },
                        environment() | env,
                        api_ok,
                        now=now_ts,
                    )
                    api_ok.run.update(status="completed", conclusion="success")
                    return None
                return DefaultBranchGitHub.request(api_ok, path, method=method, body=body)

            old_cwd = Path.cwd()
            try:
                os.chdir(empty_cwd)
                with patch.object(api_ok, "request", side_effect=_auto_dispatch):
                    posted_ok = pub.submit(
                        artifact_path,
                        token="fixture",
                        lane="claude",
                        io=api_ok,
                        env={},
                        sleep=lambda _: None,
                    )
            finally:
                os.chdir(old_cwd)
            outbound_ok = next(w[2] for w in api_ok.writes if w[1] == "/dispatches")
            dispatched_ok = json.loads(outbound_ok["client_payload"]["artifact"])
            self.assertEqual(len(dispatched_ok["findings"]), 1)
            self.assertIn("| F1 | P1 | `src/webhook.py` | 42 |", posted_ok["body"])

            # 4. Direct submit_value() (e.g. submit-staged after owner disables default-branch
            #    opt-in mid-run) rechecks default-branch consent before dispatching.
            for revoked_yaml in (
                "version: 1\npublication:\n  include_structured_findings: false\n",
                None,
            ):
                with self.subTest(revoked_yaml=revoked_yaml):
                    api_revoked = DefaultBranchGitHub(rich_value, revoked_yaml)
                    with self.assertRaises(pub.Refused) as ctx:
                        pub.submit_value(rich_value, io=api_revoked, sleep=lambda _: None)
                    self.assertEqual(
                        pub.refusal_code(ctx.exception), "STRUCTURED_FINDINGS_NOT_ENABLED"
                    )
                    self.assertEqual(api_revoked.writes, [])

            # 5. Retrying a metadata-only sealed artifact AFTER default branch enables
            #    include_structured_findings preserves the original metadata-only projection
            #    so its digest still matches the source job seal.
            api_retry_meta = DefaultBranchGitHub(
                meta_value,
                "version: 1\npublication:\n  include_structured_findings: true\n",
            )
            api_retry_meta.auto_publish = True
            posted_retry = pub.submit(
                artifact_path,
                token="fixture",
                lane="claude",
                io=api_retry_meta,
                env=env,
                sleep=lambda _: None,
            )
            outbound_retry = next(w[2] for w in api_retry_meta.writes if w[1] == "/dispatches")
            dispatched_retry = json.loads(outbound_retry["client_payload"]["artifact"])
            self.assertNotIn("findings", dispatched_retry)
            self.assertEqual(
                outbound_retry["client_payload"]["digest"],
                pub.digest(pub.canonical(meta_value)),
            )
            self.assertIn("Review details remain in the local audit artifact.", posted_retry["body"])

            # 6. Retrying a findings-sealed artifact AFTER default branch disables
            #    include_structured_findings fails closed without publishing disallowed findings
            #    (on both public and private repositories).
            for repo_meta in (self.PUBLIC_REPO, self.PRIVATE_REPO):
                with self.subTest(private=repo_meta.get("private")):
                    api_retry_revoked = DefaultBranchGitHub(
                        rich_value,
                        "version: 1\npublication:\n  include_structured_findings: false\n",
                    )
                    api_retry_revoked.repository = deepcopy(repo_meta)
                    with self.assertRaises(pub.Refused) as ctx:
                        pub.submit(
                            artifact_path,
                            token="fixture",
                            lane="claude",
                            io=api_retry_revoked,
                            env=env,
                            sleep=lambda _: None,
                        )
                    self.assertEqual(
                        pub.refusal_code(ctx.exception), "STRUCTURED_FINDINGS_NOT_ENABLED"
                    )
                    self.assertEqual(api_retry_revoked.writes, [])

    def test_sanitize_redacts_code_excerpts_high_entropy_tokens_and_caps_title_at_120(self):
        self.assertEqual(pub.MAX_FINDING_TITLE_CHARS, 120)

        # Free-form code excerpts fail closed to the fixed placeholder.
        for code_like in (
            "if (x = 1) { return 'secret'; }",
            "auth_header = bearer_val",
            "drop_table();",
            "dict literal {a: b} leaks state",
        ):
            with self.subTest(code_like=code_like):
                self.assertEqual(pub.sanitize_finding_title(code_like), pub.REDACTED_TITLE)

        # Backtick code snippets and quoted literals are redacted while surrounding prose survives.
        snippet_clean = pub.sanitize_finding_title(
            "Calls `internal_secret_fn(x)` with \"literal_val\" and 'other_val'"
        )
        for leaked in ("internal_secret_fn", "literal_val", "other_val", "`", '"'):
            self.assertNotIn(leaked, snippet_clean)
        self.assertIn("Calls", snippet_clean)
        pub.validate_findings(
            [{"finding_id": "F1", "severity": "P1", "file": "src/a.py", "line": 5, "title": snippet_clean}]
        )

        # High-entropy token-like strings (>= 20 chars) are redacted.
        for token in (
            "AbCdEf0123456789XyZ987",
            "eyJhbGciOiJIUzI1NiIsInR5cCI6",
            "deadbeef0123456789abcdef",
            "tok_8f3a9c2e7b1d4f6a8c0e",
            "a1b2c3d4e5f6g7h8i9j0k1l2",
            "x9K2$mP7!qR4@vW8#zB3",
        ):
            with self.subTest(token=token):
                cleaned = pub.sanitize_finding_title(f"Unexpected value {token} in header")
                self.assertNotIn(token, cleaned)
                self.assertIn(pub.REDACTED_VALUE, cleaned)
                pub.validate_findings(
                    [{"finding_id": "F1", "severity": "P1", "file": "src/a.py", "line": 5, "title": cleaned}]
                )

        # Legitimate contractions, repo paths, and code identifiers remain intact.
        for safe_title in (
            "Don't skip auth check in tests/test_1152_findings.py",
            "Missing guard in src/v2/AuthHandlerService.py",
            "Invalid include_structured_findings in StructuredFindingsPublicationTests",
        ):
            with self.subTest(safe_title=safe_title):
                self.assertEqual(pub.sanitize_finding_title(safe_title), safe_title)
                pub.validate_findings(
                    [{"finding_id": "F1", "severity": "P2", "file": "src/v2/AuthHandlerService.py", "line": 9, "title": safe_title}]
                )

        # Non-ASCII / C1 control characters are stripped and overly long titles cap at 120 chars.
        ctrl_clean = pub.sanitize_finding_title("Control\x85and \u202ebidi\x9btitle")
        self.assertEqual(ctrl_clean, "Control and bidi title")
        long_clean = pub.sanitize_finding_title("Missing validation on " + ("word " * 40))
        self.assertLessEqual(len(long_clean), 120)
        self.assertTrue(long_clean.endswith("..."))
        pub.validate_findings(
            [{"finding_id": "F1", "severity": "P2", "file": "src/a.py", "line": 1, "title": long_clean}]
        )


class SealPropagationRetryTests(unittest.TestCase):
    def _lagging_api(self, value, step_snapshots):
        api = MemoryGitHub(value)
        api.auto_publish = True
        original_pages = api.pages
        calls = {"jobs": 0}

        def pages(path, key=None):
            if path == f"/actions/runs/{value['source_run_id']}/attempts/{value['source_run_attempt']}/jobs":
                idx = min(calls["jobs"], len(step_snapshots) - 1)
                calls["jobs"] += 1
                api.source["jobs"][0]["steps"] = deepcopy(step_snapshots[idx])
            return original_pages(path, key)

        api.pages = pages
        return api, calls

    def test_submit_value_recovers_from_transient_seal_propagation_lag(self):
        value = artifact(created_at=int(time.time()))
        seal = dict(name=pub.seal_name(value), status="completed", conclusion="success")
        snapshots = [
            [],
            [dict(name=pub.seal_name(value), status="in_progress", conclusion=None)],
            [seal],
        ]
        api, calls = self._lagging_api(value, snapshots)
        sleeps = []

        posted = pub.submit_value(value, io=api, sleep=sleeps.append)

        self.assertEqual(posted["id"], 91)
        # 3 attempts during submit_value seal check + 3 checks inside auto_publish.
        self.assertEqual(calls["jobs"], 6)
        self.assertEqual(sleeps, list(pub.SEAL_PROPAGATION_RETRY_DELAYS[:2]))

    def test_verify_source_fails_closed_when_transient_lag_exhausts_retries(self):
        value = artifact(created_at=int(time.time()))
        api, calls = self._lagging_api(value, [[]])
        sleeps = []

        with self.assertRaises(pub.Refused) as ctx:
            pub.verify_source(api, value, REPOSITORY, sleep=sleeps.append)

        self.assertEqual(
            pub.refusal_code(ctx.exception), "SOURCE_REVIEWER_SEAL_MISSING_OR_AMBIGUOUS"
        )
        self.assertEqual(calls["jobs"], len(pub.SEAL_PROPAGATION_RETRY_DELAYS) + 1)
        self.assertEqual(sleeps, list(pub.SEAL_PROPAGATION_RETRY_DELAYS))

    def test_verify_source_does_not_retry_permanent_mismatch_or_failure(self):
        value = artifact(created_at=int(time.time()))
        cases = (
            ("wrong_digest", [dict(name=pub.SEAL_PREFIX + "0" * 64, status="completed", conclusion="success")], None),
            ("failed_seal", [dict(name=pub.seal_name(value), status="completed", conclusion="failure")], None),
            ("completed_job_no_seal", [], "completed"),
        )
        for label, steps, job_status in cases:
            with self.subTest(label=label):
                api, calls = self._lagging_api(value, [steps])
                if job_status is not None:
                    api.source["jobs"][0]["status"] = job_status
                sleeps = []
                with self.assertRaises(pub.Refused) as ctx:
                    pub.verify_source(api, value, REPOSITORY, sleep=sleeps.append)
                self.assertEqual(
                    pub.refusal_code(ctx.exception), "SOURCE_REVIEWER_SEAL_MISSING_OR_AMBIGUOUS"
                )
                self.assertEqual(calls["jobs"], 1)
                self.assertEqual(sleeps, [])


    def test_optional_github_app_token_steps_are_sha_pinned_and_isolated(self):
        import yaml

        pinned = "actions/create-github-app-token@f418cff399f7aef4c2f0ad47e25ca7a6abbdd6fc"
        wf_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(wf_tmp.cleanup)
        wf_root = _materialize_starter_workflows(Path(wf_tmp.name))
        expected_workflows = (
            ".github/workflows/code-mower-gate.yml",
            ".github/workflows/code-mower-gate-health.yml",
            ".github/workflows/local-audit-request.yml",
            ".github/workflows/codex-audit-labeler.yml",
            ".github/workflows/claude-audit-labeler.yml",
            ".github/workflows/local-cli-audit.yml",
        )
        for rel_path in expected_workflows:
            parsed = yaml.safe_load((wf_root / rel_path).read_text(encoding="utf-8"))
            mint_steps = [
                step
                for job in parsed["jobs"].values()
                for step in job.get("steps", [])
                if step.get("id") in {"app-token", "ci-checks-token"}
            ]
            self.assertTrue(mint_steps, rel_path)
            for step in mint_steps:
                self.assertEqual(step["uses"], pinned, rel_path)
                self.assertEqual((step.get("env") or {}).get("NODE_USE_ENV_PROXY"), "1", rel_path)
                self.assertTrue(step.get("continue-on-error"), rel_path)
                self.assertEqual(
                    step.get("if"),
                    "steps.app-token-check.outputs.enabled == 'true'",
                    rel_path,
                )

        # Gate and gate-health App tokens hold strictly read-only contents (for private-repo
        # compare/commit reads), never contents: write (no merge authority via GH_TOKEN).
        gate = yaml.safe_load((wf_root / ".github/workflows/code-mower-gate.yml").read_text(encoding="utf-8"))
        gate_mint = next(s for s in gate["jobs"]["gate"]["steps"] if s.get("id") == "app-token")
        self.assertEqual(gate_mint["with"].get("permission-contents"), "read")

        from code_mower import config as cm_config, init as cm_init

        starter = ROOT / "src/code_mower/templates/code-mower.example.yml"
        cfg = cm_config.load_config(starter)
        plan = cm_init.render_init_plan(cfg, config_path=str(starter))
        health_entry = next(
            row for row in plan.data["generated_files"] if row["path"] == cm_init.GATE_HEALTH_WORKFLOW_PATH
        )
        health_template = (
            ROOT / "src/code_mower/templates/workflows/code-mower-gate-health.yml.j2"
        ).read_text(encoding="utf-8")
        health = yaml.safe_load(cm_init._render_workflow_template(health_template, health_entry))
        health_mint = next(s for s in health["jobs"]["health"]["steps"] if s.get("id") == "app-token")
        self.assertEqual(health_mint["uses"], pinned)
        self.assertEqual((health_mint.get("env") or {}).get("NODE_USE_ENV_PROXY"), "1")
        self.assertEqual(health_mint["with"].get("permission-contents"), "read")

        # Self-hosted audit job processes untrusted PR checkouts and must NEVER receive
        # GitHub App credentials or run create-github-app-token (only GitHub-hosted
        # prepare / recompute_gate jobs may mint an optional App token).
        local_entry = next(
            row for row in plan.data["generated_files"] if row["path"] == cm_init.LOCAL_AUDIT_WORKFLOW_PATH
        )
        local_template = (
            ROOT / "src/code_mower/templates/workflows/self-hosted-local-audit.yml.j2"
        ).read_text(encoding="utf-8")
        rendered_local = cm_init._render_workflow_template(local_template, local_entry)
        for label, text in (("rendered", rendered_local),):
            parsed_local = yaml.safe_load(text)
            audit_job = parsed_local["jobs"]["audit"]
            serialized_audit_job = json.dumps(audit_job)
            for forbidden in (
                "CODE_MOWER_APP_PRIVATE_KEY",
                "CODE_MOWER_APP_ID",
                "create-github-app-token",
            ):
                self.assertNotIn(forbidden, serialized_audit_job, f"{label}:{forbidden}")
            # GitHub-hosted prepare job still uses SHA-pinned optional App token.
            prepare_mint = next(
                s for s in parsed_local["jobs"]["prepare"]["steps"] if s.get("id") == "app-token"
            )
            self.assertEqual(prepare_mint["uses"], pinned, label)
            self.assertEqual(prepare_mint["with"].get("permission-contents"), "read", label)
            self.assertEqual(prepare_mint["with"].get("permission-pull-requests"), "read", label)

    def test_latest_current_audit_verdict_short_circuits_newest_first_and_stays_fail_closed(self):
        lane = {
            "id": "codex",
            "done": "codex-audit-done",
            "blocked": "codex-audit-blocked",
        }
        old_same_head = {
            "id": 101,
            "created_at": "2026-12-08T01:00:00Z",
            "updated_at": "2026-12-08T01:00:00Z",
            "user": {"login": "github-actions[bot]"},
            "body": (
                f"Head SHA: `{HEAD}`\n"
                "<!-- CODE_MOWER_AUDIT_RUN: run_id=501 -->\n"
                "<!-- CODEX_AUDIT_STATE: codex-audit-blocked -->\n"
            ),
        }
        new_same_head = {
            "id": 102,
            "created_at": "2026-12-08T02:00:00Z",
            "updated_at": "2026-12-08T02:00:00Z",
            "user": {"login": "github-actions[bot]"},
            "body": (
                f"Head SHA: `{HEAD}`\n"
                "<!-- CODE_MOWER_AUDIT_RUN: run_id=502 -->\n"
                "<!-- CODEX_AUDIT_STATE: codex-audit-done -->\n"
            ),
        }
        # Newest comment attested -> short-circuits without checking superseded earlier comment.
        checked_ids: list[object] = []

        def _trust_all(_lane, _author, _body, cid, _sha):
            checked_ids.append(cid)
            return True

        detail = lib.latest_current_audit_verdict_detail(
            lane,
            [old_same_head, new_same_head],
            head_sha=HEAD,
            trusted_comment_author=_trust_all,
        )
        self.assertIsNotNone(detail)
        self.assertEqual(detail.verdict, "done")
        self.assertEqual(checked_ids, [102])

        # Spoofed/unattested newest comment -> fails closed and falls back to attested older verdict.
        checked_ids.clear()

        def _trust_only_101(_lane, _author, _body, cid, _sha):
            checked_ids.append(cid)
            return cid == 101

        fallback = lib.latest_current_audit_verdict_detail(
            lane,
            [old_same_head, new_same_head],
            head_sha=HEAD,
            trusted_comment_author=_trust_only_101,
        )
        self.assertIsNotNone(fallback)
        self.assertEqual(fallback.verdict, "blocked")
        self.assertEqual(checked_ids, [102, 101])

    def test_publication_lane_routing_hint_filters_labelers_and_fails_closed(self):
        import yaml

        wf_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(wf_tmp.cleanup)
        wf_root = _materialize_starter_workflows(Path(wf_tmp.name))
        for rel_path, base in (
            (".github/workflows/local-audit-publication.yml", wf_root),
            ("src/code_mower/templates/workflows/local-audit-publication.yml.j2", ROOT),
        ):
            text = (base / rel_path).read_text(encoding="utf-8")
            parsed = yaml.safe_load(text)
            self.assertEqual(
                parsed["jobs"]["publish"]["outputs"].get("lane"),
                "${{ steps.publish.outputs.lane }}",
                rel_path,
            )
            if rel_path.endswith(".j2") or "reconcile" not in parsed["jobs"]:
                self.assertEqual(list(parsed["jobs"]), ["publish"], rel_path)
                notify = next(s for s in parsed["jobs"]["publish"]["steps"] if s.get("name") == "Notify verified audit labelers")
                self.assertEqual(notify["env"]["PUBLICATION_LANE"], "${{ steps.publish.outputs.lane }}", rel_path)
            else:
                self.assertEqual(parsed["jobs"]["reconcile"]["needs"], ["publish", "receipt"], rel_path)
            self.assertIn('client_payload[lane]=${PUBLICATION_LANE}', text, rel_path)

        for rel_path, base, expected_lane in (
            (".github/workflows/codex-audit-labeler.yml", wf_root, "codex"),
            (".github/workflows/claude-audit-labeler.yml", wf_root, "claude"),
            ("src/code_mower/templates/workflows/trailer-comment-labeler.yml.j2", ROOT, "__TRAILER_LANE__"),
        ):
            text = (base / rel_path).read_text(encoding="utf-8")
            self.assertIn(
                f"(!github.event.client_payload.lane || github.event.client_payload.lane == '{expected_lane}')",
                text,
                rel_path,
            )

        # prepare_label_event accepts optional valid lane hint, rejects bogus lane/extra keys,
        # and NEVER trusts a forged lane hint over the cryptographically attested comment lane.
        _, api, _, _, _ = ConsumerTests().setup_case("codex", "PASS")
        prepared = pub.prepare_label_event(
            {
                "action": pub.LABEL_EVENT,
                "client_payload": {"publication_run_id": 800, "lane": "codex"},
            },
            {"TRAILER_LANE": "codex"},
            api,
        )
        self.assertIsNotNone(prepared)
        self.assertEqual(prepared["issue"]["number"], 42)

        forged_hint = pub.prepare_label_event(
            {
                "action": pub.LABEL_EVENT,
                "client_payload": {"publication_run_id": 800, "lane": "claude"},
            },
            {"TRAILER_LANE": "claude"},
            api,
        )
        self.assertIsNone(forged_hint)

        with self.assertRaises(pub.Refused):
            pub.prepare_label_event(
                {
                    "action": pub.LABEL_EVENT,
                    "client_payload": {"publication_run_id": 800, "lane": "bogus"},
                },
                {"TRAILER_LANE": "codex"},
                api,
            )

    def test_trailer_labeler_skips_attestation_for_other_lane_or_non_verdict_comments(self):
        from code_mower.lane_configs import load_lane_config

        codex_cfg = load_lane_config("codex")
        other_lane_event = {
            "action": "created",
            "issue": {"number": 42, "pull_request": {}, "labels": [], "user": {"login": "owner"}},
            "comment": {
                "id": 999,
                "user": {"login": "github-actions[bot]"},
                "body": (
                    f"## Claude audit\nHead SHA: `{HEAD}`\n"
                    "<!-- CODE_MOWER_AUDIT_RUN: run_id=12345 comment_id=999 -->\n"
                    "<!-- CLAUDE_AUDIT_STATE: claude-audit-done -->\n"
                ),
            },
        }
        api_calls: list[str] = []
        decision, reason = labeler.resolve_label_decision(
            other_lane_event,
            current_head_sha=HEAD,
            config=codex_cfg,
            repo=REPO,
            tokens=(lib.GitHubToken("TEST", "tok"),),
            github_actions_workflows=(pub.WORKFLOW,),
            actions_run_lookup=lambda rid: (api_calls.append(rid) or {}),
        )
        self.assertIsNone(decision)
        self.assertIn("not a final Codex audit result", reason)
        self.assertEqual(api_calls, [])

    def test_project_local_preserves_findings_truncation_metadata_and_renders_notice(self):
        public_repo = {**REPOSITORY, "private": False}
        two_findings = [
            {"finding_id": "F1", "severity": "P1", "file": "src/a.py", "line": 1, "title": "First"},
            {"finding_id": "F2", "severity": "P2", "file": "src/b.py", "line": 2, "title": "Second"},
        ]
        twelve_findings = [
            {"finding_id": f"F{i}", "severity": "P2", "file": f"src/f{i}.py", "line": i, "title": f"Issue {i}"}
            for i in range(1, 13)
        ]
        base_local = {
            "schema": "code_mower.auditVerdictArtifact.v1",
            "repo": REPO,
            "lane_id": "codex-audit",
            "pr_number": 42,
            "head_sha_start": HEAD,
            "head_sha_end": HEAD,
            "verdict": "BLOCKED",
            "created_at": "2026-12-08T00:00:00Z",
            "source_run_id": 700,
            "source_run_attempt": 1,
            "source_job_id": 701,
            "trailer": "<!-- CODEX_AUDIT_STATE: codex-audit-blocked -->",
            "comment_body": "## Codex audit (merge-authority lane)\n\n<!-- CODEX_AUDIT_STATE: codex-audit-blocked -->\n",
        }
        now_ts = 1796688060
        run = {"id": 800, "head_sha": "d" * 40}

        full = pub.project_local(
            {**base_local, "findings": two_findings},
            public_repo,
            lane="codex",
            now=now_ts,
            include_structured_findings=True,
        )
        self.assertEqual(full["findings_total"], 2)
        self.assertFalse(full["findings_truncated"])
        full_body = pub.render(full, run, 91)
        self.assertNotIn("(truncated)", full_body)
        self.assertNotIn("Showing ", full_body)

        trunc = pub.project_local(
            {**base_local, "findings": twelve_findings},
            public_repo,
            lane="codex",
            now=now_ts,
            include_structured_findings=True,
        )
        self.assertEqual(len(trunc["findings"]), pub.MAX_FINDINGS)
        self.assertEqual(trunc["findings_total"], 12)
        self.assertTrue(trunc["findings_truncated"])
        trunc_body = pub.render(trunc, run, 92)
        self.assertIn(f"Showing {pub.MAX_FINDINGS} of 12 findings (truncated).", trunc_body)

        # Empty findings with unknown total must NOT report "Showing 0 of 0 findings (truncated)".
        empty_unknown_body = pub._render_findings_section(
            [], findings_total=0, findings_truncated=True
        )
        self.assertIn("Additional findings were truncated", empty_unknown_body)
        self.assertNotIn("Showing 0 of 0", empty_unknown_body)

        empty_none_body = pub._render_findings_section(
            [], findings_total=None, findings_truncated=True
        )
        self.assertIn("Additional findings were truncated", empty_none_body)
        self.assertNotIn("Showing 0 of 0", empty_none_body)

        empty_known_body = pub._render_findings_section(
            [], findings_total=5, findings_truncated=True
        )
        self.assertIn("Showing 0 of 5 findings (truncated", empty_known_body)

    def test_labeler_uses_github_token_for_writes_and_app_token_for_gate_recompute(self):
        import yaml

        wf_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(wf_tmp.cleanup)
        wf_root = _materialize_starter_workflows(Path(wf_tmp.name))
        for rel_path, base in (
            (".github/workflows/codex-audit-labeler.yml", wf_root),
            (".github/workflows/claude-audit-labeler.yml", wf_root),
            ("src/code_mower/templates/workflows/trailer-comment-labeler.yml.j2", ROOT),
        ):
            text = (base / rel_path).read_text(encoding="utf-8")
            self.assertIn("CODE_MOWER_LABEL_WRITE_TOKEN:", text, rel_path)
            self.assertIn("github.token", text, rel_path)
            self.assertIn("gh workflow run code-mower-gate.yml", text, rel_path)
            if rel_path.endswith(".yml"):
                parsed = yaml.safe_load(text)
                steps = parsed["jobs"]["label"]["steps"]
                apply_step = next(s for s in steps if "audit labels" in s.get("name", ""))
                recompute_step = next(s for s in steps if s.get("name") == "Recompute Code Mower gate")
                self.assertEqual(apply_step.get("id"), "apply_labels", rel_path)
                self.assertIn("always()", str(recompute_step.get("if") or ""), rel_path)
                self.assertIn(
                    "steps.apply_labels.outputs.labels_mutated == 'true'",
                    str(recompute_step.get("if") or ""),
                    rel_path,
                )
                self.assertEqual(
                    apply_step["env"].get("CODE_MOWER_LABEL_WRITE_TOKEN"),
                    "${{ github.token }}",
                    rel_path,
                )
                self.assertEqual(
                    apply_step["env"].get("GITHUB_TOKEN"),
                    "${{ steps.app-token.outputs.token || github.token }}",
                    rel_path,
                )
                self.assertEqual(
                    recompute_step["env"].get("GH_TOKEN"),
                    "${{ steps.app-token.outputs.token || github.token }}",
                    rel_path,
                )

        read_tokens = (
            lib.GitHubToken("DISPATCH_TOKEN", "pat-tok"),
            lib.GitHubToken("GITHUB_TOKEN", "app-tok"),
        )
        with patch.dict(os.environ, {"CODE_MOWER_LABEL_WRITE_TOKEN": "gh-actions-tok"}, clear=False):
            write_tokens = labeler._label_write_tokens(read_tokens)
        self.assertEqual(
            write_tokens,
            (
                lib.GitHubToken("CODE_MOWER_LABEL_WRITE_TOKEN", "gh-actions-tok"),
                lib.GitHubToken("DISPATCH_TOKEN", "pat-tok"),
                lib.GitHubToken("GITHUB_TOKEN", "app-tok"),
            ),
        )
        with patch.dict(os.environ, {"CODE_MOWER_LABEL_WRITE_TOKEN": ""}, clear=False):
            self.assertEqual(labeler._label_write_tokens(read_tokens), read_tokens)

        from code_mower.lane_configs import load_lane_config

        codex_cfg = load_lane_config("codex")
        quiet_first = (
            lib.GitHubToken("CODE_MOWER_LABEL_WRITE_TOKEN", "gh-write-token"),
            *read_tokens,
        )
        with patch.dict(os.environ, {"CODE_MOWER_LABEL_WRITE_TOKEN": "gh-write-token"}, clear=False):
            # Adding done + removals both use quiet CODE_MOWER_LABEL_WRITE_TOKEN.
            done_dec = lib.LabelDecision(42, "codex-audit-done", ("needs-codex-audit", "codex-audit-blocked"))
            self.assertEqual(
                labeler._label_mutation_tokens(done_dec, codex_cfg, read_tokens),
                (quiet_first, quiet_first),
            )
            # Adding blocked or needs uses event-generating read_tokens so fix-round dispatch
            # and local-audit-request still trigger, while DELETE removals stay quiet.
            for event_label, removals in (
                ("codex-audit-blocked", ("needs-codex-audit", "codex-audit-done")),
                ("needs-codex-audit", ("codex-audit-done", "codex-audit-blocked")),
            ):
                dec = lib.LabelDecision(42, event_label, removals)
                add_toks, rm_toks = labeler._label_mutation_tokens(dec, codex_cfg, read_tokens)
                self.assertEqual(add_toks, read_tokens, event_label)
                self.assertEqual(rm_toks, quiet_first, event_label)

                calls: list[tuple[str, str, str]] = []
                with patch.object(
                    lib,
                    "github_request_with_fallback",
                    side_effect=lambda method, path, *, tokens, _calls=calls, **_kw: _calls.append(
                        (method, path, tokens[0].name)
                    ),
                ):
                    lib.apply_label_decision(REPO, dec, tokens=add_toks, remove_tokens=rm_toks)
                self.assertEqual(calls[0][0], "POST")
                self.assertEqual(calls[0][2], "DISPATCH_TOKEN")
                self.assertTrue(
                    all(m == "DELETE" and tok == "CODE_MOWER_LABEL_WRITE_TOKEN" for m, _, tok in calls[1:]),
                    calls,
                )

        # Verify labeler.main() uses quiet write token for PASS (done) and event-generating
        # token for BLOCKED add + quiet write token for BLOCKED removals.
        for verdict, expect_add_tok, expect_rm_kw in (
            ("PASS", "CODE_MOWER_LABEL_WRITE_TOKEN", False),
            ("BLOCKED", "GITHUB_TOKEN", True),
        ):
            _, api, comment, lineage, identity = ConsumerTests().setup_case("codex", verdict)
            event = pub.prepare_label_event(
                {"action": pub.LABEL_EVENT, "client_payload": {"publication_run_id": 800, "lane": "codex"}},
                {"TRAILER_LANE": "codex"},
                api,
            )
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "event.json"
                path.write_text(json.dumps(event))
                env = {
                    "GITHUB_EVENT_PATH": str(path),
                    "GITHUB_REPOSITORY": REPO,
                    "GITHUB_TOKEN": "app-read-token",
                    "CODE_MOWER_LABEL_WRITE_TOKEN": "gh-write-token",
                    "CODE_MOWER_AUTHOR_EXCLUSION_JSON": json.dumps(identity),
                    "CODE_MOWER_DECISION_AUTHORITIES": "same-owner",
                    "CODE_MOWER_GITHUB_ACTIONS_WORKFLOWS": pub.WORKFLOW,
                    "CODEX_BOT_AUTHORS": "same-owner",
                }
                with (
                    patch.dict(os.environ, env, clear=True),
                    patch.object(labeler, "fetch_pull_request", return_value=api.pr),
                    patch.object(labeler, "fetch_issue_comments", return_value=[lineage, comment]),
                    patch.object(
                        lib, "github_request_with_fallback", side_effect=ConsumerTests().lookup(api)
                    ),
                    patch.object(labeler, "apply_label_decision") as apply,
                ):
                    self.assertEqual(labeler.main(["--lane", "codex"]), 0)
                apply.assert_called_once()
                passed_tokens = apply.call_args.kwargs["tokens"]
                self.assertEqual(passed_tokens[0].name, expect_add_tok, verdict)
                if expect_rm_kw:
                    rm_tokens = apply.call_args.kwargs["remove_tokens"]
                    self.assertEqual(rm_tokens[0].name, "CODE_MOWER_LABEL_WRITE_TOKEN", verdict)
                else:
                    self.assertNotIn("remove_tokens", apply.call_args.kwargs, verdict)

        # Partial quiet label write (POST succeeds, DELETE fails) still emits
        # labels_mutated=true to GITHUB_OUTPUT so Recompute Code Mower gate runs,
        # while the exception still propagates to fail the job visibly.
        with tempfile.TemporaryDirectory() as tmp:
            gh_output = Path(tmp) / "github_output"
            gh_output.write_text("", encoding="utf-8")
            dec = lib.LabelDecision(42, "codex-audit-done", ("needs-codex-audit",))

            def _partial_fail(method, path, **_kw):
                if method == "POST":
                    return [{"name": "codex-audit-done"}]
                raise lib.GitHubRequestError(method, path, 502, "bad gateway")

            with (
                patch.dict(os.environ, {"GITHUB_OUTPUT": str(gh_output)}, clear=False),
                patch.object(lib, "github_request_with_fallback", side_effect=_partial_fail),
                self.assertRaises(lib.GitHubRequestError),
            ):
                lib.apply_label_decision(
                    REPO,
                    dec,
                    tokens=quiet_first,
                    on_mutated=labeler._record_labels_mutated,
                )
            self.assertIn("labels_mutated=true", gh_output.read_text(encoding="utf-8"))

            # If POST itself fails (no mutation happened), labels_mutated is NOT emitted.
            gh_output_fail = Path(tmp) / "github_output_fail"
            gh_output_fail.write_text("", encoding="utf-8")
            with (
                patch.dict(os.environ, {"GITHUB_OUTPUT": str(gh_output_fail)}, clear=False),
                patch.object(
                    lib,
                    "github_request_with_fallback",
                    side_effect=lib.GitHubRequestError("POST", "/labels", 500, "err"),
                ),
                self.assertRaises(lib.GitHubRequestError),
            ):
                lib.apply_label_decision(
                    REPO,
                    dec,
                    tokens=quiet_first,
                    on_mutated=labeler._record_labels_mutated,
                )
            self.assertEqual(gh_output_fail.read_text(encoding="utf-8"), "")


if __name__ == "__main__":
    unittest.main()
