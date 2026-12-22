"""Focused tests for unified reverse-paginated GraphQL timelineItems gate fetch (#1247)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

from tests.legacy_config_fixtures import materialize_workflows

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE, HEAD_SHA = ROOT / "src/code_mower/templates/workflows/code-mower-gate.yml.j2", "a" * 40


def _extract_timeline_fetch_snippet(workflow_path: Path) -> str:
    raw = workflow_path.read_text(encoding="utf-8").replace("{% raw %}", "").replace("{% endraw %}", "").replace("__GATE_AUTHOR_ENV_ASSIGNMENTS__", '          CLAUDE_AUDIT_BOT_AUTHORS: ""')
    run_text = next(s for s in yaml.safe_load(raw)["jobs"]["gate"]["steps"] if s.get("name") == "Publish Code Mower gate status")["run"]
    return run_text[run_text.index('if ! python3 - "${events_file}"') : run_text.index('if python3 - "${workflow_runs_file}"')]


class GateTimelineGraphQLTests(unittest.TestCase):
    def _run_fetch(self, *, gql_mode: str, labels: tuple[str, ...] = ("gate:override",), rest_json: str = "[]") -> tuple[list[dict], int]:
        snippet = _extract_timeline_fetch_snippet(TEMPLATE)
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            events_file, labels_file, count_file, bin_dir = td / "events.json", td / "labels.json", td / "count.txt", td / "bin"
            labels_file.write_text(json.dumps([[{"name": n} for n in labels]]), encoding="utf-8")
            bin_dir.mkdir()
            gh_bin = bin_dir / "gh"
            gh_bin.write_text(
                f"#!{sys.executable}\nimport json, os, sys\nfrom pathlib import Path\nargs = sys.argv[1:]\n"
                f"if args[:2] == ['api', 'graphql']:\n"
                f"  cp = Path(os.environ['GQL_COUNT']); cp.write_text(str((int(cp.read_text()) if cp.exists() else 0) + 1))\n"
                f"  mode, before = os.environ['GQL_MODE'], next((a.split('=', 1)[1] for a in args if a.startswith('before=')), '')\n"
                f"  if mode == 'fail': sys.exit(1)\n"
                f"  if mode == 'errors': print(json.dumps({{'errors':[{{'message':'denied'}}]}})); sys.exit(0)\n"
                f"  if mode == 'no_override': assert 'LABELED_EVENT' not in ' '.join(args); print(json.dumps({{'data':{{'repository':{{'pullRequest':{{'timelineItems':{{'pageInfo':{{'hasPreviousPage':False,'startCursor':''}},'nodes':[]}}}}}}}}}})); sys.exit(0)\n"
                f"  ti = ({{'pageInfo':{{'hasPreviousPage':True,'startCursor':'cur1'}},'nodes':[{{'__typename':'UnlabeledEvent','createdAt':'2026-12-12T10:04:00Z','actor':{{'__typename':'Bot','login':'github-actions'}},'label':{{'name':'needs-codex-audit'}}}},{{'__typename':'LabeledEvent','createdAt':'2026-12-12T10:05:00Z','actor':{{'__typename':'User','login':'owner'}},'label':{{'name':'gate:override'}}}}]}} if not before else {{'pageInfo':{{'hasPreviousPage':False,'startCursor':''}},'nodes':[{{'__typename':'PullRequestCommit','commit':{{'oid':{HEAD_SHA!r}}}}},{{'__typename':'HeadRefRestoredEvent','createdAt':'2026-12-12T10:01:00Z'}},{{'__typename':'LabeledEvent','createdAt':'2026-12-12T10:02:00Z','actor':{{'__typename':'Bot','login':'github-actions'}},'label':{{'name':'claude-audit-done'}}}}]}})\n"
                f"  print(json.dumps({{'data':{{'repository':{{'pullRequest':{{'timelineItems':ti}}}}}}}})); sys.exit(0)\n"
                f"print(os.environ['REST_JSON'])\n",
                encoding="utf-8",
            )
            gh_bin.chmod(0o755)
            env = {**os.environ, "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}", "GITHUB_REPOSITORY": "owner/repo", "PR_NUMBER": "1239", "HEAD_SHA": HEAD_SHA, "CODE_MOWER_GATE_OVERRIDE_LABEL": "gate:override", "events_file": str(events_file), "labels_file": str(labels_file), "GQL_MODE": gql_mode, "GQL_COUNT": str(count_file), "REST_JSON": rest_json}
            res = subprocess.run(["bash", "-euo", "pipefail", "-c", snippet], env=env, text=True, capture_output=True, check=False)
            self.assertEqual(res.returncode, 0, res.stderr)
            pages = json.loads(events_file.read_text(encoding="utf-8"))
            return ([ev for page in pages for ev in page] if pages and isinstance(pages[0], list) else pages), (int(count_file.read_text()) if count_file.exists() else 0)

    def test_template_parity_pagination_short_circuit_and_rest_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rendered = materialize_workflows(Path(tmp)) / ".github/workflows/code-mower-gate.yml"
            self.assertEqual(_extract_timeline_fetch_snippet(TEMPLATE), _extract_timeline_fetch_snippet(rendered))
        events, calls = self._run_fetch(gql_mode="paged", rest_json='[[{"event":"labeled","actor":{"login":"stale"}}]]')
        self.assertEqual((calls, [e["event"] for e in events], "created_at" in events[0]), (2, ["committed", "head_ref_restored", "labeled", "unlabeled", "labeled"], False))
        self.assertEqual((events[2]["actor"]["login"], events[3]["actor"]["login"], events[4]["actor"]["login"]), ("github-actions[bot]", "github-actions[bot]", "owner"))
        self.assertEqual(self._run_fetch(gql_mode="no_override", labels=("claude-audit-done",)), ([], 1))
        rest_payload = json.dumps([[{"event": "labeled", "created_at": "2026-12-12T10:05:00Z", "label": {"name": "gate:override"}, "actor": {"login": "owner"}}]])
        for mode in ("fail", "errors"):
            self.assertEqual(self._run_fetch(gql_mode=mode, rest_json=rest_payload)[0][0]["actor"]["login"], "owner")
