"""Focused tests for unified reverse-paginated GraphQL timelineItems gate fetch (#1247)."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "src/code_mower/templates/workflows/code-mower-gate.yml.j2"
CHECKED_IN = ROOT / ".github/workflows/code-mower-gate.yml"
HEAD_SHA = "a" * 40


def _extract_timeline_fetch_snippet(workflow_path: Path) -> str:
    raw = workflow_path.read_text(encoding="utf-8").replace("{% raw %}", "").replace("{% endraw %}", "")
    raw = raw.replace("__GATE_AUTHOR_ENV_ASSIGNMENTS__", '          CLAUDE_AUDIT_BOT_AUTHORS: ""')
    parsed = yaml.safe_load(raw)
    step = next(s for s in parsed["jobs"]["gate"]["steps"] if s.get("name") == "Publish Code Mower gate status")
    run_text = step["run"]
    start = run_text.index('if ! python3 - "${events_file}"')
    end = run_text.index('if python3 - "${workflow_runs_file}"', start)
    return run_text[start:end]


class GateTimelineGraphQLTests(unittest.TestCase):
    def _run_fetch(self, *, gql_mode: str, rest_json: str = "[]") -> list[dict]:
        snippet = _extract_timeline_fetch_snippet(TEMPLATE)
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            events_file = td / "events.json"
            bin_dir = td / "bin"
            bin_dir.mkdir()
            gh_bin = bin_dir / "gh"
            gh_bin.write_text(
                f"#!{sys.executable}\nimport json, os, sys\nargs = sys.argv[1:]\n"
                f"if args[:2] == ['api', 'graphql']:\n"
                f"  mode = os.environ['GQL_MODE']\n"
                f"  if mode == 'fail': sys.exit(1)\n"
                f"  if mode == 'errors': print(json.dumps({{'errors':[{{'message':'denied'}}]}})); sys.exit(0)\n"
                f"  before = next((a.split('=', 1)[1] for a in args if a.startswith('before=')), '')\n"
                f"  if mode == 'paged':\n"
                f"    if not before:\n"
                f"      ti = {{'pageInfo':{{'hasPreviousPage':True,'startCursor':'cur1'}},'nodes':[{{'__typename':'UnlabeledEvent','createdAt':'2026-12-12T10:04:00Z','actor':{{'__typename':'Bot','login':'github-actions'}},'label':{{'name':'needs-codex-audit'}}}},{{'__typename':'LabeledEvent','createdAt':'2026-12-12T10:05:00Z','actor':{{'__typename':'User','login':'owner'}},'label':{{'name':'gate:override'}}}}]}}\n"
                f"    else:\n"
                f"      ti = {{'pageInfo':{{'hasPreviousPage':False,'startCursor':''}},'nodes':[{{'__typename':'PullRequestCommit','commit':{{'oid':{HEAD_SHA!r}}}}},{{'__typename':'HeadRefRestoredEvent','createdAt':'2026-12-12T10:01:00Z'}},{{'__typename':'LabeledEvent','createdAt':'2026-12-12T10:02:00Z','actor':{{'__typename':'Bot','login':'github-actions'}},'label':{{'name':'claude-audit-done'}}}}]}}\n"
                f"    print(json.dumps({{'data':{{'repository':{{'pullRequest':{{'timelineItems':ti}}}}}}}})); sys.exit(0)\n"
                f"print(os.environ['REST_JSON'])\n",
                encoding="utf-8",
            )
            gh_bin.chmod(gh_bin.stat().st_mode | stat.S_IXUSR)
            env = {
                **os.environ,
                "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
                "GITHUB_REPOSITORY": "owner/repo",
                "PR_NUMBER": "1239",
                "HEAD_SHA": HEAD_SHA,
                "CODE_MOWER_GATE_OVERRIDE_LABEL": "gate:override",
                "events_file": str(events_file),
                "GQL_MODE": gql_mode,
                "REST_JSON": rest_json,
            }
            res = subprocess.run(["bash", "-euo", "pipefail", "-c", snippet], env=env, text=True, capture_output=True, check=False)
            self.assertEqual(res.returncode, 0, res.stderr)
            pages = json.loads(events_file.read_text(encoding="utf-8"))
            return [ev for page in pages for ev in page] if pages and isinstance(pages[0], list) else pages

    def test_template_and_checked_in_timeline_fetch_are_identical(self) -> None:
        self.assertEqual(_extract_timeline_fetch_snippet(TEMPLATE), _extract_timeline_fetch_snippet(CHECKED_IN))

    def test_graphql_reverse_pagination_preserves_native_order_and_normalizes_bots(self) -> None:
        events = self._run_fetch(gql_mode="paged", rest_json='[[{"event":"labeled","actor":{"login":"stale"}}]]')
        self.assertEqual([e["event"] for e in events], ["committed", "head_ref_restored", "labeled", "unlabeled", "labeled"])
        self.assertNotIn("created_at", events[0])
        self.assertEqual(events[2]["actor"]["login"], "github-actions[bot]")
        self.assertEqual(events[3]["actor"]["login"], "github-actions[bot]")
        self.assertEqual((events[4]["label"]["name"], events[4]["actor"]["login"]), ("gate:override", "owner"))

    def test_graphql_failure_and_errors_fall_back_to_rest_timeline(self) -> None:
        rest_payload = json.dumps([[{"event": "labeled", "created_at": "2026-12-12T10:05:00Z", "label": {"name": "gate:override"}, "actor": {"login": "owner"}}]])
        for mode in ("fail", "errors"):
            events = self._run_fetch(gql_mode=mode, rest_json=rest_payload)
            self.assertEqual((len(events), events[0]["actor"]["login"]), (1, "owner"))


if __name__ == "__main__":
    unittest.main()
